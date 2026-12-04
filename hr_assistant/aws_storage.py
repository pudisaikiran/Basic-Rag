"""Amazon S3 document loading and Amazon Textract OCR extraction."""

import io
import time
import zipfile

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from langchain_core.documents import Document

from hr_assistant import config
from hr_assistant.logger import get_logger

logger = get_logger(__name__)

TEXT_EXTENSIONS = (".txt", ".md", ".csv", ".json")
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


def _extract_pdf_with_pypdf(raw_bytes: bytes) -> str:
    """Extract embedded text from a PDF using pypdf when cross-region S3/Textract is unavailable."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw_bytes))
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    return "\n\n".join(p for p in pages if p)


def extract_text_with_textract(
    bucket: str | None = None,
    key: str | None = None,
    document_bytes: bytes | None = None,
    region_name: str | None = None,
    textract_region: str | None = None,
) -> str:
    """Extract text from PDFs or images using Amazon Textract (with cross-region fallback)."""
    resolved_textract_region = textract_region or region_name or config.TEXTRACT_REGION
    textract = boto3.client("textract", region_name=resolved_textract_region)

    if bucket and key and key.lower().endswith(".pdf"):
        logger.info(
            "Running async Textract PDF extraction for 's3://%s/%s' (region=%s)",
            bucket,
            key,
            resolved_textract_region,
        )
        try:
            return _extract_s3_pdf_async(textract, bucket, key)
        except (ClientError, BotoCoreError) as exc:
            logger.warning(
                "Async Textract S3 PDF extraction unavailable (%s); downloading S3 bytes and falling back.",
                exc,
            )
            raw_bytes = download_s3_object(bucket=bucket, key=key, region_name=region_name)
            text = _extract_pdf_with_pypdf(raw_bytes)
            if text:
                return text
            response = textract.detect_document_text(Document={"Bytes": raw_bytes})
            return "\n".join(_lines_from_blocks(response.get("Blocks", [])))

    if document_bytes is not None:
        logger.info("Running synchronous Textract extraction on raw bytes (%d bytes)", len(document_bytes))
        response = textract.detect_document_text(Document={"Bytes": document_bytes})
        return "\n".join(_lines_from_blocks(response.get("Blocks", [])))

    if bucket and key:
        logger.info(
            "Running synchronous Textract extraction for 's3://%s/%s' (region=%s)",
            bucket,
            key,
            resolved_textract_region,
        )
        try:
            response = textract.detect_document_text(
                Document={"S3Object": {"Bucket": bucket, "Name": key}}
            )
        except (ClientError, BotoCoreError) as exc:
            logger.warning(
                "Cross-region Textract S3Object failed (%s); falling back to raw bytes.",
                exc,
            )
            raw_bytes = download_s3_object(bucket=bucket, key=key, region_name=region_name)
            response = textract.detect_document_text(Document={"Bytes": raw_bytes})
        return "\n".join(_lines_from_blocks(response.get("Blocks", [])))

    raise ValueError("Provide either document_bytes or both S3 bucket and key for Textract.")


def _extract_zip_documents(
    raw_bytes: bytes,
    bucket: str,
    key: str,
    textract_region: str | None = None,
) -> list[Document]:
    """Extract readable policy documents (.txt, .md, .pdf, images) from an S3 .zip archive."""
    docs: list[Document] = []
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        for info in zf.infolist():
            name = info.filename
            if info.is_dir() or name.startswith("__MACOSX/") or ".." in name.split("/"):
                continue

            lower_name = name.lower()
            entry_bytes = zf.read(name)
            text = ""

            if lower_name.endswith(TEXT_EXTENSIONS):
                text = entry_bytes.decode("utf-8", errors="replace")
            elif lower_name.endswith(".pdf"):
                text = _extract_pdf_with_pypdf(entry_bytes)
                if not text:
                    text = extract_text_with_textract(
                        document_bytes=entry_bytes,
                        textract_region=textract_region,
                    )
            elif lower_name.endswith(IMAGE_EXTENSIONS):
                text = extract_text_with_textract(
                    document_bytes=entry_bytes,
                    textract_region=textract_region,
                )
            else:
                logger.info("Skipping unsupported file inside zip '%s': %s", key, name)
                continue

            if text.strip():
                docs.append(Document(page_content=text, metadata={"source": f"s3://{bucket}/{key}#{name}"}))

    logger.info("Extracted %d document(s) from zip 's3://%s/%s'", len(docs), bucket, key)
    return docs


def load_s3_documents(
    bucket: str,
    key: str,
    use_textract: bool = False,
    region_name: str | None = None,
    textract_region: str | None = None,
) -> list[Document]:
    """Load a policy document (or .zip bundle) from Amazon S3 into LangChain Documents."""
    lower_key = key.lower()
    resolved_textract_region = textract_region or config.TEXTRACT_REGION

    if lower_key.endswith(".zip"):
        raw_bytes = download_s3_object(bucket=bucket, key=key, region_name=region_name)
        return _extract_zip_documents(raw_bytes, bucket=bucket, key=key, textract_region=resolved_textract_region)

    needs_ocr = lower_key.endswith(OCR_EXTENSIONS) or (use_textract and not lower_key.endswith(TEXT_EXTENSIONS))
    if needs_ocr:
        text = extract_text_with_textract(
            bucket=bucket,
            key=key,
            region_name=region_name,
            textract_region=resolved_textract_region,
        )
    else:
        raw_bytes = download_s3_object(bucket=bucket, key=key, region_name=region_name)
        text = raw_bytes.decode("utf-8")

    source_uri = f"s3://{bucket}/{key}"
    logger.info("Loaded document from '%s' (%d chars, textract=%s)", source_uri, len(text), needs_ocr)
    return [Document(page_content=text, metadata={"source": source_uri})]
