"""Tests for the LinkCheckService's check execution."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
import structlog
from safir.database import create_async_session, create_database_engine

from ook.config import config
from ook.domain.linkcheck import (
    CheckRunStatus,
    CheckUrlStatus,
    ContributedResult,
    ContributionProvenance,
    ContributionProvider,
    ContributionRejectionReason,
    LinkState,
    LinkStatus,
    ResultSource,
    RetryLadderConfig,
    SubmittedUrl,
    UrlOccurrence,
)
from ook.factory import Factory
from ook.services.linkcheck import HostResolver, LinkCheckService, UrlChecker
from ook.storage.linkcheckstore import LinkCheckStore

PUBLIC_IP = "93.184.216.34"
"""A public (globally-routable) IPv4 address for fake DNS resolution."""

PROVENANCE = ContributionProvenance(
    provider=ContributionProvider.github_actions,
    repository="lsst-sqre/documenteer",
    run_id="42",
    workflow_ref=(
        "lsst-sqre/documenteer/.github/workflows/linkcheck.yaml@refs/heads/main"
    ),
)
"""The attested provenance the contribution tests submit under."""


async def _resolve_public(host: str) -> Sequence[str]:
    """Resolve every hostname to a public IP without real DNS."""
    return [PUBLIC_IP]


def make_service(
    factory: Factory,
    http_client: httpx2.AsyncClient,
    *,
    resolve_host: HostResolver = _resolve_public,
    store: LinkCheckStore | None = None,
) -> LinkCheckService:
    """Create a LinkCheckService whose UrlChecker uses the given client
    and a fake DNS resolver, so tests never touch the network.

    Pass ``store`` to hold a reference to the store the service reads and
    writes through; by default the service gets its own.
    """
    logger = structlog.get_logger("test")
    checker = UrlChecker(
        http_client=http_client,
        logger=logger,
        request_timeout=timedelta(seconds=5),
        max_concurrency=10,
        host_interval=timedelta(seconds=0),
        user_agent=config.linkcheck_user_agent,
        resolve_host=resolve_host,
    )
    return LinkCheckService(
        linkcheck_store=store or factory.create_linkcheck_store(),
        logger=logger,
        freshness_ttl=config.linkcheck_freshness_ttl,
        max_urls_per_check=config.linkcheck_max_urls_per_check,
        url_checker=checker,
        retry_ladder=RetryLadderConfig(),
        check_retention=config.linkcheck_check_retention,
    )


async def _commit_url_state(state: LinkState) -> None:
    """Write a URL state from a separate connection and commit it.

    This is how a test stands in for a concurrent server check: the write
    lands outside the transaction under test, so the code under test sees
    it only on its next read.
    """
    logger = structlog.get_logger("test")
    engine = create_database_engine(
        config.database_url, config.database_password
    )
    session = await create_async_session(engine)
    store = LinkCheckStore(session=session, logger=logger)
    async with session.begin():
        await store.upsert_url_state(state)
    await session.close()
    await engine.dispose()


def mock_transport(
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> httpx2.MockTransport:
    """Wrap a request handler as an httpx2 transport."""
    return httpx2.MockTransport(handler)


@pytest.mark.asyncio
async def test_execute_check_completes_with_ok_result(
    factory: Factory,
) -> None:
    """Executing a submitted check updates the due URL's status via the
    transition engine and marks the check complete, with the results
    visible in the check report.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        async with factory.db_session.begin():
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/page", origin_paths=["a"]
                    )
                ],
            )
            await service.execute_check(submission.check_id)

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            assert report.status is CheckRunStatus.complete
            assert report.date_completed is not None
            (url_report,) = report.urls
            assert url_report.url == "https://example.com/page"
            assert url_report.status is CheckUrlStatus.ok
            assert url_report.status_code == 200
            assert url_report.date_checked is not None


