"""All settings for the app live here, in one place."""


import os
from dotenv import load_dotenv

load_dotenv()

## AWS RUNTIME SECRETS (OPTIONAL — REPLACES .env KEYS IN PRODUCTION)

AWS_REGION = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION", "ap-south-2")
AWS_SECRET_NAME = os.getenv("AWS_SECRET_NAME")
LOADED_AWS_SECRET_KEYS: list[str] = []

if AWS_SECRET_NAME:
    from botocore.exceptions import BotoCoreError
    from hr_assistant.aws_secrets import load_aws_secrets

    try:
        LOADED_AWS_SECRET_KEYS = sorted(load_aws_secrets(AWS_SECRET_NAME, region_name=AWS_REGION).keys())
    except BotoCoreError as exc:
        print(f"[SecretsManager] Warning: could not reach AWS Secrets Manager '{AWS_SECRET_NAME}': {exc}", flush=True)

## ENV VAR / SECRET - LLMS

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
JINA_API_KEY = os.getenv("JINA_API_KEY")

# GUARD MODEL

GUARD_MODEL_NAME = "openai/gpt-oss-20b"

# TRACING

LANGSMITH_TRACING = os.getenv("LANGSMITH_TRACING", "false")
LANGSMITH_ENDPOINT = os.getenv("LANGSMITH_ENDPOINT")
LANGSMITH_API_KEY = os.getenv("LANGSMITH_API_KEY")
LANGSMITH_PROJECT = os.getenv("LANGSMITH_PROJECT")





## DEFINE PATH - DATA / VECTOR STORE 

DATA_FILE_PATH = os.path.join("data", "hr_policy.txt")

## VECTORE STORES 

# IN MEMORY 
# persistent memory - vectors # 100gb - ingestion 
# cloud memory 

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_COLLECTION_NAME = os.getenv("QDRANT_COLLECTION_NAME", "hr_policy")

## MODELS
# LLM and EMBEDDING PROVIDER TOGGLES ("groq"/"jina" or AWS-native "bedrock")

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "groq").lower()
EMBEDDING_PROVIDER = os.getenv("EMBEDDING_PROVIDER", "jina").lower()
GUARD_PROVIDER = os.getenv("GUARD_PROVIDER", LLM_PROVIDER).lower()

LLM_MODEL_NAME = os.getenv("LLM_MODEL_NAME", "openai/gpt-oss-20b")
EMBEDDING_MODEL_NAME = os.getenv("EMBEDDING_MODEL_NAME", "jina-embeddings-v2-base-en")

BEDROCK_LLM_MODEL_ID = os.getenv("BEDROCK_LLM_MODEL_ID", "apac.amazon.nova-lite-v1:0")
BEDROCK_EMBEDDING_MODEL_ID = os.getenv("BEDROCK_EMBEDDING_MODEL_ID", "amazon.titan-embed-text-v2:0")

## ENTERPRISE AWS SERVICES (ALL FEATURE-FLAGGED BY ENV VARS)

# Storage, Queue & Document OCR (S3 + SQS + Textract; Textract uses ap-south-1 when app region is ap-south-2)
S3_BUCKET_NAME = os.getenv("S3_BUCKET_NAME")
S3_DOCUMENT_KEY = os.getenv("S3_DOCUMENT_KEY", "hr_policy.txt")
SQS_QUEUE_URL = os.getenv("SQS_QUEUE_URL")
TEXTRACT_ENABLED = os.getenv("TEXTRACT_ENABLED", "false").lower() == "true"
TEXTRACT_REGION = os.getenv("TEXTRACT_REGION") or ("ap-south-1" if AWS_REGION == "ap-south-2" else AWS_REGION)

# Persistence & Audit Logs (DynamoDB)
DYNAMODB_TABLE_NAME = os.getenv("DYNAMODB_TABLE_NAME")

# Caching & Rate Limiting (Amazon ElastiCache for Redis)
REDIS_URL = os.getenv("REDIS_URL")
ELASTICACHE_SERVERLESS_NAME = os.getenv("ELASTICACHE_SERVERLESS_NAME")
ELASTICACHE_CLUSTER_ID = os.getenv("ELASTICACHE_CLUSTER_ID")
REDIS_CACHE_TTL_SECONDS = int(os.getenv("REDIS_CACHE_TTL_SECONDS", "3600"))
REDIS_RATE_LIMIT_PER_MIN = int(os.getenv("REDIS_RATE_LIMIT_PER_MIN", "0"))

# Authentication (Amazon Cognito JWT)
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID")
COGNITO_APP_CLIENT_ID = os.getenv("COGNITO_APP_CLIENT_ID")
COGNITO_REGION = os.getenv("COGNITO_REGION") or AWS_REGION

# Monitoring & Tracing (CloudWatch EMF/Direct Metrics, CloudWatch Logs + AWS X-Ray)
CLOUDWATCH_NAMESPACE = os.getenv("CLOUDWATCH_NAMESPACE", "HRPolicyAssistant")
CLOUDWATCH_PUSH_METRICS = os.getenv("CLOUDWATCH_PUSH_METRICS", "false").lower() == "true"
CLOUDWATCH_LOG_GROUP = os.getenv("CLOUDWATCH_LOG_GROUP")
ENABLE_XRAY = os.getenv("ENABLE_XRAY", "false").lower() == "true"

## CHUNK / TEXT SPLITTING CONFIG

CHUNK_SIZE = 500
CHUNK_OVERLAP = 60

# RETRIVAL RESULTS
TOP_K_RESULTS = 3


## SYSTEM INSTRUCTIONS

SYSTEM_PROMPT = (
    "You are a friendly HR assistant. Always use the search_hr_policy tool to look up "
    "facts before answering. If the answer isn't in the search results, say you don't know "
    "instead of guessing."
)


def check_api_keys() -> None:
    """Stop early with a clear message if a required API key is missing."""
    needs_groq = LLM_PROVIDER == "groq" or GUARD_PROVIDER == "groq"
    if needs_groq and not (GROQ_API_KEY or os.getenv("GROQ_API_KEY")):
        raise ValueError("Missing GROQ_API_KEY. Please add it to your .env file or AWS Secrets Manager.")
    if EMBEDDING_PROVIDER == "jina" and not (JINA_API_KEY or os.getenv("JINA_API_KEY")):
        raise ValueError("Missing JINA_API_KEY. Please add it to your .env file or AWS Secrets Manager.")
    if not (QDRANT_URL or os.getenv("QDRANT_URL")) or not (QDRANT_API_KEY or os.getenv("QDRANT_API_KEY")):
        raise ValueError("Missing QDRANT_URL/QDRANT_API_KEY. Please add them to your .env file or AWS Secrets Manager.")
