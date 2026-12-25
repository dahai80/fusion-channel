from __future__ import annotations

import json
import logging
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fusion_channel.adapters import register
from fusion_channel.capabilities import ChannelCapabilities, matrix_capabilities
from fusion_channel.models import (
    ChannelRequest,
    Conversation,
    ExternalIdentity,
    InboundEnvelope,
    OutboundMessage,
    SendResult,
    TestResult,
    VerifyResult,
)
from fusion_channel.spi import ChannelAdapter, CredentialField

logger = logging.getLogger(__name__)

API_URL = "https://www.freelancer.com/api/projects/0.1/projects/active/"
PROJECT_URL = "https://www.freelancer.com/projects/"
POLL_INTERVAL_DEFAULT = 7200

# Projects quoted in these currencies are dropped at collection time before
# they ever reach the lead queue (operator rule 2026-12-23: no INR bids).
EXCLUDED_CURRENCIES = {"INR"}


class ScoutAPIError(RuntimeError):
    pass


class SafeRedirectHandler(HTTPRedirectHandler):
    # OAuth token must never survive a cross-origin redirect: drop the
    # header, and refuse the redirect outright if the library re-attaches it.
    def redirect_request(self, request, fp, code, message, headers, new_url):
        redirected = super().redirect_request(request, fp, code, message, headers, new_url)
        if redirected is None:
            return None
        original_host = (urlsplit(request.full_url).hostname or "").lower()
        new_host = (urlsplit(redirected.full_url).hostname or "").lower()
        sensitive = "freelancer-oauth-v1"
        if original_host != new_host:
            supplied = dict(request.headers)
            supplied.update(request.unredirected_hdrs)
            if sensitive in {name.lower() for name in supplied}:
                redirected.remove_header("Freelancer-OAuth-V1")
                redirected.headers.pop("Freelancer-oauth-v1", None)
            if any(name.lower() == sensitive for name in redirected.headers) or any(
                name.lower() == sensitive for name in redirected.unredirected_hdrs
            ):
                raise ScoutAPIError("Cross-origin redirect contains a sensitive header")
        return redirected


class FreelancerClient:
    # Read-only official-API client. GET requests only; the OAuth token rides
    # a header, never the query string. transport is injectable for tests.
    def __init__(self, token=None, transport=None, timeout=30):
        self.token = token
        self.transport = transport or self._transport
        self.timeout = timeout

    def _transport(self, request, timeout):
        try:
            with build_opener(SafeRedirectHandler()).open(request, timeout=timeout) as response:
                return response.read()
        except Exception as exc:
            raise ScoutAPIError(f"Freelancer HTTPS request failed: {type(exc).__name__}") from exc

    def fetch_page(self, query, limit, offset, min_budget, max_budget):
        params = {
            "query": query,
            "limit": limit,
            "offset": offset,
            "full_description": "true",
            "job_details": "true",
        }
        if min_budget is not None:
            params["min_avg_price"] = min_budget
        if max_budget is not None:
            params["max_avg_price"] = max_budget
        headers = {"User-Agent": "fusion-channel-scout/1.0"}
        if self.token:
            headers["Freelancer-OAuth-V1"] = self.token
        request = Request(API_URL + "?" + urlencode(params), headers=headers, method="GET")
        logger.info("scout fetching active projects offset=%d limit=%d", offset, limit)
        try:
            raw = self.transport(request, self.timeout)
        except ScoutAPIError:
            raise
        except Exception as exc:
            raise ScoutAPIError(f"Freelancer API transport failed: {type(exc).__name__}") from exc
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ScoutAPIError("Freelancer API returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise ScoutAPIError("Freelancer API response is not an object")
        if data.get("status") != "success":
            raise ScoutAPIError("Freelancer API error: %s" % (data.get("message") or "unknown error"))
        result = data.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("projects"), list):
            raise ScoutAPIError("Freelancer API response has no project list")
        return raw, data


def normalize_project(project: dict, collected_at: str, raw_file: str = "") -> dict:
    # API project payload -> acquisition candidate lead (console scout shape).
    seo_url = project.get("seo_url")
    return {
        "project_id": project["id"],
        "url": PROJECT_URL + seo_url if seo_url else None,
        "title": project.get("title"),
        "description": project.get("description") or project.get("preview_description"),
        "preview_description": project.get("preview_description"),
        "currency": project.get("currency"),
        "budget": project.get("budget"),
        "hourly_project_info": project.get("hourly_project_info"),
        "type": project.get("type"),
        "jobs": project.get("jobs"),
        "status": project.get("status"),
        "submitdate": project.get("submitdate"),
        "time_submitted": project.get("time_submitted"),
        "time_updated": project.get("time_updated"),
        "bid_stats": project.get("bid_stats"),
        "owner_id": project.get("owner_id"),
        "collected_at": collected_at,
        "raw_file": raw_file,
    }