@pytest.mark.asyncio
async def test_execute_check_never_ok_failure_is_broken(
    factory: Factory,
) -> None:
    """A failing URL that has never been seen OK is broken immediately,
    with the failure bookkeeping persisted.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/gone", origin_paths=["a"]
                    )
                ],
            )
            await service.execute_check(submission.check_id)

            state = await store.get_url_state("https://example.com/gone")
            assert state is not None
            assert state.status is LinkStatus.broken
            assert state.status_code == 404
            assert state.date_failing_since == state.date_checked
            assert state.failure_count == 1
            assert state.date_next_check == state.date_checked + timedelta(
                hours=24
            )
            assert state.error is not None
            assert "404" in state.error

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            assert report.status is CheckRunStatus.complete
            (url_report,) = report.urls
            assert url_report.status is CheckUrlStatus.broken


@pytest.mark.asyncio
async def test_execute_check_unresolvable_host_preserves_the_batch(
    factory: Factory,
) -> None:
    """One URL whose host cannot be resolved does not discard the batch.

    ``getaddrinfo`` reports an IDNA-unencodable host as
    ``UnicodeEncodeError``. The batch's ``asyncio.gather`` does not
    collect exceptions, so one that escapes the checker would abort every
    other URL's outcome and roll the whole check back to pending, where
    redelivery deterministically re-fails.
    """
    unencodable = f"https://{'a' * 70}.example.com/page"

    async def resolve_host(host: str) -> Sequence[str]:
        if host.startswith("a" * 70):
            raise UnicodeEncodeError(
                "idna", host, 0, len(host), "label too long"
            )
        return [PUBLIC_IP]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc, resolve_host=resolve_host)
        async with factory.db_session.begin():
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(url=unencodable, origin_paths=["a"]),
                    SubmittedUrl(
                        url="https://example.com/page", origin_paths=["a"]
                    ),
                ],
            )
            await service.execute_check(submission.check_id)

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            assert report.status is CheckRunStatus.complete
            statuses = {
                url_report.url: url_report.status for url_report in report.urls
            }
            assert statuses[unencodable] is CheckUrlStatus.broken
            assert statuses["https://example.com/page"] is CheckUrlStatus.ok


@pytest.mark.asyncio
async def test_execute_check_bot_blocked_is_blocked(
    factory: Factory,
) -> None:
    """A URL whose check is bot-blocked (Cloudflare 403) reports
    ``blocked`` rather than failing/broken: the last-OK marker and the
    failure streak are preserved, the diagnostic detail is retained, and
    a near-term recheck is scheduled so the flapping block re-verifies.
    """
    last_ok = datetime.now(tz=UTC).replace(microsecond=0) - timedelta(hours=25)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            headers={"server": "cloudflare", "cf-mitigated": "block"},
        )

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url="https://example.com/guarded",
                    status=LinkStatus.ok,
                    date_checked=last_ok,
                    date_last_ok=last_ok,
                    status_code=200,
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/guarded", origin_paths=["a"]
                    )
                ],
            )
            await service.execute_check(submission.check_id)

            state = await store.get_url_state("https://example.com/guarded")
            assert state is not None
            assert state.status is LinkStatus.blocked
            assert state.status_code == 403
            assert state.date_last_ok == last_ok
            # The block neither extends nor resets the failure streak.
            assert state.date_failing_since is None
            assert state.failure_count == 0
            assert state.date_next_check == state.date_checked + timedelta(
                hours=1
            )
            assert state.error is not None
            assert "bot protection" in state.error

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            (url_report,) = report.urls
            assert url_report.status is CheckUrlStatus.blocked


@pytest.mark.asyncio
async def test_execute_check_transient_server_error_is_blocked(
    factory: Factory,
) -> None:
    """A URL whose check hits a transient 503 reports ``blocked`` rather
    than failing/broken: the last-OK marker and failure streak are
    preserved and a near-term recheck is scheduled, matching Sphinx's
    stance of not claiming failure during server-side outages.
    """
    last_ok = datetime.now(tz=UTC).replace(microsecond=0) - timedelta(hours=25)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url="https://example.com/down",
                    status=LinkStatus.ok,
                    date_checked=last_ok,
                    date_last_ok=last_ok,
                    status_code=200,
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/down", origin_paths=["a"]
                    )
                ],
            )
            await service.execute_check(submission.check_id)

            state = await store.get_url_state("https://example.com/down")
            assert state is not None
            assert state.status is LinkStatus.blocked
            assert state.status_code == 503
            assert state.date_last_ok == last_ok
            # The outage neither extends nor resets the failure streak.
            assert state.date_failing_since is None
            assert state.failure_count == 0
            assert state.date_next_check == state.date_checked + timedelta(
                hours=1
            )
            assert state.error is not None
            assert "transient server error" in state.error

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            (url_report,) = report.urls
            assert url_report.status is CheckUrlStatus.blocked


@pytest.mark.asyncio
async def test_execute_check_previously_ok_failure_bookkeeping(
    factory: Factory,
) -> None:
    """A previously-OK URL that starts failing reports failing with the
    retry-ladder bookkeeping persisted: first-failed timestamp,
    consecutive-failure count, and next-check-due.
    """
    last_ok = datetime.now(tz=UTC).replace(microsecond=0) - timedelta(hours=25)

    def handler(request: httpx2.Request) -> httpx2.Response:
        # A genuine 500 (not a transient 429/503) so the failing→broken
        # ladder applies; transient conditions are covered separately.
        return httpx2.Response(500)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url="https://example.com/flaky",
                    status=LinkStatus.ok,
                    date_checked=last_ok,
                    date_last_ok=last_ok,
                    status_code=200,
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/flaky", origin_paths=["a"]
                    )
                ],
            )
            await service.execute_check(submission.check_id)

            state = await store.get_url_state("https://example.com/flaky")
            assert state is not None
            assert state.status is LinkStatus.failing
            assert state.status_code == 500
            assert state.date_last_ok == last_ok
            assert state.date_failing_since == state.date_checked
            assert state.failure_count == 1
            # The first rung of the retry ladder schedules the recheck.
            assert state.date_next_check == state.date_checked + timedelta(
                hours=1
            )

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            (url_report,) = report.urls
            assert url_report.status is CheckUrlStatus.failing


@pytest.mark.asyncio
async def test_execute_check_persists_redirect_metadata(
    factory: Factory,
) -> None:
    """A URL resolving via a permanent redirect is reported redirected
    with the redirect metadata persisted.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/old":
            return httpx2.Response(
                301, headers={"Location": "https://example.com/new"}
            )
        return httpx2.Response(200)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        async with factory.db_session.begin():
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/old", origin_paths=["a"]
                    )
                ],
            )
            await service.execute_check(submission.check_id)

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            (url_report,) = report.urls
            assert url_report.status is CheckUrlStatus.redirected
            assert url_report.status_code == 200
            assert url_report.redirect_status_code == 301
            assert url_report.redirect_url == "https://example.com/new"


