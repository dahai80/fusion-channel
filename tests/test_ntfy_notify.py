from __future__ import annotations

import httpx
import pytest

from fusion_channel.adapters.ntfy_notify import NtfyNotifyAdapter
from fusion_channel.models import Conversation, OutboundMessage
from fusion_channel.registry import ChannelRegistry
from fusion_channel.storage import MemoryStore


def adapter(credentials=None, config=None):
    return NtfyNotifyAdapter(
        "notify",
        credentials if credentials is not None else {"topic": "fusion-business"},
        config or {},
    )


def message(kind="bid_won", text="Lead accepted, bid $500", title=None):
    meta = {"kind": kind}
    if title:
        meta["title"] = title
    return OutboundMessage(
        channel_id="notify",
        conversation=Conversation(type="direct", id="ops"),
        text=text,
        meta=meta,
    )


def sent_payloads(captured):
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, headers={"X-Message-ID": "m-1"})

    return httpx.MockTransport(handler)


class TestSend:
    async def test_send_posts_ntfy_json_with_kind_tags(self):
        captured = []
        result = await adapter(config={"http_transport": sent_payloads(captured)}).send(message())
        assert result.ok is True
        assert result.provider_message_id == "m-1"
        request = captured[0]
        assert request.url.path == "/fusion-business"
        body = request.read()
        import json

        payload = json.loads(body)
        assert payload["topic"] == "fusion-business"
        assert payload["message"] == "Lead accepted, bid $500"
        assert payload["tags"] == "bid_won"
        assert payload["title"] == "Lead accepted, bid $500"

    async def test_send_uses_bearer_token_when_configured(self):
        captured = []
        creds = {"topic": "t", "token": "secret-token"}
        await adapter(credentials=creds, config={"http_transport": sent_payloads(captured)}).send(message())
        assert captured[0].headers.get("Authorization") == "Bearer secret-token"

    async def test_send_without_token_has_no_authorization_header(self):
        captured = []
        await adapter(config={"http_transport": sent_payloads(captured)}).send(message())
        assert captured[0].headers.get("Authorization") is None

    async def test_send_prefers_meta_title_over_first_line(self):
        captured = []
        await adapter(config={"http_transport": sent_payloads(captured)}).send(message(title="Custom title"))
        import json

        assert json.loads(captured[0].read())["title"] == "Custom title"

    async def test_missing_topic_is_best_effort_error(self):
        result = await adapter(credentials={}).send(message())
        assert result.ok is False
        assert "topic" in result.error

    async def test_non_200_reports_error_without_raising(self):
        def handler(request):
            return httpx.Response(403, text="forbidden")

        result = await adapter(config={"http_transport": httpx.MockTransport(handler)}).send(message())
        assert result.ok is False
        assert "rejected status=403" in result.error

    async def test_unreachable_transport_reports_error_without_raising(self):
        def handler(request):
            raise httpx.ConnectError("connection refused at ntfy")

        result = await adapter(config={"http_transport": httpx.MockTransport(handler)}).send(message())
        assert result.ok is False
        assert "ntfy send error" in result.error

    async def test_custom_base_url(self):
        captured = []

        def handler(request):
            captured.append(request)
            return httpx.Response(200)

        await adapter(
            config={"base_url": "https://ntfy.fusion-mlx.cn", "http_transport": httpx.MockTransport(handler)}
        ).send(message())
        assert str(captured[0].url).startswith("https://ntfy.fusion-mlx.cn/")

    async def test_test_connection_static(self):
        result = await adapter().test_connection()
        assert result.ok is True
        missing = await adapter(credentials={}).test_connection()
        assert missing.ok is False

    async def test_sink_only_parse_raises(self):
        from fusion_channel.models import ChannelRequest

        with pytest.raises(NotImplementedError):
            adapter().parse_inbound(ChannelRequest(method="POST", url="x"))

    async def test_registry_send_end_to_end(self):
        captured = []
        registry = ChannelRegistry(store=MemoryStore())
        registry.channels["notify"] = type("Cfg", (), {"id": "notify", "capabilities_override": None})()
        registry.adapters["notify"] = adapter(config={"http_transport": sent_payloads(captured)})
        outbox_id = await registry.send("notify", {"type": "direct", "id": "ops"}, text="hello", meta={"kind": "daily"})
        assert outbox_id is not None
        assert len(captured) == 0  # enqueue-first: outbox drain happens separately


class TestMatrix:
    def test_registered_in_adapter_registry(self):
        from fusion_channel.adapters import ADAPTERS

        assert ADAPTERS["ntfy_notify"] is NtfyNotifyAdapter

    def test_capabilities_sink_only(self):
        caps = adapter().capabilities()
        assert caps.CAN_RECEIVE is False
        assert caps.CAN_SEND is True
