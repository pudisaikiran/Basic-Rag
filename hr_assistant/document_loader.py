"""Step 1: read the raw document from Amazon S3 (with Textract OCR) or local disk."""

from langchain_community.document_loaders import TextLoader
from langchain_core.documents import Document

from hr_assistant import config
from hr_assistant.aws_storage import OCR_EXTENSIONS, extract_text_with_textract, load_s3_documents
from hr_assistant.logger import get_logger

logger = get_logger(__name__)


def load_document(
    file_path: str = config.DATA_FILE_PATH,
    s3_bucket: str | None = None,
    s3_key: str | None = None,
):
    """Load a policy document from S3 (when configured) or the local filesystem."""
    bucket = s3_bucket or config.S3_BUCKET_NAME
    key = s3_key or config.S3_DOCUMENT_KEY

    if bucket:
        return load_s3_documents(
            bucket=bucket,
            key=key,
            use_textract=config.TEXTRACT_ENABLED,
            region_name=config.AWS_REGION,
            textract_region=config.TEXTRACT_REGION,
        )

    if file_path.lower().endswith(OCR_EXTENSIONS) or config.TEXTRACT_ENABLED:
        logger.info("Loading local document '%s' with Amazon Textract", file_path)
        with open(file_path, "rb") as fh:
            text = extract_text_with_textract(
                document_bytes=fh.read(),
                region_name=config.AWS_REGION,
            )
        return [Document(page_content=text, metadata={"source": file_path})]

    logger.info("Loading document from '%s'", file_path)
    loader = TextLoader(file_path, encoding="utf-8")
    documents = loader.load()
    logger.info("Loaded %d document(s)", len(documents))
    return documents