@pytest.mark.asyncio
async def test_execute_check_skips_fresh_urls(factory: Factory) -> None:
    """Member URLs with a fresh cached result are not refetched at
    execution; only due URLs are checked.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)
    fetched_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        fetched_paths.append(request.url.path)
        return httpx2.Response(200)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url="https://example.com/fresh",
                    status=LinkStatus.ok,
                    date_checked=now,
                    date_last_ok=now,
                    status_code=200,
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/fresh", origin_paths=["a"]
                    ),
                    SubmittedUrl(
                        url="https://example.com/due", origin_paths=["a"]
                    ),
                ],
            )
            await service.execute_check(submission.check_id)

            assert fetched_paths == ["/due"]
            report = await service.get_check_report(submission.check_id)
            assert report is not None
            assert report.status is CheckRunStatus.complete
            statuses = {u.url: u.status for u in report.urls}
            assert statuses == {
                "https://example.com/fresh": CheckUrlStatus.ok,
                "https://example.com/due": CheckUrlStatus.ok,
            }


@pytest.mark.asyncio
async def test_submit_check_all_fresh_completes_immediately(
    factory: Factory,
) -> None:
    """A submission whose URLs are all cached-fresh or unsupported has
    no due URLs, so no execution is enqueued for it; the check is marked
    complete at submission rather than left pending forever.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url="https://example.com/fresh",
                    status=LinkStatus.ok,
                    date_checked=now,
                    date_last_ok=now,
                    status_code=200,
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/fresh", origin_paths=["a"]
                    ),
                    SubmittedUrl(
                        url="mailto:someone@example.com", origin_paths=["a"]
                    ),
                ],
            )
            assert submission.due_urls == []

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            assert report.status is CheckRunStatus.complete
            assert report.date_completed is not None
            statuses = {u.url: u.status for u in report.urls}
            assert statuses == {
                "https://example.com/fresh": CheckUrlStatus.ok,
                "mailto:someone@example.com": CheckUrlStatus.unsupported,
            }


