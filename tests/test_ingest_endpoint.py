from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from fusion_channel.adapters.freelancer_scout import FreelancerScoutAdapter
from fusion_channel.fastapi import build_ingest_router
from fusion_channel.registry import ChannelRegistry
from fusion_channel.storage import MemoryStore


def build_app(registry):
    app = FastAPI()
    app.include_router(build_ingest_router(registry))
    return app


def registry_with_scout(sinks=None):
    async def scout_fetch(client, limit, pages, min_budget, max_budget):
        return []

    registry = ChannelRegistry(store=MemoryStore())
    registry.channels["scout"] = type(
        "Cfg",
        (),
        {
            "id": "scout",
            "inbound": type("In", (), {"verify": "disabled", "archive": "full"})(),
            "groups": [],
            "mentions_required": False,
            "require_bound_identity": False,
            "extra": {},
        },
    )()
    registry.adapters["scout"] = FreelancerScoutAdapter("scout", {}, {"scout_fetch": scout_fetch})
    return registry


class FakeSinks:
    def __init__(self, status=200, fail=False):
        self.calls = []
        self.status = status
        self.fail = fail

    def transport(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if self.fail:
                raise httpx.ConnectError("sink down")
            self.calls.append((str(request.url), request.read()))
            return httpx.Response(self.status)

        return httpx.MockTransport(handler)


class TestIngestEndpoint:
    def _client(self, registry):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app(registry)), base_url="http://t")

    @pytest.mark.asyncio
    async def test_ingest_accepts_normalized_lead(self):
        registry = registry_with_scout()
        async with self._client(registry) as client:
            response = await client.post(
                "/v1/channel/ingest",
                json={
                    "channel_id": "scout",
                    "payload": {"project_id": 101, "title": "Portal", "description": "d"},
                },
            )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "accepted"
        assert body["message_id"] == "freelancer:101"

    @pytest.mark.asyncio
    async def test_ingest_unknown_channel_404(self):
        registry = registry_with_scout()
        async with self._client(registry) as client:
            response = await client.post("/v1/channel/ingest", json={"channel_id": "nope", "payload": {}})
        assert response.status_code == 404
        assert response.json()["status"] == "unknown_channel"

    @pytest.mark.asyncio
    async def test_ingest_requires_channel_id(self):
        registry = registry_with_scout()
        async with self._client(registry) as client:
            response = await client.post("/v1/channel/ingest", json={"payload": {}})
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_ingest_invalid_json(self):
        registry = registry_with_scout()
        async with self._client(registry) as client:
            response = await client.post(
                "/v1/channel/ingest", content=b"not-json", headers={"Content-Type": "application/json"}
            )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_ingest_duplicate_is_counted_not_dropped(self):
        registry = registry_with_scout()
        async with self._client(registry) as client:
            first = await client.post(
                "/v1/channel/ingest",
                json={
                    "channel_id": "scout",
                    "payload": {"project_id": 101, "title": "Portal", "description": "d"},
                },
            )
            second = await client.post(
                "/v1/channel/ingest",
                json={
                    "channel_id": "scout",
                    "payload": {"project_id": 101, "title": "Portal", "description": "d"},
                },
            )
        assert first.status_code == 200
        assert second.status_code == 200
        assert second.json()["status"] == "duplicate"

    @pytest.mark.asyncio
    async def test_ingest_fans_out_to_registered_webhook_sink(self):
        registry = registry_with_scout()
        sink = FakeSinks()
        registry.webhook_transport = sink.transport()
        registry.register_webhook_sink("https://consumer.example.test/hook")
        async with self._client(registry) as client:
            response = await client.post(
                "/v1/channel/ingest",
                json={
                    "channel_id": "scout",
                    "payload": {"project_id": 101, "title": "Portal", "description": "d"},
                },
            )
        assert response.status_code == 200
        assert len(sink.calls) == 1
        url, body = sink.calls[0]
        assert url == "https://consumer.example.test/hook"
        assert b"freelancer:101" in body

    @pytest.mark.asyncio
    async def test_ingest_sink_failure_never_breaks_acceptance(self):
        registry = registry_with_scout()
        sink = FakeSinks(fail=True)
        registry.webhook_transport = sink.transport()
        registry.register_webhook_sink("https://consumer.example.test/hook")
        async with self._client(registry) as client:
            response = await client.post(
                "/v1/channel/ingest",
                json={
                    "channel_id": "scout",
                    "payload": {"project_id": 101, "title": "Portal", "description": "d"},
                },
            )
        assert response.status_code == 200
        assert response.json()["status"] == "accepted"

    @pytest.mark.asyncio
    async def test_ingest_sink_rejects_non_2xx_logged_not_raised(self):
        registry = registry_with_scout()
        sink = FakeSinks(status=500)
        registry.webhook_transport = sink.transport()
        registry.register_webhook_sink("https://consumer.example.test/hook")
        async with self._client(registry) as client:
            response = await client.post(
                "/v1/channel/ingest",
                json={
                    "channel_id": "scout",
                    "payload": {"project_id": 101, "title": "Portal", "description": "d"},
                },
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_webhook_sink_requires_https(self):
        from fusion_channel.config import ConfigError

        registry = registry_with_scout()
        with pytest.raises(ConfigError):
            registry.register_webhook_sink("http://insecure.example.test/hook")
        registry.register_webhook_sink("http://localhost:9000/hook")

    @pytest.mark.asyncio
    async def test_ingest_health(self):
        registry = registry_with_scout()
        async with self._client(registry) as client:
            response = await client.get("/v1/channel/ingest/health")
        assert response.status_code == 200
        assert response.json() == {"sinks": 0}
