"""Service for classifying an input source."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta

import lxml.html
from faststream.kafka.publisher import DefaultPublisher
from httpx2 import AsyncClient
from safir.datetime import parse_isodatetime
from structlog.stdlib import BoundLogger

from ook.domain.algoliarecord import DocumentSourceType
from ook.domain.kafka import (
    LtdEditionV1,
    LtdProjectV1,
    LtdUrlIngestV2,
    UrlIngestKeyV1,
)
from ook.services.ltdmetadataservice import LtdMetadataService

from ..exceptions import LtdProjectNotFoundError, LtdSlugClassificationError
from .githubmetadata import GitHubMetadataService

__all__ = ["ClassificationService"]


DOC_SLUG_PATTERN = re.compile(r"^[a-z]+-[0-9]+$")
"""Regular expression pattern for a LTD product slug that matches a document.

For example, ``sqr-000`` or ``ldm-151``.
"""


class ClassificationService:
    """An Ook service that classifies input URLs and plans processing
    by creating queued ingest tasks.

    Parameters
    ----------
    http_client
        The HTTP client.
    logger
        The logger.
    """

    def __init__(
        self,
        *,
        http_client: AsyncClient,
        github_service: GitHubMetadataService,
        ltd_service: LtdMetadataService,
        logger: BoundLogger,
        kafka_ingest_publisher: DefaultPublisher,
    ) -> None:
        self._http_client = http_client
        self._logger = logger
        self._gh_service = github_service
        self._ltd_service = ltd_service
        self._kafka_ingest_publisher = kafka_ingest_publisher

    async def queue_ingest_for_updated_ltd_projects(
        self, window: timedelta
    ) -> None:
        """Queue an ingest for all updated LSST the Docs projects.

        Projects that cannot be found (a 404 from the LTD API or from the
        published site) are logged as warnings and skipped.

        Parameters
        ----------
        window
            The time window to check for updated projects.
        """
        since = datetime.now(tz=UTC) - window
        updated_project_count = 0
        not_found_count = 0
        async for project_slug in self._ltd_service.iter_updated_projects(
            since
        ):
            if await self.queue_ingest_for_ltd_product_slug_if_found(
                product_slug=project_slug,
                edition_slug="main",
            ):
                self._logger.info(
                    "Queued ingest for updated LTD project", slug=project_slug
                )
                updated_project_count += 1
            else:
                not_found_count += 1
        self._logger.info(
            "Finished queueing ingest for updated LTD projects",
            count=updated_project_count,
            not_found=not_found_count,
        )

    async def queue_ingest_for_ltd_product_slug_if_found(
        self, *, product_slug: str, edition_slug: str
    ) -> bool:
        """Queue an ingest for a LSST the Docs product slug, skipping the
        project with a warning if it cannot be found.

        Returns
        -------
        bool
            `True` if the ingest was queued, or `False` if the project was
            skipped because the LTD API or the published site returned a 404.
        """
        try:
            await self.queue_ingest_for_ltd_product_slug(
                product_slug=product_slug, edition_slug=edition_slug
            )
        except LtdProjectNotFoundError as e:
            self._logger.warning(
                "Skipping ingest for LTD project that could not be found",
                slug=product_slug,
                edition_slug=edition_slug,
                url=e.url,
            )
            return False
        return True

    async def queue_ingest_for_ltd_product_slug(
        self, *, product_slug: str, edition_slug: str
    ) -> None:
        """Queue an ingest for a LSST the Docs product slug.

        Raises
        ------
        LtdProjectNotFoundError
            Raised if the LTD API or the published site returns a 404 for
            the project.
        """
        product_data = await self._ltd_service.get_project(product_slug)
        edition_data = await self._ltd_service.get_edition(
            product_slug, edition_slug=edition_slug
        )

        published_url = product_data["published_url"]
        content_type = await self.classify_ltd_site(
            product_slug=product_slug, published_url=published_url
        )

        date_rebuilt = parse_isodatetime(edition_data["date_rebuilt"])
        if date_rebuilt is None:
            raise LtdSlugClassificationError(
                "Could not parse date_rebuilt: "
                f"{edition_data['date_rebuilt']}",
                product_slug=product_slug,
                edition_slug=edition_slug,
                error=None,
            )

        try:
            kafka_key = UrlIngestKeyV1(url=published_url)
            kafka_value = LtdUrlIngestV2(
                url=published_url,
                content_type=content_type,
                request_timestamp=datetime.now(tz=UTC),
                update_timestamp=date_rebuilt,
                edition=LtdEditionV1(
                    slug=edition_slug,
                    published_url=edition_data["published_url"],
                    url=edition_data["self_url"],
                    build_url=edition_data["build_url"],
                ),
                project=LtdProjectV1(
                    slug=product_slug,
                    published_url=product_data["published_url"],
                    url=product_data["self_url"],
                ),
            )
        except Exception as e:
            raise LtdSlugClassificationError(
                "Failed to create Kafka ingest key/value",
                product_slug=product_slug,
                edition_slug=edition_slug,
                error=e,
            ) from e

        try:
            await self._kafka_ingest_publisher.publish(
                message=kafka_value.model_dump(mode="json"),
                key=kafka_key.model_dump_json().encode("utf-8"),
            )
        except Exception as e:
            raise LtdSlugClassificationError(
                "Failed to send Kafka ingest message",
                product_slug=product_slug,
                edition_slug=edition_slug,
                error=e,
            ) from e

    async def queue_ingest_for_ltd_product_slug_pattern(
        self, *, product_slug_pattern: str, edition_slug: str
    ) -> None:
        """Queue an ingest for a LSST the Docs project slug pattern.

        Matching projects that cannot be found are logged as warnings and
        skipped.
        """
        pattern = re.compile(product_slug_pattern)
        project_urls = await self._ltd_service.get_project_urls()
        async with asyncio.TaskGroup() as task_group:
            for project_url in project_urls:
                # The slug is the last component of the API URL
                project_slug = project_url.split("/")[-1]
                if pattern.match(project_slug) is not None:
                    task_group.create_task(
                        self.queue_ingest_for_ltd_product_slug_if_found(
                            product_slug=project_slug,
                            edition_slug=edition_slug,
                        )
                    )

    async def classify_ltd_site(
        self, *, product_slug: str, published_url: str
    ) -> DocumentSourceType:
        """Classify the type of an LSST the Docs-based site.

        Parameters
        ----------
        product_slug
            The LTD Product resource's slug.
        published_url
            The published URL of the site (usually the edition's published
            URL).

        Returns
        -------
        ContentType
            The known site type.
        """
        html_classification = await self._inspect_html(
            product_slug=product_slug, published_url=published_url
        )
        if html_classification:
            return html_classification

        if self.is_document_handle(product_slug):
            # Either a lander-based site or a sphinx technote
            if await self.has_jsonld_metadata(published_url=published_url):
                return DocumentSourceType.LTD_LANDER_JSONLD
            elif await self.has_metadata_yaml(product_slug=product_slug):
                return DocumentSourceType.LTD_SPHINX_TECHNOTE
            else:
                return DocumentSourceType.LTD_GENERIC
        else:
            return DocumentSourceType.LTD_GENERIC

    async def _inspect_html(
        self, *, product_slug: str, published_url: str
    ) -> DocumentSourceType | None:
        """Inspect the HTML of a site to determine its type based on metadata
        and other elements in the HTML.

        Parameters
        ----------
        product_slug
            The LTD Product resource's slug.
        published_url
            The published URL of the site (which should provide the index.html
            document).

        Returns
        -------
        `DocumentSourceType` or `None`
            The content type of the site or `None` if it could not be
            determined.

        Raises
        ------
        LtdProjectNotFoundError
            Raised if the published site returns a 404.
        """
        r = await self._http_client.get(published_url)
        if r.status_code == 404:
            raise LtdProjectNotFoundError(
                product_slug=product_slug, url=published_url
            )
        r.raise_for_status()
        html = r.text
        doc = lxml.html.document_fromstring(html)

        # Look for a generator meta tag
        for tag in doc.cssselect("meta[name='generator']"):
            if tag.get("content").split(" ")[0] == "technote":
                return DocumentSourceType.LTD_TECHNOTE

        return None

    def is_document_handle(self, product_slug: str) -> bool:
        """Test if a LSST the Docs product slug belongs to a Rubin Observatory
        document (as opposed to a general documentation site).

        Parameters
        ----------
        product_slug : `str`
            The "slug" of the LTD Product resource (which is the subdomain that
            the document is served from. For example, ``"sqr-000"`` is the slug
            for the https://sqr-001.lsst.io site of the SQR-000 technote.

        Returns
        -------
        bool
            `True` if the slug indicates a document or `False` otherwise.
        """
        return bool(DOC_SLUG_PATTERN.match(product_slug))

    async def has_jsonld_metadata(self, *, published_url: str) -> bool:
        """Test if an LSST the Docs site has a ``metadata.jsonld`` path,
        indicating it is a Lander-based document.

        Parameters
        ----------
        published_url : `str`
            The published URL of the site (usually the edition's published
            URL).

        Returns
        -------
        bool
            `True` if the ``metadata.jsonld`` path exists or `False` otherwise.
        """
        jsonld_name = "metadata.jsonld"
        if published_url.endswith("/"):
            jsonld_url = f"{published_url}{jsonld_name}"
        else:
            jsonld_url = f"{published_url}/{jsonld_name}"

        response = await self._http_client.head(jsonld_url)
        return response.status_code == 200

    async def has_metadata_yaml(self, *, product_slug: str) -> bool:
        """Test if an LSST the Docs site has a ``metadata.yaml`` file in its
        Git repository, indicating its a Sphinx-based technote.
        """
        response = await self._http_client.get(
            f"https://keeper.lsst.codes/products/{product_slug}"
        )
        product_data = response.json()

        default_git_refs = ["main", "master"]
        for git_ref in default_git_refs:
            if await self._has_metadata_yaml(
                repo_url=product_data["doc_repo"],
                git_ref=git_ref,
            ):
                return True
        return False

    async def _has_metadata_yaml(
        self,
        *,
        repo_url: str,
        git_ref: str,
    ) -> bool:
        owner, repo = self._gh_service.parse_repo_from_github_url(repo_url)
        raw_url = self._gh_service.format_raw_content_url(
            owner=owner, repo=repo, git_ref=git_ref, path="metadata.yaml"
        )
        response = await self._http_client.get(raw_url)
        return response.status_code == 200
