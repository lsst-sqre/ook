"""Factory for creating Ook services."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from typing import Self

import structlog
from algoliasearch.search_client import SearchClient
from faststream.kafka import KafkaBroker
from faststream.kafka.publisher import DefaultPublisher
from httpx2 import AsyncClient
from safir.database import create_async_session
from safir.github import GitHubAppClientFactory
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from structlog.stdlib import BoundLogger

from ook.services.authors import AuthorService

from .config import config
from .dependencies.algoliasearch import algolia_client_dependency
from .domain.linkcheck import RetryLadderConfig
from .kafkabroker import kafka_broker as default_kafka_broker
from .services.algoliaaudit import AlgoliaAuditService
from .services.algoliadocindex import AlgoliaDocIndexService
from .services.classification import ClassificationService
from .services.githubmetadata import GitHubMetadataService
from .services.githuboidc import GitHubOidcVerifier
from .services.glossary import GlossaryService
from .services.guardedhttp import create_guarded_client
from .services.ingest.intersphinx import IntersphinxIngestService
from .services.ingest.lssttexmf import LsstTexmfIngestService
from .services.ingest.sdmschemas import SdmSchemasIngestService
from .services.intersphinx import IntersphinxCacheService
from .services.intersphinxsources import IntersphinxSourceService
from .services.landerjsonldingest import LtdLanderJsonLdIngestService
from .services.linkcheck import LinkCheckService, UrlChecker
from .services.links import LinksService
from .services.ltdmetadataservice import LtdMetadataService
from .services.resources import ResourceService
from .services.slack import SlackNotificationService
from .services.sphinxtechnoteingest import SphinxTechnoteIngestService
from .services.technoteingest import TechnoteIngestService
from .storage.authorstore import AuthorStore
from .storage.glossarystore import GlossaryStore
from .storage.intersphinxentitystore import IntersphinxEntityStore
from .storage.intersphinxsourcestore import IntersphinxSourceStore
from .storage.intersphinxstore import IntersphinxInventoryStore
from .storage.linkcheckstore import LinkCheckStore
from .storage.linkstore import LinkStore
from .storage.resourcestore import ResourceStore
from .storage.sdmschemastore import SdmSchemasStore


def _is_broker_active(broker: KafkaBroker) -> bool:
    """Report whether something else already started or connected a broker.

    FastStream sets ``running`` in ``KafkaBroker.start`` (what the FastStream
    application's lifespan calls) and populates the private ``_connection``
    in ``KafkaBroker.connect``. Either means another owner is holding the
    broker's producer, and its subscribers, open.
    """
    return broker.running or broker._connection is not None  # noqa: SLF001


@dataclass(kw_only=True, frozen=True, slots=True)
class ProcessContext:
    """Holds singletons in the context of a Ook process, which might be a
    API server or a CLI command.
    """

    http_client: AsyncClient
    """Shared HTTP client for URLs Ook chooses itself (GitHub OIDC and
    JWKS, LTD, technote metadata, and the like).
    """

    guarded_http_client: AsyncClient
    """Shared HTTP client for user-supplied URLs, guarded against SSRF.

    Built by `~ook.services.guardedhttp.create_guarded_client`: every
    socket it opens dials an address the SSRF guard validated, while the
    request URL keeps its hostname so the connection pool stays keyed by
    hostname. The process-wide URL checker and the intersphinx inventory
    cache fetch through it.
    """

    kafka_broker: KafkaBroker
    """The aiokafka broker provided through the FastStream Kafka router."""

    kafka_ingest_publisher: DefaultPublisher

    kafka_linkcheck_publisher: DefaultPublisher
    """Publisher for link-check execution request messages."""

    algolia_client: SearchClient
    """Algolia client."""

    url_checker: UrlChecker
    """Process-wide URL checker for external link checking.

    A singleton so that its global concurrency cap and per-host
    politeness schedule apply across all consumers in the process.
    """

    github_oidc_verifier: GitHubOidcVerifier
    """Process-wide verifier for GitHub Actions OIDC id-tokens.

    A singleton because its cache of GitHub's signing keys is in-memory: a
    per-request verifier would refetch the JWKS on every request and the
    cache TTL would never apply.
    """

    @classmethod
    async def create(cls, kafka_broker: KafkaBroker | None = None) -> Self:
        """Create a ProcessContext."""
        # Not using Safir's http_client_dependency because I found that in
        # standalone Factory setting the http_client wasn't opened, for some
        # reason. Ook doesn't use any http_client beyond these two from
        # ProcessContext.
        http_client = AsyncClient()
        guarded_http_client = create_guarded_client()

        # Use the provided broker (typically for CLI contexts)
        broker = kafka_broker or default_kafka_broker

        algolia_client = await algolia_client_dependency()

        url_checker = UrlChecker(
            http_client=guarded_http_client,
            logger=structlog.get_logger("ook"),
            request_timeout=config.linkcheck_request_timeout,
            max_concurrency=config.linkcheck_max_concurrency,
            host_interval=config.linkcheck_host_interval,
            user_agent=config.linkcheck_user_agent,
        )

        github_oidc_verifier = GitHubOidcVerifier(
            http_client=http_client,
            audience=config.oidc_audience,
            logger=structlog.get_logger("ook"),
        )

        return cls(
            http_client=http_client,
            guarded_http_client=guarded_http_client,
            kafka_broker=broker,
            kafka_ingest_publisher=broker.publisher(
                config.ingest_kafka_topic, title="ook-ingest-requests"
            ),
            kafka_linkcheck_publisher=broker.publisher(
                config.linkcheck_kafka_topic, title="ook-linkcheck-requests"
            ),
            algolia_client=algolia_client,
            url_checker=url_checker,
            github_oidc_verifier=github_oidc_verifier,
        )

    async def aclose(self) -> None:
        """Clean up a process context.

        Called during shutdown, or before recreating the process context using
        a different configuration.
        """
        await self.algolia_client.close_async()
        await self.http_client.aclose()
        await self.guarded_http_client.aclose()


class Factory:
    """A factory for creating Ook services.

    Parameters
    ----------
    logger
        A logger for the factory.
    session
        A database session.
    process_context
    """

    def __init__(
        self,
        *,
        logger: BoundLogger,
        session: AsyncSession,
        process_context: ProcessContext,
    ) -> None:
        self._process_context = process_context
        self._session = session
        self._logger = logger

    @classmethod
    async def create(
        cls,
        *,
        logger: BoundLogger,
        kafka_broker: KafkaBroker | None = None,
        engine: AsyncEngine,
    ) -> Self:
        """Create a Factory (for use outside a request context)."""
        context = await ProcessContext.create(kafka_broker=kafka_broker)
        session = await create_async_session(engine)
        return cls(
            logger=logger,
            session=session,
            process_context=context,
        )

    @classmethod
    @asynccontextmanager
    async def create_standalone(
        cls,
        *,
        logger: BoundLogger,
        engine: AsyncEngine,
        kafka_broker: KafkaBroker | None = None,
    ) -> AsyncIterator[Self]:
        """Create a standalone factory, outside the FastAPI process, as a
        context manager.

        Use this for creating a factory in CLI commands.
        """
        factory = await cls.create(
            logger=logger, engine=engine, kafka_broker=kafka_broker
        )
        async with aclosing(factory):
            broker = factory._process_context.kafka_broker  # noqa: SLF001
            # Only manage the broker's lifecycle when this factory is its
            # sole owner. The broker is usually the module-level singleton
            # that the FastStream application also runs on, so stopping one
            # that something else already started would close a producer and
            # stop subscribers that are still in use.
            owns_broker = not _is_broker_active(broker)
            if owns_broker:
                # Manually connect the broker after the publishers are
                # created so that the producer can be added to each
                # publisher.
                await broker.connect()
            try:
                yield factory
            finally:
                if owns_broker:
                    # Stop the broker on the same event loop that connected
                    # it; leaving a module-level singleton connected leaks
                    # producers bound to this loop.
                    await broker.stop()

    async def aclose(self) -> None:
        """Shut down the factory and the internal process context."""
        try:
            await self._process_context.aclose()
        finally:
            await self._session.close()

    def set_logger(self, logger: BoundLogger) -> None:
        """Set the logger for the factory."""
        self._logger = logger

    @property
    def http_client(self) -> AsyncClient:
        """The shared HTTP client."""
        return self._process_context.http_client

    @property
    def guarded_http_client(self) -> AsyncClient:
        """The shared HTTP client for user-supplied URLs, guarded against
        SSRF (see `ook.services.guardedhttp`).
        """
        return self._process_context.guarded_http_client

    @property
    def url_checker(self) -> UrlChecker:
        """The process-wide URL checker for external link checking."""
        return self._process_context.url_checker

    @property
    def github_oidc_verifier(self) -> GitHubOidcVerifier:
        """The process-wide GitHub Actions OIDC token verifier.

        A property rather than a ``create_`` method because its JWKS cache
        must outlive the request: handing out a new verifier per request
        would refetch GitHub's signing keys every time.
        """
        return self._process_context.github_oidc_verifier

    @property
    def db_session(self) -> AsyncSession:
        """The database session."""
        return self._session

    @property
    def kafka_linkcheck_publisher(self) -> DefaultPublisher:
        """The Kafka publisher for link-check execution requests."""
        return self._process_context.kafka_linkcheck_publisher

    def create_github_client_factory(self) -> GitHubAppClientFactory:
        """Create a GitHub client factory.

        From the client factory, you can create clients for installations
        in specific repositories.
        """
        if (
            config.github_app_id is None
            or config.github_app_private_key is None
        ):
            raise RuntimeError(
                "GitHub app ID and private key must be set use the "
                "GitHub-based services."
            )
        return GitHubAppClientFactory(
            id=config.github_app_id,
            key=config.github_app_private_key.get_secret_value(),
            name="lsst-sqre/ook",
            http_client=self.http_client,
        )

    def create_link_store(self) -> LinkStore:
        """Create a LinkStore (SQL store of documentation links)."""
        return LinkStore(
            session=self._session,
            logger=self._logger,
        )

    def create_sdm_schemas_store(self) -> SdmSchemasStore:
        """Create a SdmSchemasStore."""
        return SdmSchemasStore(
            session=self._session,
            logger=self._logger,
        )

    def create_author_store(self) -> AuthorStore:
        """Create an AuthorStore."""
        return AuthorStore(
            session=self._session,
            logger=self._logger,
        )

    def create_linkcheck_store(self) -> LinkCheckStore:
        """Create a LinkCheckStore."""
        return LinkCheckStore(
            session=self._session,
            logger=self._logger,
        )

    def create_intersphinx_inventory_store(
        self,
    ) -> IntersphinxInventoryStore:
        """Create an IntersphinxInventoryStore."""
        return IntersphinxInventoryStore(
            session=self._session,
            logger=self._logger,
        )

    def create_intersphinx_entity_store(self) -> IntersphinxEntityStore:
        """Create an IntersphinxEntityStore."""
        return IntersphinxEntityStore(
            session=self._session,
            logger=self._logger,
        )

    def create_intersphinx_source_store(self) -> IntersphinxSourceStore:
        """Create an IntersphinxSourceStore."""
        return IntersphinxSourceStore(
            session=self._session,
            logger=self._logger,
        )

    def create_intersphinx_source_service(self) -> IntersphinxSourceService:
        """Create an IntersphinxSourceService."""
        return IntersphinxSourceService(
            source_store=self.create_intersphinx_source_store(),
            entity_store=self.create_intersphinx_entity_store(),
            logger=self._logger,
        )

    def create_intersphinx_ingest_service(self) -> IntersphinxIngestService:
        """Create an IntersphinxIngestService.

        The service commits its own transactions, one per source, so it must
        be called without a surrounding transaction.
        """
        return IntersphinxIngestService(
            cache_service=self.create_intersphinx_cache_service(),
            entity_store=self.create_intersphinx_entity_store(),
            source_store=self.create_intersphinx_source_store(),
            session=self._session,
            logger=self._logger,
        )

    def create_intersphinx_cache_service(self) -> IntersphinxCacheService:
        """Create an IntersphinxCacheService.

        The cache fetches user-supplied inventory URLs, so it gets the
        guarded client: every hop it requests dials the address its SSRF
        guard validated.
        """
        return IntersphinxCacheService(
            http_client=self.guarded_http_client,
            inventory_store=self.create_intersphinx_inventory_store(),
            session=self._session,
            ttl=config.intersphinx_ttl,
            negative_ttl=config.intersphinx_negative_ttl,
            active_window=config.intersphinx_active_window,
            logger=self._logger,
        )

    def create_linkcheck_service(self) -> LinkCheckService:
        """Create a LinkCheckService."""
        return LinkCheckService(
            linkcheck_store=self.create_linkcheck_store(),
            logger=self._logger,
            freshness_ttl=config.linkcheck_freshness_ttl,
            max_urls_per_check=config.linkcheck_max_urls_per_check,
            url_checker=self.url_checker,
            retry_ladder=RetryLadderConfig(
                broken_threshold=config.linkcheck_broken_threshold,
                min_attempts=config.linkcheck_broken_min_attempts,
                recheck_intervals=config.linkcheck_recheck_intervals,
                broken_recheck_interval=(
                    config.linkcheck_broken_recheck_interval
                ),
                blocked_recheck_interval=(
                    config.linkcheck_blocked_recheck_interval
                ),
            ),
            check_retention=config.linkcheck_check_retention,
        )

    def create_glossary_store(self) -> GlossaryStore:
        """Create a GlossaryStore."""
        return GlossaryStore(
            session=self._session,
            logger=self._logger,
        )

    def create_resource_store(self) -> ResourceStore:
        """Create a ResourceStore."""
        return ResourceStore(
            session=self._session,
            logger=self._logger,
        )

    def create_algolia_doc_index_service(self) -> AlgoliaDocIndexService:
        """Create an Algolia document indexing service."""
        index = self._process_context.algolia_client.init_index(
            config.algolia_document_index_name
        )

        return AlgoliaDocIndexService(
            index=index,
            logger=self._logger,
        )

    def create_github_metadata_service(self) -> GitHubMetadataService:
        """Create a GitHubMetadataService."""
        return GitHubMetadataService(
            gh_factory=self.create_github_client_factory(),
            logger=self._logger,
        )

    def create_ltd_metadata_service(self) -> LtdMetadataService:
        """Create an LtdMetadataService."""
        return LtdMetadataService(
            http_client=self.http_client,
            logger=self._logger,
        )

    def create_classification_service(self) -> ClassificationService:
        """Create a ClassificationService."""
        publisher = self._process_context.kafka_ingest_publisher
        return ClassificationService(
            http_client=self.http_client,
            github_service=self.create_github_metadata_service(),
            ltd_service=self.create_ltd_metadata_service(),
            kafka_ingest_publisher=publisher,
            logger=self._logger,
        )

    def create_lander_ingest_service(self) -> LtdLanderJsonLdIngestService:
        """Create a LtdLanderJsonLdIngestService."""
        return LtdLanderJsonLdIngestService(
            http_client=self.http_client,
            algolia_service=self.create_algolia_doc_index_service(),
            github_service=self.create_github_metadata_service(),
            logger=self._logger,
        )

    def create_sphinx_technote_ingest_service(
        self,
    ) -> SphinxTechnoteIngestService:
        """Create a SphinxTechnoteIngestService."""
        return SphinxTechnoteIngestService(
            http_client=self.http_client,
            algolia_service=self.create_algolia_doc_index_service(),
            github_service=self.create_github_metadata_service(),
            logger=self._logger,
        )

    def create_technote_ingest_service(self) -> TechnoteIngestService:
        """Create a TechnoteIngestService."""
        return TechnoteIngestService(
            http_client=self.http_client,
            algolia_service=self.create_algolia_doc_index_service(),
            logger=self._logger,
        )

    def create_algolia_audit_service(self) -> AlgoliaAuditService:
        """Create an AlgoliaAuditService."""
        return AlgoliaAuditService(
            http_client=self.http_client,
            algolia_search_client=self._process_context.algolia_client,
            logger=self._logger,
            classification_service=self.create_classification_service(),
        )

    async def create_sdm_schemas_ingest_service(
        self, github_owner: str, github_repo: str
    ) -> SdmSchemasIngestService:
        """Create an SdmSchemasIngestService."""
        return await SdmSchemasIngestService.create(
            logger=self._logger,
            http_client=self.http_client,
            gh_factory=self.create_github_client_factory(),
            link_store=self.create_link_store(),
            sdm_schemas_store=self.create_sdm_schemas_store(),
            github_owner=github_owner,
            github_repo=github_repo,
        )

    async def create_lsst_texmf_ingest_service(
        self,
    ) -> LsstTexmfIngestService:
        """Create an LsstTexmfIngestService."""
        return await LsstTexmfIngestService.create(
            logger=self._logger,
            http_client=self.http_client,
            gh_factory=self.create_github_client_factory(),
            author_store=self.create_author_store(),
            glossary_store=self.create_glossary_store(),
            slack_service=self.create_slack_service(),
        )

    def create_links_service(self) -> LinksService:
        """Create a LinksService."""
        return LinksService(
            logger=self._logger,
            link_store=self.create_link_store(),
            entity_store=self.create_intersphinx_entity_store(),
        )

    def create_author_service(self) -> AuthorService:
        """Create an AuthorService."""
        return AuthorService(
            author_store=self.create_author_store(),
            loggger=self._logger,
        )

    def create_glossary_service(self) -> GlossaryService:
        """Create a GlossaryService."""
        return GlossaryService(
            glossary_store=self.create_glossary_store(),
            logger=self._logger,
        )

    def create_resource_service(self) -> ResourceService:
        """Create a ResourceService."""
        return ResourceService(
            resource_store=self.create_resource_store(),
            logger=self._logger,
        )

    def create_slack_service(self) -> SlackNotificationService:
        """Create a SlackNotificationService."""
        return SlackNotificationService(config=config)
