"""Step 3: turn text into numbers (vectors) using Jina or Amazon Bedrock."""


from langchain_community.embeddings import JinaEmbeddings

from hr_assistant import config
from hr_assistant.logger import get_logger

logger = get_logger(__name__)


def get_embeddings_model():
    """Return the configured embeddings model ('jina' default or AWS 'bedrock')."""
    if config.EMBEDDING_PROVIDER == "bedrock":
        from langchain_aws import BedrockEmbeddings

        logger.info(
            "Initializing Amazon Bedrock embeddings '%s' in '%s'",
            config.BEDROCK_EMBEDDING_MODEL_ID,
            config.AWS_REGION,
        )
        return BedrockEmbeddings(
            model_id=config.BEDROCK_EMBEDDING_MODEL_ID,
            region_name=config.AWS_REGION,
        )

    logger.info("Initializing Jina embeddings model '%s'", config.EMBEDDING_MODEL_NAME)
    return JinaEmbeddings(model_name=config.EMBEDDING_MODEL_NAME)