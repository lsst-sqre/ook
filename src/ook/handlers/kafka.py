"""Consumer for Kafka topics."""

from typing import Annotated

import httpx2
from fastapi import Depends

from ook.config import config
from ook.dependencies.consumercontext import (
    ConsumerContext,
    consumer_context_dependency,
)
from ook.domain.algoliarecord import DocumentSourceType
from ook.domain.kafka import (
    CheckLinksMessageV1,
    LtdUrlIngestV2,
    RecheckUrlsMessageV1,
)
from ook.kafkabroker import kafka_broker

__all__ = ["handle_linkcheck_execution", "handle_ltd_document_ingest"]


@kafka_broker.subscriber(
    config.ingest_kafka_topic, group_id=config.kafka_consumer_group_id
)
async def handle_ltd_document_ingest(
    message: LtdUrlIngestV2,
    context: Annotated[ConsumerContext, Depends(consumer_context_dependency)],
) -> None:
    """Handle a message requesting an ingest for an LTD document."""
    logger = context.logger
    logger = logger.bind(
        ltd_slug=message.project.slug, content_type=message.content_type.value
    )

    logger.info(
        "Starting processing of LTD document ingest request.",
    )

    factory = context.factory

    content_type = message.content_type

    try:
        if content_type == DocumentSourceType.LTD_TECHNOTE:
            technote_service = factory.create_technote_ingest_service()
            await technote_service.ingest(
                published_url=message.url,
                project_url=message.project.url,
                edition_url=message.edition.url,
            )
        elif content_type == DocumentSourceType.LTD_SPHINX_TECHNOTE:
            sphinx_technote_service = (
                factory.create_sphinx_technote_ingest_service()
            )
            await sphinx_technote_service.ingest(
                published_url=message.url,
                project_url=message.project.url,
                edition_url=message.edition.url,
            )
        elif content_type == DocumentSourceType.LTD_LANDER_JSONLD:
            lander_service = factory.create_lander_ingest_service()
            await lander_service.ingest(
                published_url=message.url,
            )
    except httpx2.HTTPStatusError as e:
        if e.response.status_code != 404:
            raise
        # A project can be queued and then disappear (or not be published
        # yet). Skip it rather than failing the consumer.
        logger.warning(
            "Skipping ingest for LTD project that could not be found",
            url=str(e.request.url),
        )
        return

    logger.info("Finished processing LTD document ingest request.")


@kafka_broker.subscriber(
    config.linkcheck_kafka_topic, group_id=config.kafka_consumer_group_id
)
async def handle_linkcheck_execution(
    message: CheckLinksMessageV1 | RecheckUrlsMessageV1,
    context: Annotated[ConsumerContext, Depends(consumer_context_dependency)],
) -> None:
    """Handle a message requesting execution of a submitted link check
    or a scheduled recheck of stored URLs.
    """
    factory = context.factory
    service = factory.create_linkcheck_service()

    if isinstance(message, CheckLinksMessageV1):
        context.rebind_logger(check_id=message.check_id)
        logger = context.logger
        logger.info("Starting link-check execution request.")
        async with factory.db_session.begin():
            await service.execute_check(message.check_id)
        logger.info("Finished link-check execution request.")
    else:
        context.rebind_logger(
            url_count=len(message.url_ids), force=message.force
        )
        logger = context.logger
        logger.info("Starting link-recheck request.")
        async with factory.db_session.begin():
            await service.execute_recheck(message.url_ids, force=message.force)
        logger.info("Finished link-recheck request.")