@pytest.mark.asyncio
async def test_execute_unknown_check_is_noop(factory: Factory) -> None:
    """Executing an unknown check id neither raises nor fetches, so
    at-least-once delivery of stale execution requests is safe.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        async with factory.db_session.begin():
            await service.execute_check(123456789)


@pytest.mark.asyncio
async def test_execute_check_redelivery_after_complete_is_noop(
    factory: Factory,
) -> None:
    """Re-executing an already-complete check is idempotent: at-least-once
    redelivery of an execution request neither re-checks its URLs nor
    flips the check back to in_progress, so the completed status and its
    completion time are preserved.
    """
    fetched_paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        fetched_paths.append(request.url.path)
        return httpx2.Response(200)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        async with factory.db_session.begin():
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[
                    SubmittedUrl(
                        url="https://example.com/page", origin_paths=["a"]
                    )
                ],
            )
            await service.execute_check(submission.check_id)

            report = await service.get_check_report(submission.check_id)
            assert report is not None
            assert report.status is CheckRunStatus.complete
            assert report.date_completed is not None
            date_completed = report.date_completed
            assert fetched_paths == ["/page"]

            # Simulate a Kafka redelivery of the execution request.
            await service.execute_check(submission.check_id)

            # No additional URL checks were performed on the redelivery.
            assert fetched_paths == ["/page"]
            report = await service.get_check_report(submission.check_id)
            assert report is not None
            assert report.status is CheckRunStatus.complete
            assert report.date_completed == date_completed


@pytest.mark.asyncio
async def test_execute_recheck_advances_ladder(factory: Factory) -> None:
    """Rechecking a failing URL past the broken threshold advances it
    through the retry ladder to broken.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            url = "https://example.com/rotting"
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.failing,
                    date_checked=now - timedelta(hours=1),
                    date_last_ok=now - timedelta(days=4),
                    date_failing_since=now - timedelta(days=3),
                    failure_count=3,
                    status_code=404,
                    error="404 Not Found",
                    date_next_check=now - timedelta(minutes=5),
                )
            )
            ids = await store.upsert_checked_urls([url])

            await service.execute_recheck([ids[url]])

            state = await store.get_url_state(url)
            assert state is not None
            assert state.status is LinkStatus.broken
            assert state.failure_count == 4
            assert state.date_failing_since == now - timedelta(days=3)
            # Broken links stay on the schedule at the slow broken
            # cadence so a recovered link heals via the recheck cron.
            assert state.date_next_check == state.date_checked + timedelta(
                hours=24
            )


@pytest.mark.asyncio
async def test_execute_recheck_heals_broken_url(factory: Factory) -> None:
    """A broken URL that is due for its slow recheck and now resolves
    successfully heals back to ok with its error and streak cleared.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            url = "https://example.com/recovered"
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.broken,
                    date_checked=now - timedelta(hours=25),
                    date_last_ok=now - timedelta(days=5),
                    date_failing_since=now - timedelta(days=4),
                    failure_count=4,
                    status_code=403,
                    error="403 Forbidden (likely bot block)",
                    date_next_check=now - timedelta(hours=1),
                )
            )
            ids = await store.upsert_checked_urls([url])

            await service.execute_recheck([ids[url]])

            state = await store.get_url_state(url)
            assert state is not None
            assert state.status is LinkStatus.ok
            assert state.status_code == 200
            assert state.error is None
            assert state.failure_count == 0
            assert state.date_failing_since is None
            assert state.date_last_ok == state.date_checked
            assert state.date_next_check is None


@pytest.mark.asyncio
async def test_execute_recheck_unknown_ids_is_noop(factory: Factory) -> None:
    """Rechecking unknown URL ids neither raises nor fetches, so
    at-least-once delivery of stale recheck requests is safe.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        async with factory.db_session.begin():
            await service.execute_recheck([123456789, 987654321])


