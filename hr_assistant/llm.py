"""Step 6: connect to the LLM (Groq default or AWS-native Amazon Bedrock)."""


from langchain_groq import ChatGroq

from hr_assistant import config
from hr_assistant.logger import get_logger

logger = get_logger(__name__)


def get_llm():
    """Return the configured chat model ('groq' default or AWS 'bedrock')."""
    if config.LLM_PROVIDER == "bedrock":
        from langchain_aws import ChatBedrockConverse

        logger.info(
            "Initializing Amazon Bedrock chat model '%s' in '%s'",
            config.BEDROCK_LLM_MODEL_ID,
            config.AWS_REGION,
        )
        return ChatBedrockConverse(
            model=config.BEDROCK_LLM_MODEL_ID,
            region_name=config.AWS_REGION,
        )

    logger.info("Initializing Groq LLM '%s'", config.LLM_MODEL_NAME)
    return ChatGroq(model=config.LLM_MODEL_NAME, max_retries=5)