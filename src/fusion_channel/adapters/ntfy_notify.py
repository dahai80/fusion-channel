from __future__ import annotations

import logging

from fusion_channel.adapters import HttpAdapterMixin, redact_secrets, register
from fusion_channel.capabilities import ChannelCapabilities, matrix_capabilities
from fusion_channel.models import (
    ChannelRequest,
    OutboundMessage,
    SendResult,
    TestResult,
    VerifyResult,
)
from fusion_channel.spi import ChannelAdapter, CredentialField

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://ntfy.sh"
DEFAULT_TIMEOUT = 10.0


@register
class NtfyNotifyAdapter(HttpAdapterMixin, ChannelAdapter):
    # Sink adapter: notification fan-out to an ntfy topic (console
    # businessnotify.go semantics). Best effort by contract: an
    # unconfigured or unreachable ntfy never raises — send reports a
    # SendResult error and the outbox retry schedule takes over.
    # config["http_transport"] injects httpx.MockTransport for tests.
    # Credentials: token (Bearer, optional), topic (required).

    @classmethod
    def adapter_id(cls) -> str:
        return "ntfy_notify"

    @classmethod
    def capabilities(cls) -> ChannelCapabilities:
        return matrix_capabilities(cls.adapter_id())

    @classmethod
    def credential_schema(cls) -> list[CredentialField]:
        return [
            CredentialField("topic", required=True, secret=False),
            CredentialField("token", required=False, secret=True),
        ]

    def verify_request(self, request: ChannelRequest) -> VerifyResult:
        logger.debug("ntfy verify bypassed channel=%s (sink-only)", self.channel_id)
        return VerifyResult(ok=True)

    def parse_inbound(self, request):
        raise NotImplementedError("ntfy_notify is a sink-only adapter")

    async def send(self, message: OutboundMessage) -> SendResult:
        topic = self.credentials.get("topic", "")
        if not topic:
            return SendResult(ok=False, error="ntfy topic not configured")
        base = str(self.config.get("base_url", DEFAULT_BASE_URL)).rstrip("/")
        first_line = message.text.strip().splitlines()[0] if message.text.strip() else ""
        title = str(message.meta.get("title") or first_line)[:200]
        rendered = message.meta.get("rendered") or {}
        text = rendered.get("text") or message.text
        kind = str(message.meta.get("kind") or "")
        payload = {
            "topic": topic,
            "title": title,
            "message": text,
            "tags": kind,
        }
        token = self.credentials.get("token") or ""
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            async with self._client() as client:
                response = await client.post(
                    base + "/" + topic,
                    json=payload,
                    headers=headers,
                    timeout=self.config.get("timeout", DEFAULT_TIMEOUT),
                )
        except Exception as exc:
            logger.error("ntfy send failed channel=%s err=%s", self.channel_id, redact_secrets(str(exc)))
            return SendResult(ok=False, error="ntfy send error: " + redact_secrets(str(exc)))
        if response.status_code != 200:
            body = response.text[:200]
            logger.error("ntfy send rejected channel=%s status=%d body=%s", self.channel_id, response.status_code, body)
            return SendResult(ok=False, error=f"ntfy send rejected status={response.status_code}")
        logger.info("ntfy sent channel=%s topic=%s", self.channel_id, topic)
        return SendResult(ok=True, provider_message_id=response.headers.get("X-Message-ID", ""))

    async def test_connection(self) -> TestResult:
        # Static check: a live publish would land a real notification.
        missing = [name for name in ("topic",) if not self.credentials.get(name)]
        if missing:
            return TestResult(ok=False, detail="missing: " + ",".join(missing))
        return TestResult(ok=True, detail="static check ok (no live publish)")

    def http_client_kwargs(self) -> dict:
        return {}