@pytest.mark.asyncio
async def test_execute_recheck_skips_fresh_urls(factory: Factory) -> None:
    """A URL whose result was refreshed after enqueueing is no longer
    due and is not refetched by the recheck.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            url = "https://example.com/just-checked"
            fresh_state = LinkState(
                url=url,
                status=LinkStatus.ok,
                date_checked=now,
                date_last_ok=now,
                status_code=200,
            )
            await store.upsert_url_state(fresh_state)
            ids = await store.upsert_checked_urls([url])

            await service.execute_recheck([ids[url]])

            assert await store.get_url_state(url) == fresh_state


@pytest.mark.asyncio
async def test_execute_recheck_force_rechecks_not_due_url(
    factory: Factory,
) -> None:
    """A forced recheck fetches a URL even though its recheck time has
    not arrived, so an operator can re-verify stored rows on demand.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            url = "https://docs.example.com/misdirected"
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.blocked,
                    date_checked=now - timedelta(minutes=5),
                    date_last_ok=now - timedelta(days=2),
                    status_code=421,
                    error="HTTP 421 (misdirected request)",
                    date_next_check=now + timedelta(hours=6),
                )
            )
            ids = await store.upsert_checked_urls([url])

            await service.execute_recheck([ids[url]], force=True)

            state = await store.get_url_state(url)
            assert state is not None
            assert state.status is LinkStatus.ok
            assert state.status_code == 200


@pytest.mark.asyncio
async def test_execute_recheck_force_keeps_still_blocked_schedule(
    factory: Factory,
) -> None:
    """A forced recheck of a blocked URL that is still inconclusive leaves
    its blocked backoff and next recheck time as the schedule had them,
    while recording the new response.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)
    date_next_check = now + timedelta(hours=6)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(421)

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            url = "https://docs.example.com/still-misdirected"
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.blocked,
                    date_checked=now - timedelta(hours=2),
                    date_last_ok=now - timedelta(days=2),
                    consecutive_blocked_count=3,
                    status_code=403,
                    error="HTTP 403 (likely blocked by bot protection)",
                    date_next_check=date_next_check,
                )
            )
            ids = await store.upsert_checked_urls([url])

            await service.execute_recheck([ids[url]], force=True)

            state = await store.get_url_state(url)
            assert state is not None
            assert state.status is LinkStatus.blocked
            assert state.consecutive_blocked_count == 3
            assert state.date_next_check == date_next_check
            assert state.date_checked > now - timedelta(hours=2)
            assert state.status_code == 421
            assert state.error is not None
            assert "misdirected request" in state.error


@pytest.mark.asyncio
async def test_list_forced_recheck_urls(factory: Factory) -> None:
    """The forced-recheck enumeration lists still-referenced URLs whose
    stored status code or status matches a filter, even when not due.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            for url, status, status_code in (
                ("https://example.com/misdirected", LinkStatus.blocked, 421),
                ("https://example.com/broken", LinkStatus.broken, 404),
                ("https://example.com/ok", LinkStatus.ok, 200),
            ):
                await store.upsert_url_state(
                    LinkState(
                        url=url,
                        status=status,
                        date_checked=now,
                        status_code=status_code,
                        date_next_check=now + timedelta(hours=6),
                    )
                )
                await store.replace_origin_occurrences(
                    origin_base_url=f"https://{status_code}.lsst.io",
                    occurrences=[UrlOccurrence(url=url, origin_path="a")],
                )

            forced = await service.list_forced_recheck_urls(
                status_codes=[421], statuses=[LinkStatus.broken]
            )
            assert sorted(f.url for f in forced) == [
                "https://example.com/broken",
                "https://example.com/misdirected",
            ]
            # With no filters, nothing is forced.
            assert (
                await service.list_forced_recheck_urls(
                    status_codes=[], statuses=[]
                )
                == []
            )


