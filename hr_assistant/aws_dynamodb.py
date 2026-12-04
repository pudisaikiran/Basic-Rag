"""Amazon DynamoDB persistence for chat history, user sessions, and Q&A audit logs."""

from datetime import datetime, timezone
import uuid

import boto3

from hr_assistant import config
from hr_assistant.logger import get_logger

logger = get_logger(__name__)
_key_names_cache: dict[str, tuple[str, str | None]] = {}


def _get_table(table_name: str | None = None, region_name: str | None = None):
    name = table_name or config.DYNAMODB_TABLE_NAME
    if not name:
        return None
    resource = boto3.resource("dynamodb", region_name=region_name or config.AWS_REGION)
    return resource.Table(name)


def _resolve_key_names(table) -> tuple[str, str | None]:
    """Detect the table's partition/sort key attribute names (e.g. PK/SK or pk/sk)."""
    table_key = getattr(table, "name", None)
    if isinstance(table_key, str) and table_key in _key_names_cache:
        return _key_names_cache[table_key]

    try:
        schema = table.key_schema
        if isinstance(schema, list):
            pk_name = next((k["AttributeName"] for k in schema if k.get("KeyType") == "HASH"), "PK")
            sk_name = next((k["AttributeName"] for k in schema if k.get("KeyType") == "RANGE"), None)
            if isinstance(table_key, str):
                _key_names_cache[table_key] = (pk_name, sk_name)
            return pk_name, sk_name
    except Exception as exc:
        logger.debug("Using default PK/SK key names for DynamoDB: %s", exc)

    return "PK", "SK"


def log_qa_interaction(
    session_id: str,
    question: str,
    answer: str,
    user_id: str = "anonymous",
    latency_ms: float | None = None,
    blocked: bool = False,
    provider: str | None = None,
    table_name: str | None = None,
    region_name: str | None = None,
) -> str | None:
    """Persist one Q&A audit record for a session in Amazon DynamoDB.

    Single-table key layout:
      - PK: SESSION#<session_id>
      - SK: MSG#<UTC ISO timestamp>#<short uuid>
    Returns the sort key when written, or None if DynamoDB is not configured.
    """
    table = _get_table(table_name=table_name, region_name=region_name)
    if table is None:
        return None

    now = datetime.now(timezone.utc)
    timestamp = now.isoformat()
    sort_key = f"MSG#{timestamp}#{uuid.uuid4().hex[:8]}"
    resolved_provider = provider or config.LLM_PROVIDER

    pk_name, sk_name = _resolve_key_names(table)
    item = {
        pk_name: f"SESSION#{session_id}",
        "session_id": session_id,
        "user_id": user_id,
        "timestamp": timestamp,
        "question": question,
        "answer": answer,
        "blocked": blocked,
        "llm_provider": resolved_provider,
    }
    if sk_name:
        item[sk_name] = sort_key
    if latency_ms is not None:
        item["latency_ms"] = int(round(latency_ms))

    table.put_item(Item=item)
    logger.info("Logged Q&A interaction to DynamoDB (session=%s, sk=%s)", session_id, sort_key)
    return sort_key


def get_session_history(
    session_id: str,
    limit: int = 50,
    table_name: str | None = None,
    region_name: str | None = None,
) -> list[dict]:
    """Retrieve ordered chat/audit entries for a session from Amazon DynamoDB."""
    table = _get_table(table_name=table_name, region_name=region_name)
    if table is None:
        return []

    from boto3.dynamodb.conditions import Key

    pk_name, sk_name = _resolve_key_names(table)
    condition = Key(pk_name).eq(f"SESSION#{session_id}")
    if sk_name:
        condition = condition & Key(sk_name).begins_with("MSG#")

    response = table.query(
        KeyConditionExpression=condition,
        ScanIndexForward=True,
        Limit=limit,
    )
    return response.get("Items", [])
