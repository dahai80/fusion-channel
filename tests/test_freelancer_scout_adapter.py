from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request

import pytest

from fusion_channel.adapters.freelancer_scout import (
    FreelancerClient,
    FreelancerScoutAdapter,
    SafeRedirectHandler,
    ScoutAPIError,
    collect_projects,
)
from fusion_channel.registry import ChannelRegistry
from fusion_channel.storage import MemoryStore


def envelope(project_id=101, description="Original full requirements"):
    return {
        "status": "success",
        "result": {
            "projects": [
                {
                    "id": project_id,
                    "title": "Build a customer portal",
                    "seo_url": "python/build-customer-portal",
                    "description": description,
                    "preview_description": "Short preview",
                    "currency": {"id": 1, "code": "USD"},
                    "budget": {"minimum": 500, "maximum": 1000},
                    "type": "fixed",
                    "jobs": [{"id": 3, "name": "Python"}],
                    "status": "active",
                    "submitdate": 1780000000,
                    "time_updated": 1780000100,
                    "bid_stats": {"bid_count": 4, "bid_avg": 700},
                }
            ],
            "total_count": 1,
        },
        "request_id": "req-1",
    }


def raw_envelope(project_id=101, description="Original full requirements"):
    return json.dumps(envelope(project_id, description)).encode()


def adapter(config=None):
    return FreelancerScoutAdapter("scout", {"oauth_token": ""}, config or {})


class TestClientConformance:
    # Ported from console scripts/test_freelancer_scout.py ClientTest: the
    # official-API read-only request contract must survive the port.

    def test_fetch_uses_read_only_official_request(self):
        requests = []

        def transport(request, timeout):
            requests.append((request, timeout))
            return raw_envelope()

        client = FreelancerClient(token="private-token", transport=transport)
        raw, data = client.fetch_page("portal", 20, 40, 500, 2000)
        request, timeout = requests[0]
        parts = urlsplit(request.full_url)
        params = parse_qs(parts.query)
        assert (parts.scheme, parts.netloc, parts.path) == (
            "https",
            "www.freelancer.com",
            "/api/projects/0.1/projects/active/",
        )
        assert params["query"] == ["portal"]
        assert params["limit"] == ["20"]
        assert params["offset"] == ["40"]
        assert params["min_avg_price"] == ["500"]
        assert params["max_avg_price"] == ["2000"]
        assert params["full_description"] == ["true"]
        assert params["job_details"] == ["true"]
        assert request.get_method() == "GET"
        assert request.get_header("Freelancer-oauth-v1") == "private-token"
        assert "token" not in params
        assert timeout == 30
        assert raw == raw_envelope()
        assert data["status"] == "success"

    def test_anonymous_request_has_no_authorization_or_query_token(self):
        requests = []

        def transport(request, timeout):
            requests.append(request)
            return raw_envelope()

        FreelancerClient(transport=transport).fetch_page("", 10, 0, None, None)
        request = requests[0]
        assert request.get_header("Freelancer-oauth-v1") is None
        assert "token" not in parse_qs(urlsplit(request.full_url).query)

    def test_cross_origin_redirect_drops_oauth_and_blocks_sensitive_header(self):
        original = Request("https://www.freelancer.com/api/projects/0.1/projects/active/")
        original.add_header("Freelancer-OAuth-V1", "private-token")
        handler = SafeRedirectHandler()
        result = handler.redirect_request(original, None, 302, "Found", {}, "https://cdn.example.test/projects.json")
        assert result.get_header("Freelancer-oauth-v1") is None
        assert result.get_header("Authorization") is None

    def test_cross_origin_redirect_with_stuck_header_is_refused(self):
        import io

        class StuckRedirect(HTTPRedirectHandler):
            def redirect_request(self, request, fp, code, message, headers, new_url):
                redirected = Request(new_url)
                redirected.add_unredirected_header("Freelancer-OAuth-V1", "private-token")
                return redirected

        class DoubleHandler(SafeRedirectHandler, StuckRedirect):
            pass

        original = Request("https://www.freelancer.com/api/projects/0.1/projects/active/")
        original.add_header("Freelancer-OAuth-V1", "private-token")
        handler = DoubleHandler()
        with pytest.raises(ScoutAPIError, match="sensitive header"):
            handler.redirect_request(original, io.BytesIO(), 302, "Found", {}, "https://cdn.example.test/projects.json")

    def test_network_error_does_not_expose_oauth_token(self):
        def transport(request, timeout):
            raise RuntimeError("private-token")

        with pytest.raises(ScoutAPIError) as error:
            FreelancerClient(token="private-token", transport=transport).fetch_page("", 10, 0, None, None)
        assert "private-token" not in str(error.value)

    def test_tls_dns_proxy_boundary_failure_is_visible_and_typed(self):
        from urllib.error import URLError

        def transport(request, timeout):
            raise URLError("connection refused at TLS handshake")

        with pytest.raises(ScoutAPIError, match="Freelancer API transport failed: URLError"):
            FreelancerClient(token="unused", transport=transport).fetch_page("", 10, 0, None, None)

    def test_api_error_is_visible(self):
        def transport(request, timeout):
            return b'{"status":"error","message":"Permission denied"}'

        with pytest.raises(ScoutAPIError, match="Permission denied"):
            FreelancerClient(transport=transport).fetch_page("", 10, 0, None, None)

    def test_malformed_json_is_visible(self):
        with pytest.raises(ScoutAPIError, match="invalid JSON"):
            FreelancerClient(transport=lambda request, timeout: b"not-json").fetch_page("", 10, 0, None, None)