@pytest.mark.asyncio
async def test_list_forced_recheck_urls_excludes_healthy(
    factory: Factory,
) -> None:
    """A forcing status code only reaches unhealthy rows: still-referenced
    URLs stored ``ok`` or ``redirected`` never match, even when their
    stored status code does, while a ``broken`` URL whose stored code is
    stale from an earlier check does.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            for url, status, status_code in (
                ("https://example.com/ok", LinkStatus.ok, 200),
                ("https://example.com/moved", LinkStatus.redirected, 301),
                ("https://example.com/stale-code", LinkStatus.broken, 200),
            ):
                await store.upsert_url_state(
                    LinkState(
                        url=url,
                        status=status,
                        date_checked=now,
                        status_code=status_code,
                        date_next_check=now + timedelta(hours=6),
                    )
                )
                await store.replace_origin_occurrences(
                    origin_base_url=f"https://{status.value}.lsst.io",
                    occurrences=[UrlOccurrence(url=url, origin_path="a")],
                )

            forced = await service.list_forced_recheck_urls(
                status_codes=[200, 301], statuses=[]
            )
            assert [f.url for f in forced] == [
                "https://example.com/stale-code"
            ]


@pytest.mark.asyncio
async def test_list_due_recheck_urls_referenced_only(
    factory: Factory,
) -> None:
    """The scheduled recheck enumeration lists only due URLs that
    still occur on an origin page.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            stale = now - config.linkcheck_freshness_ttl - timedelta(hours=1)
            for url in (
                "https://example.com/referenced-stale",
                "https://example.com/unreferenced-stale",
            ):
                await store.upsert_url_state(
                    LinkState(
                        url=url,
                        status=LinkStatus.ok,
                        date_checked=stale,
                        date_last_ok=stale,
                        status_code=200,
                    )
                )
            # Only one stale URL still occurs on an origin page; a
            # fresh referenced URL is not due.
            await store.replace_origin_occurrences(
                origin_base_url="https://sqr-000.lsst.io",
                occurrences=[
                    UrlOccurrence(
                        url="https://example.com/referenced-stale",
                        origin_path="a",
                    ),
                    UrlOccurrence(
                        url="https://example.com/referenced-fresh",
                        origin_path="a",
                    ),
                ],
            )
            await store.upsert_url_state(
                LinkState(
                    url="https://example.com/referenced-fresh",
                    status=LinkStatus.ok,
                    date_checked=now,
                    date_last_ok=now,
                    status_code=200,
                )
            )

            due = await service.list_due_recheck_urls()
            assert [d.url for d in due] == [
                "https://example.com/referenced-stale"
            ]


@pytest.mark.asyncio
async def test_contribution_rejects_url_a_concurrent_check_resolved(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A URL a concurrent server check resolves between the check read
    and the state read is rejected, not overwritten.

    Blocked-ness is judged from the same state rows that become each
    write's prior state, so a stale blocked snapshot cannot authorize a
    contribution over a newer server result.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)
    url = "https://example.com/guarded"

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        store = factory.create_linkcheck_store()
        service = make_service(factory, hc, store=store)
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.blocked,
                    date_checked=now,
                    consecutive_blocked_count=1,
                    status_code=403,
                    error="HTTP 403 (likely blocked by bot protection)",
                    date_next_check=now + timedelta(hours=1),
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[SubmittedUrl(url=url, origin_paths=["a"])],
            )

        # A server recheck resolves the URL from another connection in the
        # window between the two reads.
        read_states = store.get_url_states

        async def racing_get_url_states(
            urls: Sequence[str],
        ) -> dict[str, LinkState]:
            await _commit_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.ok,
                    date_checked=now + timedelta(minutes=1),
                    date_last_ok=now + timedelta(minutes=1),
                    status_code=200,
                )
            )
            return await read_states(urls)

        monkeypatch.setattr(store, "get_url_states", racing_get_url_states)

        async with factory.db_session.begin():
            report = await service.contribute_results(
                check_id=submission.check_id,
                provenance=PROVENANCE,
                results=[
                    ContributedResult(
                        url=url, status_code=200, date_checked=now
                    )
                ],
            )

        assert report is not None
        assert report.accepted == []
        assert [(entry.url, entry.reason) for entry in report.rejected] == [
            (url, ContributionRejectionReason.not_blocked)
        ]

        monkeypatch.undo()
        async with factory.db_session.begin():
            state = await store.get_url_state(url)
        assert state is not None
        assert state.status is LinkStatus.ok
        assert state.result_source is ResultSource.server