def collect_projects(
    client: FreelancerClient, query: str, limit: int, pages: int, min_budget=None, max_budget=None
) -> list[dict]:
    # Multi-page read-only collection with the console scout's semantics:
    # per-run dedup, excluded-currency drop, strict numeric ids, short-page
    # pagination stop. Returns normalized leads.
    collected: list[dict] = []
    seen_this_run: set[int] = set()
    for page in range(pages):
        _, data = client.fetch_page(query, limit, page * limit, min_budget, max_budget)
        projects = data["result"]["projects"]
        for project in projects:
            project_id = project.get("id") if isinstance(project, dict) else None
            if isinstance(project_id, bool) or not isinstance(project_id, int):
                raise ScoutAPIError("Freelancer project has no numeric id")
            if project_id in seen_this_run:
                logger.info("scout skipping duplicate project in current response id=%d", project_id)
                continue
            seen_this_run.add(project_id)
            currency = project.get("currency") if isinstance(project, dict) else None
            code = currency.get("code") if isinstance(currency, dict) else None
            if code in EXCLUDED_CURRENCIES:
                logger.info("scout skipping excluded-currency project id=%d currency=%s", project_id, code)
                continue
            collected.append(normalize_project(project, _utc_now()))
        logger.info("scout fetched project page page=%d projects=%d", page + 1, len(projects))
        if len(projects) < limit:
            break
    return collected


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@register
class FreelancerScoutAdapter(ChannelAdapter):
    # Pull-mode source adapter: read-only freelancer.com active-project
    # search normalized into acquisition candidates. No webhook to verify —
    # TLS + OAuth are the trust boundary; the API surface is official and
    # read-only (GET, no mailbox or account mutation).
    # config["scout_fetch"] injects a fetch callable for tests:
    #   async def scout_fetch(query, limit, pages, min_budget, max_budget) -> list[dict]

    @classmethod
    def adapter_id(cls) -> str:
        return "freelancer_scout"

    @classmethod
    def capabilities(cls) -> ChannelCapabilities:
        return matrix_capabilities(cls.adapter_id())

    @classmethod
    def credential_schema(cls) -> list[CredentialField]:
        return [
            CredentialField("oauth_token", required=False, secret=True),
        ]

    def verify_request(self, request: ChannelRequest) -> VerifyResult:
        logger.debug("scout verify bypassed channel=%s (pull-mode TLS boundary)", self.channel_id)
        return VerifyResult(ok=True)

    def parse_inbound(self, request: ChannelRequest) -> InboundEnvelope:
        lead = request.json_body
        if not isinstance(lead, dict) or not isinstance(lead.get("project_id"), int):
            raise ValueError("scout payload is not a normalized lead")
        project_id = lead["project_id"]
        title = str(lead.get("title") or "")
        description = str(lead.get("description") or lead.get("preview_description") or "")
        budget = lead.get("budget") or {}
        summary = f"scout lead {title}\n{description[:2000]}\nbudget={budget.get('minimum')}-{budget.get('maximum')}"
        return InboundEnvelope(
            channel_id=self.channel_id,
            message_id=f"freelancer:{project_id}",
            conversation=Conversation(type="direct", id="freelancer-scout"),
            sender=ExternalIdentity(channel_id=self.channel_id, external_id=f"freelancer:{project_id}"),
            text=summary,
            raw=lead,
        )

    async def poll(self) -> list[ChannelRequest]:
        # One poll = `pages` pages of the configured query, normalized to
        # lead dicts carried as ChannelRequest bodies. Every request then
        # flows through the standard handle_inbound pipeline (dedup on
        # message_id "freelancer:<project_id>").
        fetch = self.config.get("scout_fetch")
        if fetch is None:
            logger.warning("scout poll skipped channel=%s: no scout_fetch transport configured", self.channel_id)
            return []
        limit = int(self.config.get("query_limit", 20))
        pages = int(self.config.get("pages", 1))
        min_budget = self.config.get("min_budget")
        max_budget = self.config.get("max_budget")
        token = self.credentials.get("oauth_token") or None
        client = FreelancerClient(token=token)
        try:
            leads = await fetch(client, limit, pages, min_budget, max_budget)
        except Exception as exc:
            logger.error("scout poll failed channel=%s err=%s", self.channel_id, exc)
            return []
        logger.info("scout polled channel=%s leads=%d", self.channel_id, len(leads))
        return [
            ChannelRequest(method="GET", url=str(lead.get("url") or PROJECT_URL), body=b"", json_body=lead)
            for lead in leads
            if isinstance(lead, dict)
        ]

    async def send(self, message: OutboundMessage) -> SendResult:
        return SendResult(ok=False, error="freelancer_scout is a source-only adapter")

    async def test_connection(self) -> TestResult:
        # Static check: a live fetch would burn API quota; the poll path
        # reports transport errors in its own logs.
        token = self.credentials.get("oauth_token")
        return TestResult(ok=True, detail="static check ok%s" % (" (oauth token set)" if token else " (anonymous)"))


def load_token(env_value: str | None = None):
    # Token resolution order mirrors the console scout: env first, macOS
    # keychain second, anonymous read-only access as the degraded default.
    import os
    import subprocess

    token = (env_value or os.environ.get("FREELANCER_OAUTH_TOKEN", "")).strip()
    if token:
        return token
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", "freelancer", "-a", "oauth", "-w"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        token = result.stdout.strip()
        if token:
            return token
        raise ScoutAPIError("macOS keychain returned an empty Freelancer token")
    except ScoutAPIError:
        raise
    except Exception as exc:
        if os.environ.get("FREELANCER_KEYCHAIN_REQUIRED") == "1":
            raise ScoutAPIError("Freelancer keychain token required but unavailable") from exc
        logger.info("no keychain token; using public read-only project access err=%s", type(exc).__name__)
        return None
