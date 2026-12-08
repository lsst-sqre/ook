"""Tests for the UrlChecker service."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import httpx2
import pytest
import respx
import structlog

import ook
from ook.config import Configuration, config
from ook.domain.linkcheck import (
    CheckResult,
    LinkState,
    LinkStatus,
    RetryLadderConfig,
    evaluate_outcome,
)
from ook.domain.redirects import MAX_REDIRECTS
from ook.factory import Factory
from ook.services.guardedhttp import GuardedTransport, create_guarded_client
from ook.services.linkcheck import HostResolver, UrlChecker
from ook.services.linkcheck import _urlchecker as urlchecker
from tests.support.guardedhttp import (
    FakeConnection,
    FakeNetworkBackend,
    FakeRequest,
    raw_response,
)

PUBLIC_IP = "93.184.216.34"
"""A public (globally-routable) IPv4 address for fake DNS resolution."""

FASTLY_IP = "151.101.192.223"
"""A Fastly address serving both pypi.org and docs.python.org."""


def make_checker(
    http_client: httpx2.AsyncClient,
    *,
    max_concurrency: int = 10,
    host_interval: float = 0.0,
    request_timeout: float = 5.0,
    ip_map: dict[str, Sequence[str]] | None = None,
    user_agent: str | None = None,
    resolve_host: HostResolver | None = None,
) -> UrlChecker:
    """Create a UrlChecker with a fake DNS resolver.

    The fake resolver returns ``ip_map[host]`` when the host is mapped,
    and a public IP address otherwise, so tests never perform real DNS
    lookups. A test needing the resolver to fail, or to record what it
    was asked, passes its own ``resolve_host`` instead. The User-Agent
    defaults to the configured default so tests exercise the production
    header unless they override it.
    """

    async def resolve_mapped_host(host: str) -> Sequence[str]:
        if ip_map is not None and host in ip_map:
            return ip_map[host]
        return [PUBLIC_IP]

    return UrlChecker(
        http_client=http_client,
        logger=structlog.get_logger("test"),
        request_timeout=timedelta(seconds=request_timeout),
        max_concurrency=max_concurrency,
        host_interval=timedelta(seconds=host_interval),
        resolve_host=resolve_host or resolve_mapped_host,
        user_agent=(
            user_agent
            if user_agent is not None
            else config.linkcheck_user_agent
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "mailto:someone@example.com",
        "ftp://example.com/file.txt",
        "javascript:void(0)",
        "http://[invalid",
        "not a url",
        "",
    ],
)
async def test_unsupported_inputs_never_fetched(
    url: str,
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """Non-http(s) schemes and malformed URLs are classified as
    unsupported without any network fetch.
    """
    checker = make_checker(http_client)
    outcome = await checker.check(url)
    assert outcome.result is CheckResult.unsupported
    assert outcome.status_code is None
    assert outcome.error is not None
    assert len(httpx2_mock.calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/status",
        "http://10.0.0.5/",
        "http://192.168.1.10/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[fd00::1]/",
        "http://0.0.0.0/",
    ],
)
async def test_private_ip_literals_blocked(
    url: str,
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """Literal private, loopback, and link-local IP hosts are never
    fetched and come back unsupported.
    """
    checker = make_checker(http_client)
    outcome = await checker.check(url)
    assert outcome.result is CheckResult.unsupported
    assert outcome.error is not None
    assert len(httpx2_mock.calls) == 0


@pytest.mark.asyncio
async def test_private_hostname_blocked(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A hostname resolving to a private address is never fetched."""
    checker = make_checker(
        http_client, ip_map={"internal.example.com": ["10.1.2.3"]}
    )
    outcome = await checker.check("http://internal.example.com/page")
    assert outcome.result is CheckResult.unsupported
    assert outcome.error is not None
    assert len(httpx2_mock.calls) == 0


