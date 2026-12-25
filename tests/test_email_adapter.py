from __future__ import annotations

import asyncio
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

from fusion_channel.adapters.email_imap import EmailImapAdapter
from fusion_channel.models import ApprovalCard, CardAction, ChannelRequest, OutboundMessage
from fusion_channel.registry import ChannelRegistry
from fusion_channel.storage import MemoryStore

CREDS = {"host": "mail.corp.com", "username": "bot@corp.com", "password": "bot-password"}


def request_from(raw: bytes) -> ChannelRequest:
    return ChannelRequest(method="POST", url="imap://mail.corp.com/INBOX", body=raw)


def parse_mime(mime_bytes: bytes) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(mime_bytes)


def build_email(
    message_id: str = "<m-1@example.com>",
    from_addr: str = "Boss <boss@example.com>",
    to: str = "bot@corp.com",
    subject: str = "审批请求",
    body: str = "同意 AP-123456",
    reply_to: str | None = None,
    attach: tuple[str, bytes] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["From"] = from_addr
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["In-Reply-To"] = reply_to
    msg.set_content(body)
    if attach:
        msg.add_attachment(attach[1], maintype="application", subtype="octet-stream", filename=attach[0])
    return msg.as_bytes()


def email_registry(imap_fetch=None, smtp_send=None) -> ChannelRegistry:
    config: dict = {
        "channels": [
            {
                "id": "ops_email",
                "adapter": "email_imap",
                "credentials": dict(CREDS),
            }
        ]
    }
    extra = {}
    if imap_fetch is not None:
        extra["imap_fetch"] = imap_fetch
    if smtp_send is not None:
        extra["smtp_send"] = smtp_send
    config["channels"][0].update(extra)
    return ChannelRegistry.from_config(config, store=MemoryStore())


def test_parse_inbound_basic():
    adapter = EmailImapAdapter("ops_email", dict(CREDS), {})
    envelope = adapter.parse_inbound(request_from(build_email()))
    assert envelope.message_id == "<m-1@example.com>"
    assert envelope.sender.external_id == "boss@example.com"
    assert envelope.sender.display_name == "Boss"
    assert envelope.text.strip() == "同意 AP-123456"
    assert envelope.conversation.type == "direct"
    assert envelope.conversation.id == "boss@example.com"
    assert envelope.raw["subject"] == "审批请求"


def test_parse_inbound_attachment_and_thread():
    adapter = EmailImapAdapter("ops_email", dict(CREDS), {})
    raw = build_email(message_id="<m-2@example.com>", reply_to="<orig@example.com>", attach=("report.pdf", b"%PDF-1.4"))
    envelope = adapter.parse_inbound(request_from(raw))
    assert envelope.conversation.thread_id == "<orig@example.com>"
    assert len(envelope.media) == 1
    assert envelope.media[0].media_id == "report.pdf"
    assert envelope.media[0].mime_type == "application/octet-stream"
    assert envelope.media[0].size == len(b"%PDF-1.4")


def test_parse_inbound_missing_message_id():
    adapter = EmailImapAdapter("ops_email", dict(CREDS), {})
    raw = build_email(message_id="")
    envelope = adapter.parse_inbound(request_from(raw))
    assert envelope.message_id == ""


def test_verify_always_ok():
    adapter = EmailImapAdapter("ops_email", dict(CREDS), {})
    assert adapter.verify_request(request_from(b"")).ok


async def test_send_via_smtp_fake():
    sent: list[tuple[str, str, bytes]] = []

    def fake_smtp(from_addr, to_addr, mime_bytes):
        sent.append((from_addr, to_addr, mime_bytes))

    adapter = EmailImapAdapter("ops_email", dict(CREDS), {"smtp_send": fake_smtp})
    message = OutboundMessage(
        channel_id="ops_email",
        conversation={"type": "direct", "id": "boss@example.com"},
        text="审批 AP-123456 已通过",
        meta={"subject": "审批结果 AP-123456", "rendered": {"text": "审批 AP-123456 已通过"}},
        reply_to="<m-1@example.com>",
    )
    result = await adapter.send(message)
    assert result.ok
    assert len(sent) == 1
    from_addr, to_addr, mime = sent[0]
    assert from_addr == "bot@corp.com"
    assert to_addr == "boss@example.com"
    parsed = parse_mime(mime)
    assert parsed["Subject"] == "审批结果 AP-123456"
    assert parsed["In-Reply-To"] == "<m-1@example.com>"
    assert parsed["References"] == "<m-1@example.com>"
    assert "审批 AP-123456 已通过" in parsed.get_content()


async def test_send_subject_defaults_to_first_line():
    sent: list[bytes] = []

    def fake_smtp(from_addr, to_addr, mime_bytes):
        sent.append(mime_bytes)

    adapter = EmailImapAdapter("ops_email", dict(CREDS), {"smtp_send": fake_smtp})
    message = OutboundMessage(
        channel_id="ops_email",
        conversation={"type": "direct", "id": "boss@example.com"},
        text="第一行当标题\n第二行内容",
    )
    result = await adapter.send(message)
    assert result.ok
    assert parse_mime(sent[0])["Subject"] == "第一行当标题"


async def test_send_missing_credentials():
    adapter = EmailImapAdapter("ops_email", {"host": "", "username": "", "password": ""}, {})
    message = OutboundMessage(channel_id="ops_email", conversation={"type": "direct", "id": "x@y.com"}, text="hi")
    result = await adapter.send(message)
    assert not result.ok
    assert "credentials not configured" in result.error


async def test_smtp_error_surface():
    def broken_smtp(from_addr, to_addr, mime_bytes):
        raise RuntimeError("connection refused")

    adapter = EmailImapAdapter("ops_email", dict(CREDS), {"smtp_send": broken_smtp})
    message = OutboundMessage(channel_id="ops_email", conversation={"type": "direct", "id": "x@y.com"}, text="hi")
    result = await adapter.send(message)
    assert not result.ok
    assert "connection refused" in result.error


async def test_connection_static():
    adapter = EmailImapAdapter("ops_email", dict(CREDS), {})
    result = await adapter.test_connection()
    assert result.ok
    broken = EmailImapAdapter("ops_email", {"host": "", "username": "u", "password": "p"}, {})
    assert not (await broken.test_connection()).ok


async def test_registry_poll_dispatch_and_dedup():
    raws = [build_email()]
    fetch_count = {"n": 0}

    def fake_fetch():
        fetch_count["n"] += 1
        return raws

    registry = email_registry(imap_fetch=fake_fetch)
    got_messages, got_interactions = [], []

    async def on_message(envelope):
        got_messages.append(envelope)

    async def on_interaction(interaction):
        got_interactions.append(interaction)

    registry.on_message(on_message)
    registry.on_interaction(on_interaction)
    registry.register_command("approve", ["同意"], code_required=True)

    results = await registry.poll()
    assert len(results) == 1 and results[0]
    assert len(got_messages) == 1
    assert got_messages[0].sender.external_id == "boss@example.com"
    assert len(got_interactions) == 1
    assert got_interactions[0].action == "approve"
    assert got_interactions[0].payload["code"] == "AP-123456"

    got_messages.clear()
    got_interactions.clear()
    results = await registry.poll()
    assert fetch_count["n"] == 2
    assert all(not result for result in results)
    assert got_messages == [] and got_interactions == []


async def test_registry_poll_fetch_error_isolated():
    def broken_fetch():
        raise RuntimeError("imap connection refused")

    registry = email_registry(imap_fetch=broken_fetch)
    results = await registry.poll()
    assert results == []


async def test_registry_poll_skips_webhook_adapters():
    config = {
        "channels": [
            {
                "id": "family_twilio",
                "adapter": "twilio_sms",
                "credentials": {"account_sid": "AC" + "0" * 32, "auth_token": "t", "from_number": "+15550000001"},
            }
        ]
    }
    registry = ChannelRegistry.from_config(config, store=MemoryStore())
    assert await registry.poll() == []


async def test_registry_send_card_fallback_then_smtp():
    sent: list[tuple[str, str, bytes]] = []

    def fake_smtp(from_addr, to_addr, mime_bytes):
        sent.append((from_addr, to_addr, mime_bytes))

    registry = email_registry(smtp_send=fake_smtp)
    await registry.send(
        "ops_email",
        {"type": "direct", "id": "boss@example.com"},
        card=ApprovalCard(
            title="审批 AP-123456",
            code="AP-123456",
            body="新增雇员张阿姨",
            actions=[CardAction(action="approve", label="同意"), CardAction(action="reject", label="拒绝")],
        ),
        meta={"subject": "审批请求 AP-123456"},
    )
    sent_count = await registry.outbox.flush_once()
    assert sent_count == 1
    assert len(sent) == 1
    content = parse_mime(sent[0][2]).get_content()
    assert "AP-123456" in content
    assert "同意 AP-123456" in content  # fallback text carries the command hint


async def test_start_polling_lifecycle():
    raws = [build_email(message_id="<m-3@example.com>")]

    def fake_fetch():
        return list(raws)

    registry = email_registry(imap_fetch=fake_fetch)
    got = []

    async def on_message(envelope):
        got.append(envelope)

    registry.on_message(on_message)
    registry.start_polling(interval=0.05)
    await asyncio.sleep(0.15)
    await registry.close()
    assert len(got) >= 1


async def test_default_imap_fetch_is_read_only_peek():
    # P6 hard constraint: IMAP ingest must never mutate mailbox state.
    # BODY.PEEK[] never sets \Seen even if the readonly select were lost;
    # RFC822 would. No store/flag calls allowed.
    calls = []

    class FakeConn:
        def __init__(self, host, port):
            calls.append(("connect", host, port))

        def login(self, username, password):
            calls.append(("login", username))

        def select(self, folder, readonly=False):
            calls.append(("select", folder, readonly))
            assert readonly is True
            return "OK", [b"1"]

        def search(self, charset, criteria):
            calls.append(("search", criteria))
            return "OK", [b"1 2"]

        def fetch(self, num, spec):
            calls.append(("fetch", num, spec))
            assert "BODY.PEEK" in spec, "fetch must use BODY.PEEK[] to keep read-only"
            assert "RFC822" not in spec
            return "OK", [(b"1", b"From: a@b.c\r\nSubject: s\r\n\r\nbody")]

        def logout(self):
            calls.append(("logout",))

    import imaplib

    original = imaplib.IMAP4_SSL
    imaplib.IMAP4_SSL = FakeConn
    try:
        from fusion_channel.adapters.email_imap import _default_imap_fetch

        fetch = _default_imap_fetch("imap.qq.com", 993, "user", "pass", "INBOX", 20)
        raws = await asyncio.to_thread(fetch)
    finally:
        imaplib.IMAP4_SSL = original
    assert len(raws) == 2
    actions = [c[0] for c in calls]
    assert "store" not in actions
    assert calls[[c[0] for c in calls].index("select")][2] is True


class FakeReadonlyConn:
    # UID-level fake for the read-side surface: asserts BODY.PEEK fetches
    # and records every op so tests can prove no flag mutation.

    def __init__(self, messages: dict[str, bytes]):
        self.messages = messages
        self.ops: list[tuple] = []

    def login(self, username, password):
        self.ops.append(("login", username))

    def select(self, folder, readonly=False):
        self.ops.append(("select", folder, readonly))
        assert readonly is True, "read-side surface must open readonly sessions"

    def uid(self, command, *args):
        self.ops.append(("uid", command, *args))
        if command == "search":
            uids = sorted(self.messages, key=int)
            return "OK", [b" ".join(u.encode() for u in uids)]
        if command == "fetch":
            uid = args[0].decode() if isinstance(args[0], bytes) else str(args[0])
            spec = args[1]
            assert "BODY.PEEK" in spec, f"read-side fetch must use PEEK, got {spec}"
            assert "RFC822" not in spec
            if uid not in self.messages:
                return "OK", [None]
            return "OK", [(uid.encode(), self.messages[uid])]
        raise AssertionError(f"unexpected uid command {command}")

    def logout(self):
        self.ops.append(("logout",))
        return "BYE", [b""]


def _mime(uid_num: int, message_id: str, subject: str) -> bytes:
    return (
        b"From: Alice Supplier <alice@supplier.com>\r\n"
        b"To: ops@corp.com\r\n"
        + f"Message-ID: {message_id}\r\n".encode()
        + f"Subject: {subject}\r\n".encode()
        + b"Date: Fri, 25 Dec 2026 08:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nbody\r\n"
    )


def _read_adapter(messages, limit_clamp_probe=False):
    conn = FakeReadonlyConn(messages)
    adapter = EmailImapAdapter(
        "ops-mail",
        {"host": "imap.corp.com", "username": "ops@corp.com", "password": "pw"},
        {"imap_open": lambda: conn},
    )
    return adapter, conn


async def test_read_side_list_newest_first_readonly():
    messages = {
        "1": _mime(1, "<m-1@x>", "Oldest"),
        "2": _mime(2, "<m-2@x>", "Middle"),
        "3": _mime(3, "<m-3@x>", "Newest"),
    }
    adapter, conn = _read_adapter(messages)
    rows = await adapter.list(limit=2)
    assert [r["subject"] for r in rows] == ["Newest", "Middle"]
    assert rows[0]["uid"] == "3"
    assert rows[0]["message_id"] == "<m-3@x>"
    assert rows[0]["from_address"] == "alice@supplier.com"
    assert rows[0]["from_name"] == "Alice Supplier"
    fetch_specs = [op[3] for op in conn.ops if op[0] == "uid" and op[1] == "fetch"]
    assert fetch_specs and all("BODY.PEEK[HEADER]" in s for s in fetch_specs)
    assert not any(op[0] == "store" for op in conn.ops)


async def test_read_side_list_clamps_limit_1_to_50():
    messages = {str(i): _mime(i, f"<m-{i}@x>", f"S{i}") for i in range(1, 61)}
    adapter, conn = _read_adapter(messages)
    rows = await adapter.list(limit=100)
    assert len(rows) == 50
    assert rows[0]["uid"] == "60"
    single = await adapter.list(limit=0)
    assert len(single) == 1 and single[0]["uid"] == "60"


async def test_read_side_list_missing_credentials():
    adapter = EmailImapAdapter("ops-mail", {}, {"imap_open": lambda: FakeReadonlyConn({})})
    assert await adapter.list() == []


async def test_read_side_fetch_returns_full_mime_readonly():
    messages = {"7": _mime(7, "<m-7@x>", "Target")}
    adapter, conn = _read_adapter(messages)
    raw = await adapter.fetch("7")
    assert raw is not None and b"<m-7@x>" in raw
    fetch_specs = [op[3] for op in conn.ops if op[0] == "uid" and op[1] == "fetch"]
    assert fetch_specs == ["(BODY.PEEK[])"]
    assert not any(op[0] == "store" for op in conn.ops)
    assert await adapter.fetch("999") is None


async def test_read_side_fetch_feeds_parse_inbound():
    messages = {"7": _mime(7, "<m-7@x>", "Target")}
    adapter, _ = _read_adapter(messages)
    raw = await adapter.fetch("7")
    from fusion_channel.models import ChannelRequest

    envelope = adapter.parse_inbound(ChannelRequest(method="POST", url="imap://x", body=raw))
    assert envelope.message_id == "<m-7@x>"
    assert envelope.sender.external_id == "alice@supplier.com"


async def test_read_side_fetch_missing_credentials():
    adapter = EmailImapAdapter("ops-mail", {}, {"imap_open": lambda: FakeReadonlyConn({})})
    assert await adapter.fetch("1") is None
