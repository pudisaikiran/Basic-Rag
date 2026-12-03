"""Amazon S3 document loading and Amazon Textract OCR extraction."""

import time

import boto3
from langchain_core.documents import Document

from hr_assistant.logger import get_logger

logger = get_logger(__name__)

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".tif", ".tiff")
OCR_EXTENSIONS = (".pdf",) + IMAGE_EXTENSIONS


def download_s3_object(bucket: str, key: str, region_name: str | None = None) -> bytes:
    """Download raw object bytes from Amazon S3."""
    logger.info("Downloading 's3://%s/%s'", bucket, key)
    s3_client = boto3.client("s3", region_name=region_name)
    response = s3_client.get_object(Bucket=bucket, Key=key)
    return response["Body"].read()


def _lines_from_blocks(blocks: list[dict]) -> list[str]:
    """Extract ordered LINE text blocks returned by Amazon Textract."""
    return [block["Text"] for block in blocks if block.get("BlockType") == "LINE" and block.get("Text")]


def _extract_s3_pdf_async(textract_client, bucket: str, key: str, poll_interval: float = 2.0, timeout_seconds: int = 120) -> str:
    """Run asynchronous Textract text detection for multi-page PDFs stored in S3."""
    start_resp = textract_client.start_document_text_detection(
        DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}}
    )
    job_id = start_resp["JobId"]
    deadline = time.monotonic() + timeout_seconds
    lines: list[str] = []

    while time.monotonic() < deadline:
        result = textract_client.get_document_text_detection(JobId=job_id)
        status = result.get("JobStatus")
        if status == "SUCCEEDED":
            lines.extend(_lines_from_blocks(result.get("Blocks", [])))
            next_token = result.get("NextToken")
            while next_token:
                result = textract_client.get_document_text_detection(JobId=job_id, NextToken=next_token)
                lines.extend(_lines_from_blocks(result.get("Blocks", [])))
                next_token = result.get("NextToken")
            return "\n".join(lines)
        if status == "FAILED":
            raise RuntimeError(f"Textract job '{job_id}' failed: {result.get('StatusMessage', 'unknown error')}")
        time.sleep(poll_interval)

    raise TimeoutError(f"Textract job '{job_id}' timed out after {timeout_seconds}s")


def extract_text_with_textract(
    bucket: str | None = None,
    key: str | None = None,
    document_bytes: bytes | None = None,
    region_name: str | None = None,
) -> str:
    """Extract text from scanned PDFs or images using Amazon Textract."""
    textract = boto3.client("textract", region_name=region_name)

    if bucket and key and key.lower().endswith(".pdf"):
        logger.info("Running async Textract PDF extraction for 's3://%s/%s'", bucket, key)
        return _extract_s3_pdf_async(textract, bucket, key)

    if document_bytes is not None:
        logger.info("Running synchronous Textract extraction on raw bytes (%d bytes)", len(document_bytes))
        response = textract.detect_document_text(Document={"Bytes": document_bytes})
        return "\n".join(_lines_from_blocks(response.get("Blocks", [])))

    if bucket and key:
        logger.info("Running synchronous Textract extraction for 's3://%s/%s'", bucket, key)
        response = textract.detect_document_text(
            Document={"S3Object": {"Bucket": bucket, "Name": key}}
        )
        return "\n".join(_lines_from_blocks(response.get("Blocks", [])))

    raise ValueError("Provide either document_bytes or both S3 bucket and key for Textract.")


def load_s3_documents(
    bucket: str,
    key: str,
    use_textract: bool = False,
    region_name: str | None = None,
) -> list[Document]:
    """Load a policy document from Amazon S3, invoking Textract for PDFs/images."""
    lower_key = key.lower()
    needs_ocr = use_textract or lower_key.endswith(OCR_EXTENSIONS)

    if needs_ocr:
        text = extract_text_with_textract(bucket=bucket, key=key, region_name=region_name)
    else:
        raw_bytes = download_s3_object(bucket=bucket, key=key, region_name=region_name)
        text = raw_bytes.decode("utf-8")

    source_uri = f"s3://{bucket}/{key}"
    logger.info("Loaded document from '%s' (%d chars, textract=%s)", source_uri, len(text), needs_ocr)
    return [Document(page_content=text, metadata={"source": source_uri})]