@pytest.mark.asyncio
async def test_contributed_success_resolves_unreachable_broken_url(
    factory: Factory,
) -> None:
    """A URL Ook recorded broken without ever getting a response accepts a
    contributed success, which resolves it and clears the failing streak.

    Ook's ``broken`` verdict there rests on evidence it never obtained —
    a connection, TLS, or DNS failure at its own egress — so a client
    that did reach the origin settles it.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)
    url = "https://example.com/unreachable"

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.broken,
                    date_checked=now,
                    date_failing_since=now - timedelta(days=3),
                    failure_count=4,
                    status_code=None,
                    error="[SSL] certificate verify failed",
                    date_next_check=now + timedelta(days=1),
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[SubmittedUrl(url=url, origin_paths=["a"])],
            )

            report = await service.contribute_results(
                check_id=submission.check_id,
                provenance=PROVENANCE,
                results=[
                    ContributedResult(
                        url=url, status_code=200, date_checked=now
                    )
                ],
            )

            assert report is not None
            assert report.rejected == []
            assert [(e.url, e.status) for e in report.accepted] == [
                (url, LinkStatus.ok)
            ]

            state = await store.get_url_state(url)

    assert state is not None
    assert state.status is LinkStatus.ok
    assert state.date_failing_since is None
    assert state.failure_count == 0
    assert state.result_source is ResultSource.contribution
    assert state.contributed_by == "lsst-sqre/documenteer"


@pytest.mark.asyncio
async def test_contributed_failure_extends_unreachable_broken_streak(
    factory: Factory,
) -> None:
    """A contributed result that also got no response is accepted on an
    unreachable broken URL and simply extends the failure streak.

    A null-status contributed result is a plain, non-transient failure, so
    the URL stays broken and records the vantage point that confirmed it.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)
    url = "https://example.com/unreachable"

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.broken,
                    date_checked=now,
                    date_failing_since=now - timedelta(days=3),
                    failure_count=4,
                    status_code=None,
                    error="[SSL] certificate verify failed",
                    date_next_check=now + timedelta(days=1),
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[SubmittedUrl(url=url, origin_paths=["a"])],
            )

            report = await service.contribute_results(
                check_id=submission.check_id,
                provenance=PROVENANCE,
                results=[
                    ContributedResult(
                        url=url,
                        error="Connection refused",
                        date_checked=now,
                    )
                ],
            )

            assert report is not None
            assert report.rejected == []
            assert [(e.url, e.status) for e in report.accepted] == [
                (url, LinkStatus.broken)
            ]

            state = await store.get_url_state(url)

    assert state is not None
    assert state.status is LinkStatus.broken
    assert state.failure_count == 5
    assert state.date_failing_since == now - timedelta(days=3)
    # A null-status failure is conclusive, not a block, so the blocked
    # backoff counter is untouched.
    assert state.consecutive_blocked_count == 0
    assert state.result_source is ResultSource.contribution
    assert state.contributed_by == "lsst-sqre/documenteer"


@pytest.mark.asyncio
async def test_contribution_to_broken_url_with_a_response_is_rejected(
    factory: Factory,
) -> None:
    """A URL Ook recorded broken from an HTTP response it did receive is
    Ook's own evidence, so it accepts no contributed result.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)
    url = "https://example.com/gone"

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.broken,
                    date_checked=now,
                    date_failing_since=now - timedelta(days=3),
                    failure_count=4,
                    status_code=404,
                    error="HTTP 404",
                    date_next_check=now + timedelta(days=1),
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[SubmittedUrl(url=url, origin_paths=["a"])],
            )

            report = await service.contribute_results(
                check_id=submission.check_id,
                provenance=PROVENANCE,
                results=[
                    ContributedResult(
                        url=url, status_code=200, date_checked=now
                    )
                ],
            )

            assert report is not None
            assert report.accepted == []
            (rejected,) = report.rejected
            assert rejected.url == url
            assert rejected.reason is ContributionRejectionReason.not_blocked
            assert "HTTP 404" in rejected.message

            state = await store.get_url_state(url)

    assert state is not None
    assert state.status is LinkStatus.broken
    assert state.result_source is ResultSource.server


@pytest.mark.asyncio
async def test_contribution_to_failing_url_is_rejected(
    factory: Factory,
) -> None:
    """A URL still climbing the failing ladder failed against responses
    Ook did receive, so it accepts no contributed result either.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)
    url = "https://example.com/flaky"

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            await store.upsert_url_state(
                LinkState(
                    url=url,
                    status=LinkStatus.failing,
                    date_checked=now,
                    date_last_ok=now - timedelta(days=2),
                    date_failing_since=now - timedelta(hours=2),
                    failure_count=1,
                    status_code=500,
                    error="HTTP 500",
                    date_next_check=now + timedelta(hours=1),
                )
            )
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[SubmittedUrl(url=url, origin_paths=["a"])],
            )

            report = await service.contribute_results(
                check_id=submission.check_id,
                provenance=PROVENANCE,
                results=[
                    ContributedResult(
                        url=url, status_code=200, date_checked=now
                    )
                ],
            )

            assert report is not None
            assert report.accepted == []
            (rejected,) = report.rejected
            assert rejected.reason is ContributionRejectionReason.not_blocked
            assert "failing" in rejected.message

            state = await store.get_url_state(url)

    assert state is not None
    assert state.status is LinkStatus.failing
    assert state.result_source is ResultSource.server