@pytest.mark.asyncio
async def test_dns_failure_is_failure(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A hostname that fails to resolve is a check failure (broken
    link), not an unsupported URL.
    """

    async def resolve_host(host: str) -> Sequence[str]:
        raise socket.gaierror(8, "nodename nor servname provided")

    checker = UrlChecker(
        http_client=http_client,
        logger=structlog.get_logger("test"),
        request_timeout=timedelta(seconds=5),
        user_agent=config.linkcheck_user_agent,
        resolve_host=resolve_host,
    )
    outcome = await checker.check("https://no-such-host.example.com/")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code is None
    assert outcome.error is not None
    assert len(httpx2_mock.calls) == 0


@pytest.mark.asyncio
async def test_head_success(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A URL whose HEAD request succeeds resolves in one request."""
    httpx2_mock.route(
        method="HEAD", path="/page", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/page")
    assert outcome.result is CheckResult.success
    assert outcome.status_code == 200
    assert outcome.redirect_status_code is None
    assert outcome.redirect_url is None
    assert outcome.error is None
    assert len(httpx2_mock.calls) == 1


@pytest.mark.asyncio
async def test_request_pinned_to_validated_address() -> None:
    """The socket connects to the exact address the SSRF guard validated,
    while the request URL keeps the hostname.

    This is the regression test for the DNS-rebinding TOCTOU fix: the
    socket target must be the guard-validated IP so the transport cannot
    re-resolve the hostname to an internal address at connect time. The
    pin lives at the socket layer, so the request itself is never
    rewritten: its URL host stays the hostname, with no ``Host`` override
    and no ``sni_hostname`` extension, and TLS uses the hostname.
    """
    requests: list[httpx2.Request] = []

    async def record(request: httpx2.Request) -> None:
        requests.append(request)

    backend = FakeNetworkBackend()
    async with create_guarded_client(
        network_backend=backend, event_hooks={"request": [record]}
    ) as client:
        checker = make_checker(client, ip_map={"example.com": [FASTLY_IP]})
        outcome = await checker.check("https://example.com/page")

    assert outcome.result is CheckResult.success
    # The socket target is the validated IP...
    assert backend.dialed == [(FASTLY_IP, 443)]
    [connection] = backend.connections
    # ...while TLS SNI and the Host header stay the hostname...
    assert connection.server_hostname == "example.com"
    assert [r.host_header for r in connection.requests] == ["example.com"]
    # ...because the request itself is never rewritten.
    [request] = requests
    assert request.url.host == "example.com"
    assert "sni_hostname" not in request.extensions


@pytest.mark.asyncio
async def test_redirect_hop_dialed_at_its_own_validated_address() -> None:
    """Each redirect hop connects to the address the guard validated for
    that hop's own host, not the first hop's.
    """

    def respond(connection: FakeConnection, request: FakeRequest) -> bytes:
        if connection.server_hostname == "example.com":
            return raw_response(
                301, {"Location": "https://docs.example.org/new"}
            )
        return raw_response(200)

    backend = FakeNetworkBackend(respond)
    async with create_guarded_client(network_backend=backend) as client:
        checker = make_checker(
            client,
            ip_map={
                "example.com": [PUBLIC_IP],
                "docs.example.org": [FASTLY_IP],
            },
        )
        outcome = await checker.check("https://example.com/old")

    assert outcome.result is CheckResult.success
    assert outcome.redirect_url == "https://docs.example.org/new"
    assert backend.dialed == [(PUBLIC_IP, 443), (FASTLY_IP, 443)]
    assert [c.server_hostname for c in backend.connections] == [
        "example.com",
        "docs.example.org",
    ]


@pytest.mark.asyncio
async def test_hostnames_sharing_an_address_get_distinct_connections() -> None:
    """Checking two hostnames that resolve to one address opens one
    connection per hostname.

    This is the 421 Misdirected Request regression (DM-56836): Fastly
    serves pypi.org and docs.python.org from the same addresses with
    different certificates, so a connection opened for one hostname must
    never carry the other's request, as it did when pinning rewrote the
    URL host to the IP and keyed the connection pool by address.
    """
    backend = FakeNetworkBackend()
    async with create_guarded_client(network_backend=backend) as client:
        checker = make_checker(
            client,
            ip_map={"pypi.org": [FASTLY_IP], "docs.python.org": [FASTLY_IP]},
        )
        first = await checker.check("https://pypi.org/")
        second = await checker.check(
            "https://docs.python.org/3/library/types.html"
        )

    assert first.result is second.result is CheckResult.success
    assert backend.dialed == [(FASTLY_IP, 443), (FASTLY_IP, 443)]
    assert [c.server_hostname for c in backend.connections] == [
        "pypi.org",
        "docs.python.org",
    ]
    assert [len(c.requests) for c in backend.connections] == [1, 1]


@pytest.mark.asyncio
async def test_identifying_headers_on_every_request(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """Every outgoing linkcheck request carries an identifying
    User-Agent and a browser-like Accept header, across the HEAD, the
    GET fallback, and each manual redirect hop.
    """
    httpx2_mock.route(
        method="HEAD", path="/old", headers={"Host": "example.com"}
    ).respond(301, headers={"Location": "https://example.com/new"})
    httpx2_mock.route(
        method="HEAD", path="/new", headers={"Host": "example.com"}
    ).respond(405)
    httpx2_mock.route(
        method="GET", path="/old", headers={"Host": "example.com"}
    ).respond(301, headers={"Location": "https://example.com/new"})
    httpx2_mock.route(
        method="GET", path="/new", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/old")
    assert outcome.result is CheckResult.success
    # HEAD /old (301 hop) -> HEAD /new (405) triggers the GET fallback,
    # which replays GET /old (301 hop) -> GET /new (200).
    assert len(httpx2_mock.calls) == 4

    # The default UA is the browser-prefixed hybrid carrying the running
    # version and repo URL (see config.linkcheck_user_agent).
    expected_user_agent = (
        "Mozilla/5.0 (X11; Linux x86_64; rv:100.0) Gecko/20100101 "
        f"Firefox/100.0 Ook-Linkcheck/{ook.__version__} "
        "(+https://github.com/lsst-sqre/ook)"
    )
    expected_accept = (
        "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    )
    for call in httpx2_mock.calls:
        assert call.request.headers["User-Agent"] == expected_user_agent
        assert call.request.headers["Accept"] == expected_accept
        # The Host header (virtual-host routing) is unchanged.
        assert call.request.headers["Host"] == "example.com"


@pytest.mark.asyncio
async def test_configured_user_agent_on_every_request(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A configured User-Agent overrides the default on every outgoing
    request, across the HEAD, the GET fallback, and each manual redirect
    hop.
    """
    httpx2_mock.route(
        method="HEAD", path="/old", headers={"Host": "example.com"}
    ).respond(301, headers={"Location": "https://example.com/new"})
    httpx2_mock.route(
        method="HEAD", path="/new", headers={"Host": "example.com"}
    ).respond(405)
    httpx2_mock.route(
        method="GET", path="/old", headers={"Host": "example.com"}
    ).respond(301, headers={"Location": "https://example.com/new"})
    httpx2_mock.route(
        method="GET", path="/new", headers={"Host": "example.com"}
    ).respond(200)

    custom_ua = "Custom-Linkcheck/9.9 (+https://example.org/bot)"
    checker = make_checker(http_client, user_agent=custom_ua)
    outcome = await checker.check("https://example.com/old")
    assert outcome.result is CheckResult.success
    assert len(httpx2_mock.calls) == 4

    for call in httpx2_mock.calls:
        assert call.request.headers["User-Agent"] == custom_ua
        # The Accept header is unchanged by the UA override.
        assert call.request.headers["Accept"] == (
            "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        )


@pytest.mark.asyncio
async def test_get_fallback_success(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A URL whose HEAD request errors falls back to GET."""
    httpx2_mock.route(
        method="HEAD", path="/no-head", headers={"Host": "example.com"}
    ).respond(405)
    httpx2_mock.route(
        method="GET", path="/no-head", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/no-head")
    assert outcome.result is CheckResult.success
    assert outcome.status_code == 200
    assert outcome.error is None
    assert len(httpx2_mock.calls) == 2


@pytest.mark.asyncio
async def test_get_fallback_failure(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A URL failing both HEAD and GET is a failure with the GET's
    status code.
    """
    httpx2_mock.route(
        method="HEAD", path="/missing", headers={"Host": "example.com"}
    ).respond(405)
    httpx2_mock.route(
        method="GET", path="/missing", headers={"Host": "example.com"}
    ).respond(404)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/missing")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code == 404
    assert outcome.error is not None
    assert "404" in outcome.error


@pytest.mark.asyncio
async def test_failure_includes_diagnostic_headers(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A 5xx failure captures edge-mitigation diagnostic headers in the
    error detail so production data distinguishes an edge block (e.g. a
    Cloudflare challenge) from a genuine origin error.

    A 5xx is used here so the diagnostic capture is exercised on its own;
    the 403 bot-protection annotation is covered separately.
    """
    headers = {
        "server": "cloudflare",
        "cf-mitigated": "challenge",
        "cf-ray": "8abc123def456-DFW",
    }
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(502, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(502, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code == 502
    assert outcome.error == (
        "HTTP 502 (server=cloudflare; cf-mitigated=challenge; "
        "cf-ray=8abc123def456-DFW)"
    )


@pytest.mark.asyncio
async def test_failure_omits_absent_diagnostic_headers(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """Only the diagnostic headers actually present on the terminal
    response are included; absent ones are omitted.
    """
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers={"cf-ray": "8abc123def456-DFW"})
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers={"cf-ray": "8abc123def456-DFW"})

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.error == "HTTP 403 (cf-ray=8abc123def456-DFW)"


@pytest.mark.asyncio
async def test_failure_without_diagnostic_headers_keeps_plain_format(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A failure whose terminal response carries none of the diagnostic
    headers keeps the plain ``HTTP {code}`` error format.
    """
    httpx2_mock.route(
        method="HEAD", path="/missing", headers={"Host": "example.com"}
    ).respond(404)
    httpx2_mock.route(
        method="GET", path="/missing", headers={"Host": "example.com"}
    ).respond(404)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/missing")
    assert outcome.result is CheckResult.failure
    assert outcome.error == "HTTP 404"


@pytest.mark.asyncio
async def test_bot_blocked_403_annotated(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A 403 carrying Cloudflare mitigation markers is annotated as
    likely bot-blocked, ahead of the captured diagnostics, so documenteer
    users don't chase a false broken-link warning.
    """
    headers = {
        "server": "cloudflare",
        "cf-mitigated": "block",
        "cf-ray": "8abc123def456-DFW",
    }
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code == 403
    assert outcome.error == (
        "HTTP 403 (likely blocked by bot protection; server=cloudflare; "
        "cf-mitigated=block; cf-ray=8abc123def456-DFW)"
    )


@pytest.mark.asyncio
async def test_bot_blocked_403_sets_structured_flag(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A bot-blocked 403 sets the structured ``is_bot_blocked`` flag on
    the outcome so downstream layers classify it without parsing the
    error prose.
    """
    headers = {"server": "cloudflare", "cf-mitigated": "block"}
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.is_bot_blocked is True


@pytest.mark.asyncio
async def test_403_non_cloudflare_server_not_bot_blocked(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """The widened rule stays scoped to Cloudflare: a 403 from a
    non-Cloudflare origin (e.g. ``server: nginx``) is a genuine failure,
    not an inconclusive block.
    """
    headers = {"server": "nginx"}
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.is_bot_blocked is False


@pytest.mark.asyncio
async def test_plain_403_is_not_bot_blocked(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A 403 without mitigation markers leaves ``is_bot_blocked`` false:
    it is a genuine failure, not an inconclusive block.
    """
    headers = {"cf-ray": "8abc123def456-DFW"}
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.is_bot_blocked is False


@pytest.mark.asyncio
async def test_bot_blocked_403_cf_mitigated_only(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A ``cf-mitigated`` header alone (no ``server: cloudflare``) is
    enough to mark a 403 as likely bot-blocked.
    """
    headers = {"cf-mitigated": "challenge"}
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.error == (
        "HTTP 403 (likely blocked by bot protection; cf-mitigated=challenge)"
    )


@pytest.mark.asyncio
async def test_403_server_cloudflare_is_bot_blocked(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A 403 served by Cloudflare (``server: cloudflare``) is treated as a
    likely bot block even without a ``cf-mitigated`` header: real-world
    reputation-based blocks return a plain 403 with only ``server:
    cloudflare`` and ``cf-ray``. ``blocked`` is inconclusive and
    rechecked, so this never fails a build on a link that is fine in a
    browser. The header value match is case-insensitive.
    """
    headers = {"server": "Cloudflare", "cf-ray": "8abc123def456-DFW"}
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.is_bot_blocked is True
    assert outcome.error == (
        "HTTP 403 (likely blocked by bot protection; server=Cloudflare; "
        "cf-ray=8abc123def456-DFW)"
    )


@pytest.mark.asyncio
async def test_403_server_cloudflare_lowercase_is_bot_blocked(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """The ``server: cloudflare`` match is case-insensitive, so a
    lowercase ``server`` value marks the 403 as bot-blocked too.
    """
    headers = {"server": "cloudflare"}
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.is_bot_blocked is True


@pytest.mark.asyncio
async def test_403_without_markers_keeps_plain_diagnostic(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A 403 whose only diagnostic header is ``cf-ray`` (no
    ``server: cloudflare`` and no ``cf-mitigated``) keeps the plain
    diagnostic format from #286, without the bot-protection annotation.
    """
    headers = {"cf-ray": "8abc123def456-DFW"}
    httpx2_mock.route(
        method="HEAD", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)
    httpx2_mock.route(
        method="GET", path="/blocked", headers={"Host": "example.com"}
    ).respond(403, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/blocked")
    assert outcome.result is CheckResult.failure
    assert outcome.error == "HTTP 403 (cf-ray=8abc123def456-DFW)"


@pytest.mark.asyncio
async def test_non_403_cloudflare_not_bot_annotated(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """The bot-protection annotation is scoped to 403s: a 503 served by
    Cloudflare is annotated as a transient server error (not a bot block),
    with the diagnostic headers still captured after it.
    """
    headers = {"server": "cloudflare", "cf-ray": "8abc123def456-DFW"}
    httpx2_mock.route(
        method="HEAD", path="/down", headers={"Host": "example.com"}
    ).respond(503, headers=headers)
    httpx2_mock.route(
        method="GET", path="/down", headers={"Host": "example.com"}
    ).respond(503, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/down")
    assert outcome.result is CheckResult.failure
    assert outcome.is_bot_blocked is False
    assert outcome.error == (
        "HTTP 503 (transient server error; server=cloudflare; "
        "cf-ray=8abc123def456-DFW)"
    )


@pytest.mark.asyncio
async def test_varnish_edge_headers_in_failure_detail(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A failure served by a Fastly/Varnish edge carries its ``via`` and
    ``x-served-by`` headers into the error detail, after the condition
    label, so the edge that answered is identifiable from the stored
    detail the way Cloudflare's ``server``/``cf-ray`` already are.
    """
    headers = {
        "via": "1.1 varnish",
        "x-served-by": "cache-xyz",
        "server": "Varnish",
    }
    httpx2_mock.route(
        method="HEAD", path="/misdirected", headers={"Host": "example.com"}
    ).respond(421, headers=headers)
    httpx2_mock.route(
        method="GET", path="/misdirected", headers={"Host": "example.com"}
    ).respond(421, headers=headers)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/misdirected")
    assert outcome.result is CheckResult.failure
    assert outcome.error == (
        "HTTP 421 (misdirected request; server=Varnish; via=1.1 varnish; "
        "x-served-by=cache-xyz)"
    )


@pytest.mark.asyncio
async def test_503_is_transient(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 is inconclusive immediately: no retry, ``is_transient`` set,
    and the error explains it is a transient server error.
    """
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    httpx2_mock.route().mock(side_effect=lambda request: httpx.Response(503))

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/down")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code == 503
    assert outcome.is_transient is True
    assert outcome.error == "HTTP 503 (transient server error)"
    # 503 is not retried, so no wait occurs.
    assert sleeps == []


@pytest.mark.asyncio
async def test_421_is_transient(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal 421 (misdirected request) is inconclusive immediately:
    the server refused the connection the request arrived on, not the URL,
    so ``is_transient`` is set, the error names the condition, and there is
    no in-run retry.
    """
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    methods: list[str] = []

    def responder(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(421)

    httpx2_mock.route().mock(side_effect=responder)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/misdirected")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code == 421
    assert outcome.is_transient is True
    assert outcome.is_bot_blocked is False
    assert outcome.error == "HTTP 421 (misdirected request)"
    # Only the usual HEAD→GET fallback; no wait and no retry on top.
    assert methods == ["HEAD", "GET"]
    assert sleeps == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior",
    [
        LinkState(
            url="https://example.com/misdirected",
            status=LinkStatus.ok,
            date_checked=datetime(2026, 10, 1, tzinfo=UTC),
            date_last_ok=datetime(2026, 10, 1, tzinfo=UTC),
            status_code=200,
        ),
        LinkState(
            url="https://example.com/misdirected",
            status=LinkStatus.failing,
            date_checked=datetime(2026, 10, 2, tzinfo=UTC),
            date_last_ok=datetime(2026, 10, 1, tzinfo=UTC),
            date_failing_since=datetime(2026, 10, 2, tzinfo=UTC),
            failure_count=2,
            status_code=404,
        ),
    ],
    ids=["ok", "failing"],
)
async def test_421_never_advances_the_ladder(
    prior: LinkState,
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A checked 421 lands in the inconclusive ``blocked`` disposition
    against a prior ``ok`` or ``failing`` state, leaving the failing→broken
    streak exactly as it was: a misdirected connection is no evidence the
    link is broken, and no evidence it recovered either.
    """
    httpx2_mock.route().mock(return_value=httpx.Response(421))

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/misdirected")
    state = evaluate_outcome(
        url="https://example.com/misdirected",
        prior=prior,
        outcome=outcome,
        ladder=RetryLadderConfig(),
    )
    assert state.status is LinkStatus.blocked
    assert state.status_code == 421
    assert state.failure_count == prior.failure_count
    assert state.date_failing_since == prior.date_failing_since


@pytest.mark.asyncio
async def test_429_retry_after_success(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 carrying ``Retry-After`` is retried once after the indicated
    delay; a successful retry records success and is not marked transient.
    """
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        # The first attempt (a HEAD; a 429 short-circuits the GET
        # fallback) is rate-limited; the single retry succeeds.
        if calls["n"] <= 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200)

    httpx2_mock.route().mock(side_effect=responder)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/rl")
    assert outcome.result is CheckResult.success
    assert outcome.status_code == 200
    assert outcome.is_transient is False
    # Retried once, after the header's delay.
    assert sleeps == [2.0]
    # HEAD (429, no GET fallback) on the first attempt, then HEAD (200)
    # on the retry.
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_429_retry_after_delay_capped(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A large ``Retry-After`` delay is capped at 60 seconds so a hostile
    or mistaken header cannot stall a check indefinitely.
    """
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 1:
            return httpx.Response(429, headers={"Retry-After": "300"})
        return httpx.Response(200)

    httpx2_mock.route().mock(side_effect=responder)

    # A generous request timeout so the cap under test is the 60 s ceiling,
    # not the timeout budget.
    checker = make_checker(http_client, request_timeout=120.0)
    outcome = await checker.check("https://example.com/rl")
    assert outcome.result is CheckResult.success
    assert sleeps == [60.0]


@pytest.mark.asyncio
async def test_persistent_429_is_transient(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 that is still rate-limited after the single retry is
    inconclusive: ``is_transient`` set and the error explains it.
    """
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "1"})

    httpx2_mock.route().mock(side_effect=responder)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/rl")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code == 429
    assert outcome.is_transient is True
    assert outcome.error == "HTTP 429 (rate limited)"
    # One retry was attempted after the header delay.
    assert sleeps == [1.0]
    # A 429 short-circuits the GET fallback, so only the HEAD is sent on
    # the first attempt and on the retry.
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_429_without_retry_after_is_transient_no_retry(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 without a ``Retry-After`` header is inconclusive without a
    retry: there is no signalled delay to honor.
    """
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429)

    httpx2_mock.route().mock(side_effect=responder)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/rl")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code == 429
    assert outcome.is_transient is True
    assert outcome.error == "HTTP 429 (rate limited)"
    # No retry without a header delay to honor.
    assert sleeps == []
    # Only the HEAD is sent: a 429 short-circuits the GET fallback.
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_429_retry_after_http_date(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``Retry-After`` given as an HTTP-date is honored as a delay from
    now.
    """
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    retry_at = datetime.now(tz=UTC) + timedelta(seconds=30)
    http_date = format_datetime(retry_at, usegmt=True)

    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 1:
            return httpx.Response(429, headers={"Retry-After": http_date})
        return httpx.Response(200)

    httpx2_mock.route().mock(side_effect=responder)

    # A generous timeout budget so the ~30 s date delay is not capped.
    checker = make_checker(http_client, request_timeout=120.0)
    outcome = await checker.check("https://example.com/rl")
    assert outcome.result is CheckResult.success
    assert len(sleeps) == 1
    # The delay is ~30 s from now, allowing for the elapsed test time.
    assert 20.0 <= sleeps[0] <= 30.0


@pytest.mark.asyncio
async def test_network_error_falls_back_to_get(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A transport error on HEAD (e.g. a server that drops HEAD
    requests) falls back to GET.
    """
    httpx2_mock.route(
        method="HEAD", path="/drops-head", headers={"Host": "example.com"}
    ).mock(side_effect=httpx2.RemoteProtocolError("Mock Error"))
    httpx2_mock.route(
        method="GET", path="/drops-head", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/drops-head")
    assert outcome.result is CheckResult.success
    assert outcome.status_code == 200


@pytest.mark.asyncio
async def test_timeout_is_failure_without_get_fallback(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A timeout on the HEAD request is an immediate failure; the GET
    fallback is not attempted (it would double the worst-case wait).
    """
    httpx2_mock.route(
        method="HEAD", path="/slow", headers={"Host": "example.com"}
    ).mock(side_effect=httpx2.ConnectTimeout("Mock Error"))

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/slow")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code is None
    assert outcome.error is not None
    assert "timed out" in outcome.error.lower()
    assert len(httpx2_mock.calls) == 1


@pytest.mark.asyncio
async def test_permanent_redirect_captured(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A permanent redirect resolves with the final location and the
    permanent redirect status code.
    """
    httpx2_mock.route(
        method="HEAD", path="/old", headers={"Host": "example.com"}
    ).respond(301, headers={"Location": "https://example.com/new"})
    httpx2_mock.route(
        method="HEAD", path="/new", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/old")
    assert outcome.result is CheckResult.success
    assert outcome.status_code == 200
    assert outcome.redirect_status_code == 301
    assert outcome.redirect_url == "https://example.com/new"


@pytest.mark.asyncio
async def test_temporary_redirect_captured(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A temporary redirect resolves with the final location and the
    temporary redirect status code.
    """
    httpx2_mock.route(
        method="HEAD", path="/moved", headers={"Host": "example.com"}
    ).respond(302, headers={"Location": "https://example.com/elsewhere"})
    httpx2_mock.route(
        method="HEAD", path="/elsewhere", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/moved")
    assert outcome.result is CheckResult.success
    assert outcome.status_code == 200
    assert outcome.redirect_status_code == 302
    assert outcome.redirect_url == "https://example.com/elsewhere"


@pytest.mark.asyncio
async def test_mixed_redirect_chain_is_temporary(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A chain mixing permanent and temporary redirects is reported as
    temporary: the source cannot safely be updated past a temporary hop.
    """
    httpx2_mock.route(
        method="HEAD", path="/a", headers={"Host": "example.com"}
    ).respond(301, headers={"Location": "https://example.com/b"})
    httpx2_mock.route(
        method="HEAD", path="/b", headers={"Host": "example.com"}
    ).respond(307, headers={"Location": "https://example.com/c"})
    httpx2_mock.route(
        method="HEAD", path="/c", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/a")
    assert outcome.result is CheckResult.success
    assert outcome.redirect_status_code == 307
    assert outcome.redirect_url == "https://example.com/c"


@pytest.mark.asyncio
async def test_relative_redirect_location(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A relative Location header is resolved against the request URL."""
    httpx2_mock.route(
        method="HEAD", path="/dir/old", headers={"Host": "example.com"}
    ).respond(308, headers={"Location": "/dir/new"})
    httpx2_mock.route(
        method="HEAD", path="/dir/new", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/dir/old")
    assert outcome.result is CheckResult.success
    assert outcome.redirect_status_code == 308
    assert outcome.redirect_url == "https://example.com/dir/new"


@pytest.mark.asyncio
async def test_repeated_location_headers_follow_the_first(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A hop carrying two ``Location`` headers follows the first value.

    ``headers.get("Location")`` joins repeated values with ``", "``, and
    joining that against the current hop percent-encodes the pair into a
    single URL naming neither target — one that keeps the origin's host, so
    it passes the SSRF guard and is fetched, and then 404s, reporting a
    working link as broken.
    """
    httpx2_mock.route(
        method="HEAD", path="/two", headers={"Host": "example.com"}
    ).respond(
        301,
        headers=[
            ("Location", "https://example.com/first"),
            ("Location", "https://example.com/second"),
        ],
    )
    first = httpx2_mock.route(
        method="HEAD", path="/first", headers={"Host": "example.com"}
    ).respond(200)
    second = httpx2_mock.route(
        method="HEAD", path="/second", headers={"Host": "example.com"}
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/two")

    assert outcome.result is CheckResult.success
    assert outcome.redirect_url == "https://example.com/first"
    assert first.call_count == 1
    assert second.call_count == 0


@pytest.mark.asyncio
async def test_redirect_to_private_host_blocked(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A redirect target resolving to a private address is never
    fetched; the SSRF guard applies to every hop.
    """
    httpx2_mock.route(
        method="HEAD", path="/sneaky", headers={"Host": "example.com"}
    ).respond(302, headers={"Location": "http://internal.example.com/secrets"})

    checker = make_checker(
        http_client, ip_map={"internal.example.com": ["192.168.0.10"]}
    )
    outcome = await checker.check("https://example.com/sneaky")
    assert outcome.result is CheckResult.unsupported
    assert outcome.error is not None
    # Only the public first hop was fetched.
    assert len(httpx2_mock.calls) == 1


@pytest.mark.asyncio
async def test_unencodable_host_is_failure(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A host label IDNA cannot encode is a check failure, not an escape.

    ``getaddrinfo`` reports an all-ASCII label longer than 63 characters
    as ``UnicodeEncodeError``, which is neither an ``OSError`` nor an
    ``httpx2.HTTPError``. Left to propagate it escapes ``check()``
    entirely and, through the service's ``asyncio.gather``, discards
    every other outcome in the batch.
    """

    async def resolve_host(host: str) -> Sequence[str]:
        raise UnicodeEncodeError("idna", host, 0, len(host), "label too long")

    checker = make_checker(http_client, resolve_host=resolve_host)
    outcome = await checker.check(f"https://{'a' * 70}.example.com/page")
    assert outcome.result is CheckResult.failure
    assert outcome.status_code is None
    assert outcome.error is not None
    assert len(httpx2_mock.calls) == 0


@pytest.mark.asyncio
async def test_redirect_hop_to_unencodable_host_is_failure(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A redirect to an IDNA-unencodable host is a check failure.

    The hop's host is chosen by the checked page, not by Ook, so the
    resolver failure it provokes must be classified rather than escape
    the batch.
    """
    unencodable = f"{'a' * 70}.example.com"
    httpx2_mock.route(
        method="HEAD", path="/go", headers={"Host": "example.com"}
    ).respond(302, headers={"Location": f"https://{unencodable}/target"})

    async def resolve_host(host: str) -> Sequence[str]:
        if host == unencodable:
            raise UnicodeEncodeError(
                "idna", host, 0, len(host), "label too long"
            )
        return [PUBLIC_IP]

    checker = make_checker(http_client, resolve_host=resolve_host)
    outcome = await checker.check("https://example.com/go")
    assert outcome.result is CheckResult.failure
    assert outcome.error is not None
    # Only the first hop was fetched.
    assert len(httpx2_mock.calls) == 1


def test_join_redirect_url_rejects_unparseable_location() -> None:
    """The redirect join converts an unparseable target to a check error.

    httpx2 resolves a ``Location`` itself for every 3xx, so a target it
    refuses outright never reaches this join; this is the backstop for
    the residue httpx2 accepts — a relative target that overflows the URL
    length limit only once joined, say — and for that httpx2 behavior
    changing. ``httpx2.InvalidURL`` is not an ``httpx2.HTTPError``, so
    without the conversion such a target would escape ``check()``.
    """
    with pytest.raises(urlchecker._InvalidRedirectError, match="malformed"):
        urlchecker._join_redirect_url(
            "https://example.com/page", "https://example.com:notaport/x"
        )


@pytest.mark.asyncio
async def test_overlong_redirect_location_is_failure(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A ``Location`` that overflows httpx2's URL length limit once joined
    is a classified failure, not an escaped ``httpx2.InvalidURL``.

    httpx2 builds the redirect request for every 3xx carrying a
    ``Location`` even with ``follow_redirects=False``, so the join that
    overflows can raise from inside the request as well as from this
    checker's own join. Neither is an ``httpx2.HTTPError``.
    """
    httpx2_mock.route(
        method="HEAD", path="/long", headers={"Host": "example.com"}
    ).respond(302, headers={"Location": "/" + "a" * 65530})

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/long")
    assert outcome.result is CheckResult.failure
    assert outcome.error is not None


@pytest.mark.asyncio
async def test_chain_at_the_hop_cap_succeeds(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A chain of exactly ``MAX_REDIRECTS`` hops resolves rather than fails.

    The loop tests cover the cap's failing side; this is its passing side.
    Every other redirect test either walks one to three hops or overshoots
    the cap outright, so an off-by-one in ``len(hops) >= MAX_REDIRECTS``
    would report a legitimate 20-hop link as broken — with the rest of the
    suite still green, and the intersphinx cache's twin loop drifting from
    this one on the exact boundary they share.
    """
    for hop in range(MAX_REDIRECTS):
        httpx2_mock.route(
            method="HEAD", path=f"/hop{hop}", headers={"Host": "example.com"}
        ).respond(
            301, headers={"Location": f"https://example.com/hop{hop + 1}"}
        )
    terminal = httpx2_mock.route(
        method="HEAD",
        path=f"/hop{MAX_REDIRECTS}",
        headers={"Host": "example.com"},
    ).respond(200)

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/hop0")

    assert outcome.result is CheckResult.success
    assert outcome.status_code == 200
    assert outcome.redirect_status_code == 301
    assert outcome.redirect_url == f"https://example.com/hop{MAX_REDIRECTS}"
    assert terminal.call_count == 1
    # One request per allowed hop, plus the terminal the last hop reaches.
    assert len(httpx2_mock.calls) == MAX_REDIRECTS + 1


@pytest.mark.asyncio
async def test_too_many_redirects_is_failure(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """A redirect loop is reported as a failure."""
    httpx2_mock.route(
        method="HEAD", path="/loop", headers={"Host": "example.com"}
    ).respond(302, headers={"Location": "https://example.com/loop"})

    checker = make_checker(http_client)
    outcome = await checker.check("https://example.com/loop")
    assert outcome.result is CheckResult.failure
    assert outcome.error is not None
    assert "redirect" in outcome.error.lower()
    # One request per allowed hop, plus the one that trips the cap.
    assert len(httpx2_mock.calls) == MAX_REDIRECTS + 1


@pytest.mark.asyncio
async def test_hop_cap_reported_before_touching_the_next_target(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """The hop cap is reported without inspecting the target it rules out.

    The hop that trips the cap points at a host that resolves to a
    private address, so a cap enforced only after joining and guarding
    that target would park the URL as ``unsupported`` — permanently, with
    no recheck — for a URL this check was never going to request. The
    outcome must depend on the hop count alone, exactly as the
    intersphinx cache's twin loop reports it.
    """
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        location = (
            "https://poison.example.com/x"
            if calls > MAX_REDIRECTS
            else "https://example.com/loop"
        )
        return httpx.Response(302, headers={"Location": location})

    httpx2_mock.route(
        method="HEAD", path="/loop", headers={"Host": "example.com"}
    ).mock(side_effect=respond)

    resolved_hosts: list[str] = []

    async def resolve_host(host: str) -> Sequence[str]:
        resolved_hosts.append(host)
        if host == "poison.example.com":
            return ["192.168.0.10"]
        return [PUBLIC_IP]

    checker = make_checker(http_client, resolve_host=resolve_host)
    outcome = await checker.check("https://example.com/loop")
    assert outcome.result is CheckResult.failure
    assert outcome.error is not None
    assert "redirect" in outcome.error.lower()
    # One request per allowed hop, plus the one that trips the cap.
    assert len(httpx2_mock.calls) == MAX_REDIRECTS + 1
    # The ruled-out target is never joined, guarded, or resolved.
    assert "poison.example.com" not in resolved_hosts


@pytest.mark.asyncio
async def test_global_concurrency_cap(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """No more than max_concurrency requests are in flight at once,
    even across different hosts.
    """
    in_flight = 0
    peak = 0

    async def responder(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return httpx.Response(200)

    httpx2_mock.route(method="HEAD").mock(side_effect=responder)

    checker = make_checker(http_client, max_concurrency=2)
    urls = [f"https://host{n}.example.com/page" for n in range(8)]
    outcomes = await asyncio.gather(*(checker.check(url) for url in urls))
    assert all(o.result is CheckResult.success for o in outcomes)
    assert peak == 2


@pytest.mark.asyncio
async def test_per_host_politeness_interval(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """Concurrent checks of the same host are spaced by the politeness
    interval.
    """
    request_times: list[float] = []

    def responder(request: httpx.Request) -> httpx.Response:
        loop = asyncio.get_running_loop()
        request_times.append(loop.time())
        return httpx.Response(200)

    httpx2_mock.route(method="HEAD").mock(side_effect=responder)

    checker = make_checker(http_client, host_interval=0.2)
    await asyncio.gather(
        checker.check("https://example.com/one"),
        checker.check("https://example.com/two"),
    )
    assert len(request_times) == 2
    spacing = abs(request_times[1] - request_times[0])
    assert spacing >= 0.18


@pytest.mark.asyncio
async def test_politeness_interval_not_applied_across_hosts(
    http_client: httpx2.AsyncClient,
    httpx2_mock: respx.Router,
) -> None:
    """Checks of different hosts are not spaced by the politeness
    interval.
    """
    request_times: list[float] = []

    def responder(request: httpx.Request) -> httpx.Response:
        loop = asyncio.get_running_loop()
        request_times.append(loop.time())
        return httpx.Response(200)

    httpx2_mock.route(method="HEAD").mock(side_effect=responder)

    checker = make_checker(http_client, host_interval=1.0)
    await asyncio.gather(
        checker.check("https://alpha.example.com/"),
        checker.check("https://beta.example.com/"),
    )
    assert len(request_times) == 2
    spacing = abs(request_times[1] - request_times[0])
    assert spacing < 0.5


def test_linkcheck_configuration_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The link-check tuning knobs are exposed as configuration
    settings with defaults.

    The defaults are read from a freshly built `Configuration` rather than
    from the process-wide singleton because the test environment overrides
    the politeness interval (see ``_make_env_vars`` in the noxfile).
    """
    monkeypatch.delenv("OOK_LINKCHECK_HOST_INTERVAL", raising=False)
    defaults = Configuration()

    assert defaults.linkcheck_request_timeout == timedelta(seconds=30)
    assert defaults.linkcheck_max_concurrency == 10
    assert defaults.linkcheck_host_interval == timedelta(seconds=1)
    # The default UA is the browser-prefixed hybrid carrying the running
    # version and repo URL.
    assert defaults.linkcheck_user_agent == (
        "Mozilla/5.0 (X11; Linux x86_64; rv:100.0) Gecko/20100101 "
        f"Firefox/100.0 Ook-Linkcheck/{ook.__version__} "
        "(+https://github.com/lsst-sqre/ook)"
    )


def test_linkcheck_user_agent_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``OOK_LINKCHECK_USER_AGENT`` overrides the default User-Agent."""
    monkeypatch.setenv(
        "OOK_LINKCHECK_USER_AGENT",
        "Override-Linkcheck/1.0 (+https://example.org/bot)",
    )
    reconfigured = Configuration()
    assert reconfigured.linkcheck_user_agent == (
        "Override-Linkcheck/1.0 (+https://example.org/bot)"
    )


@pytest.mark.asyncio
async def test_factory_provides_url_checker(factory: Factory) -> None:
    """The factory exposes a process-wide UrlChecker bound to the
    process's guarded HTTP client, not the plain shared one.
    """
    checker = factory.url_checker
    assert isinstance(checker, UrlChecker)
    # The checker is a process-context singleton so its concurrency cap
    # is shared by all consumers.
    assert factory.url_checker is checker
    assert checker._http_client is factory.guarded_http_client
    assert isinstance(checker._http_client._transport, GuardedTransport)