class TestCollectionConformance:
    # Ported from console ScoutStore tests: normalization and filter
    # semantics move with the adapter; raw-file persistence stays console-side.

    def fake_client(self, envelopes):
        class FakeClient:
            def __init__(self, items):
                self.items = items

            def fetch_page(self, *args):
                item = self.items.pop(0)
                return json.dumps(item).encode(), item

        return FakeClient(envelopes)

    def test_collect_normalizes_lead_shape(self):
        leads = collect_projects(self.fake_client([envelope()]), "", 10, 1, None, None)
        assert len(leads) == 1
        lead = leads[0]
        assert lead["project_id"] == 101
        assert lead["description"] == "Original full requirements"
        assert lead["url"] == "https://www.freelancer.com/projects/python/build-customer-portal"
        assert lead["budget"] == {"minimum": 500, "maximum": 1000}
        assert lead["collected_at"].endswith("Z")

    def test_collect_skips_excluded_currency_projects(self):
        usd = envelope(project_id=201)
        inr = envelope(project_id=202)
        inr["result"]["projects"][0]["currency"] = {"id": 104, "code": "INR"}
        page = {
            "status": "success",
            "result": {"projects": [inr["result"]["projects"][0], usd["result"]["projects"][0]]},
        }
        leads = collect_projects(self.fake_client([page]), "", 10, 1, None, None)
        assert [lead["project_id"] for lead in leads] == [201]

    def test_collect_skips_duplicate_in_run(self):
        leads = collect_projects(
            self.fake_client([envelope(project_id=301), envelope(project_id=301)]), "", 10, 5, None, None
        )
        assert [lead["project_id"] for lead in leads] == [301]

    def test_invalid_project_id_fails(self):
        data = envelope()
        data["result"]["projects"][0]["id"] = "missing"
        with pytest.raises(ScoutAPIError, match="numeric id"):
            collect_projects(self.fake_client([data]), "", 10, 1, None, None)

    def test_short_page_stops_pagination(self):
        client = self.fake_client([envelope()])
        leads = collect_projects(client, "", 10, 5, None, None)
        assert len(leads) == 1
        assert client.items == []

    def test_empty_page_is_counted(self):
        data = {"status": "success", "result": {"projects": []}}
        leads = collect_projects(self.fake_client([data]), "", 10, 1, None, None)
        assert leads == []

    def test_second_collection_update_semantics(self):
        first = collect_projects(self.fake_client([envelope(101)]), "", 10, 1, None, None)
        second = collect_projects(
            self.fake_client([envelope(101, description="Updated requirements")]), "", 10, 1, None, None
        )
        assert first[0]["description"] == "Original full requirements"
        assert second[0]["description"] == "Updated requirements"
        assert first[0]["project_id"] == second[0]["project_id"]


class TestAdapterPipeline:
    async def test_poll_runs_through_handle_inbound(self):
        async def scout_fetch(client, limit, pages, min_budget, max_budget):
            assert limit == 20 and pages == 1
            return [
                {
                    "project_id": 101,
                    "url": "https://www.freelancer.com/projects/python/build-customer-portal",
                    "title": "Build a customer portal",
                    "description": "Original full requirements",
                    "budget": {"minimum": 500, "maximum": 1000},
                }
            ]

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
        registry.adapters["scout"] = adapter({"scout_fetch": scout_fetch})
        results = await registry.poll()
        assert len(results) == 1
        result = results[0]
        assert result.envelope is not None
        assert result.envelope.message_id == "freelancer:101"
        assert result.envelope.raw["project_id"] == 101

    async def test_poll_without_transport_is_a_no_op(self):
        results = await adapter().poll()
        assert results == []

    def test_parse_inbound_rejects_non_lead_payload(self):
        from fusion_channel.models import ChannelRequest

        request = ChannelRequest(method="GET", url="x", json_body={"nope": True})
        with pytest.raises(ValueError):
            adapter().parse_inbound(request)

    async def test_send_is_source_only(self):
        result = await adapter().send(_outbound())
        assert result.ok is False

    async def test_test_connection_static(self):
        result = await adapter().test_connection()
        assert result.ok is True

    def test_capabilities_source_only(self):
        caps = adapter().capabilities()
        assert caps.CAN_RECEIVE is True
        assert caps.CAN_SEND is False

    def test_registered_in_adapter_registry(self):
        from fusion_channel.adapters import ADAPTERS

        assert ADAPTERS["freelancer_scout"] is FreelancerScoutAdapter


def _outbound():
    from fusion_channel.models import Conversation, OutboundMessage

    return OutboundMessage(
        channel_id="scout",
        conversation=Conversation(type="direct", id="x"),
        text="hello",
    )