@pytest.mark.asyncio
async def test_contribution_to_never_checked_member_is_rejected(
    factory: Factory,
) -> None:
    """A member URL with no state row has never been checked, so it is
    pending rather than blocked and accepts no contribution.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)
    url = "https://example.com/unchecked"

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            submission = await service.submit_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=True,
                urls=[SubmittedUrl(url=url, origin_paths=["a"])],
            )

            report = await service.contribute_results(
                check_id=submission.check_id,
                provenance=PROVENANCE,
                results=[
                    ContributedResult(
                        url=url, status_code=200, date_checked=now
                    )
                ],
            )

            assert report is not None
            assert report.accepted == []
            (rejected,) = report.rejected
            assert rejected.url == url
            assert rejected.reason is ContributionRejectionReason.not_blocked
            assert "pending" in rejected.message
            # The contribution neither resolved the URL nor invented a
            # state for it.
            assert await store.get_url_state(url) is None


@pytest.mark.asyncio
async def test_purge_expired_records(factory: Factory) -> None:
    """Purging expired records removes checks older than the retention
    period and orphaned URL records, reporting the counts.
    """
    now = datetime.now(tz=UTC).replace(microsecond=0)

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("No HTTP request expected")

    async with httpx2.AsyncClient(transport=mock_transport(handler)) as hc:
        service = make_service(factory, hc)
        store = factory.create_linkcheck_store()
        async with factory.db_session.begin():
            # An expired check whose member URL has no occurrences:
            # both are purged.
            ids = await store.upsert_checked_urls(
                ["https://example.com/forgotten"]
            )
            await store.create_check(
                origin_base_url="https://sqr-000.lsst.io",
                is_default_version=False,
                checked_url_ids=list(ids.values()),
                now=now - config.linkcheck_check_retention - timedelta(days=1),
            )
            # A referenced URL survives the purge.
            await store.replace_origin_occurrences(
                origin_base_url="https://sqr-000.lsst.io",
                occurrences=[
                    UrlOccurrence(
                        url="https://example.com/kept", origin_path="a"
                    )
                ],
            )

            result = await service.purge_expired_records()
            assert result.check_count == 1
            assert result.url_count == 1
            assert (
                await store.get_url_record("https://example.com/forgotten")
                is None
            )
            assert (
                await store.get_url_record("https://example.com/kept")
                is not None
            )


def test_check_retention_configuration_default() -> None:
    """The check-record retention period is exposed as a configuration
    setting with a 30-day default.
    """
    assert config.linkcheck_check_retention == timedelta(days=30)


def test_retry_ladder_configuration_defaults() -> None:
    """The retry-ladder thresholds are exposed as configuration
    settings with the PRD's defaults.
    """
    assert config.linkcheck_broken_threshold == timedelta(hours=48)
    assert config.linkcheck_broken_min_attempts == 3
    assert config.linkcheck_recheck_intervals == (
        timedelta(hours=1),
        timedelta(hours=4),
        timedelta(hours=24),
        timedelta(hours=48),
    )
    assert config.linkcheck_broken_recheck_interval == timedelta(hours=24)
