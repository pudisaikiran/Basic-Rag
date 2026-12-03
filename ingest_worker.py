"""AWS Lambda async document ingestion worker for S3 -> SQS / EventBridge -> Qdrant.

Triggered automatically whenever a new or updated HR document is uploaded to S3.
Supports:
  1. Direct S3 ObjectCreated notifications
  2. SQS batch messages wrapping S3 Event Notifications or EventBridge S3 events
  3. Direct Amazon EventBridge 'Object Created' events (source: 'aws.s3')
"""

import json
from urllib.parse import unquote_plus

from hr_assistant import config
from hr_assistant.aws_cache import invalidate_qa_cache
from hr_assistant.aws_observability import emit_cloudwatch_metric, xray_subsegment
from hr_assistant.aws_storage import load_s3_documents
from hr_assistant.logger import get_logger
from hr_assistant.splitter import split_into_chunks
from hr_assistant.vector_store import upsert_documents_to_vector_store

logger = get_logger(__name__)


def extract_s3_locations(event: dict) -> list[tuple[str, str]]:
    """Parse unique (bucket, key) tuples from S3, SQS, or EventBridge payloads."""
    locations: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(bucket: str | None, key: str | None) -> None:
        if not bucket or not key:
            return
        decoded_key = unquote_plus(key)
        pair = (bucket, decoded_key)
        if pair not in seen:
            seen.add(pair)
            locations.append(pair)

    if event.get("source") == "aws.s3":
        detail = event.get("detail", {})
        _add(detail.get("bucket", {}).get("name"), detail.get("object", {}).get("key"))
        return locations

    for record in event.get("Records", []):
        if record.get("eventSource") == "aws:sqs":
            body = record.get("body", "{}")
            nested = json.loads(body) if isinstance(body, str) else body
            for loc in extract_s3_locations(nested):
                _add(*loc)
        elif "s3" in record:
            s3_info = record["s3"]
            _add(s3_info.get("bucket", {}).get("name"), s3_info.get("object", {}).get("key"))

    return locations


def handler(event: dict, _context=None) -> dict:
    """Lambda entrypoint that re-indexes S3 HR documents into Qdrant Cloud."""
    config.check_api_keys()
    targets = extract_s3_locations(event or {})
    if not targets:
        logger.info("No S3 objects found in event; nothing to ingest.")
        return {"ingested_files": 0, "ingested_chunks": 0}

    total_chunks = 0
    processed_keys: list[str] = []

    for bucket, key in targets:
        with xray_subsegment("ingest.s3_document", annotations={"s3_bucket": bucket, "s3_key": key}):
            documents = load_s3_documents(
                bucket=bucket,
                key=key,
                use_textract=config.TEXTRACT_ENABLED,
                region_name=config.AWS_REGION,
            )
            chunks = split_into_chunks(documents)
            upsert_documents_to_vector_store(chunks)
            total_chunks += len(chunks)
            processed_keys.append(f"s3://{bucket}/{key}")
            logger.info("Re-indexed 's3://%s/%s' (%d chunks)", bucket, key, len(chunks))

    if processed_keys:
        invalidate_qa_cache()

    emit_cloudwatch_metric("IngestedDocumentsCount", len(processed_keys))
    emit_cloudwatch_metric("IngestedChunksCount", total_chunks)
    return {
        "ingested_files": len(processed_keys),
        "ingested_chunks": total_chunks,
        "sources": processed_keys,
    }
