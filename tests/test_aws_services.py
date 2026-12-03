"""Unit tests covering enterprise AWS service integrations (mocked, no live AWS calls)."""

import json
import sys
import types
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from langchain_core.documents import Document
import pytest

import api
from hr_assistant import config
from hr_assistant.aws_auth import get_current_user
from hr_assistant.aws_dynamodb import get_session_history, log_qa_interaction
from hr_assistant.aws_observability import emit_cloudwatch_metric, xray_subsegment
from hr_assistant.aws_secrets import load_aws_secrets
from hr_assistant.aws_storage import extract_text_with_textract, load_s3_documents
from hr_assistant.embeddings import get_embeddings_model
from hr_assistant.llm import get_llm
import ingest_worker


def test_load_aws_secrets_populates_env_without_overwriting_existing(monkeypatch):
    monkeypatch.delenv("TEST_AWS_KEY", raising=False)
    monkeypatch.setenv("EXISTING_KEY", "from-env")

    fake_sm = MagicMock()
    fake_sm.get_secret_value.return_value = {
        "SecretString": json.dumps({"TEST_AWS_KEY": "from-sm", "EXISTING_KEY": "sm-value"})
    }

    with patch("hr_assistant.aws_secrets.boto3.client", return_value=fake_sm) as mock_client:
        loaded = load_aws_secrets("hr/prod", region_name="ap-south-2")

    mock_client.assert_called_once_with("secretsmanager", region_name="ap-south-2")
    assert loaded == {"TEST_AWS_KEY": "from-sm"}
    assert config.os.environ["TEST_AWS_KEY"] == "from-sm"
    assert config.os.environ["EXISTING_KEY"] == "from-env"


def test_check_api_keys_respects_bedrock_provider(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
    monkeypatch.setattr(config, "GUARD_PROVIDER", "bedrock")
    monkeypatch.setattr(config, "EMBEDDING_PROVIDER", "bedrock")
    monkeypatch.setattr(config, "GROQ_API_KEY", None)
    monkeypatch.setattr(config, "JINA_API_KEY", None)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("JINA_API_KEY", raising=False)
    monkeypatch.setattr(config, "QDRANT_URL", "https://example.qdrant.io")
    monkeypatch.setattr(config, "QDRANT_API_KEY", "qdrant-key")

    config.check_api_keys()


def test_bedrock_llm_and_embeddings_toggle(monkeypatch):
    fake_mod = types.ModuleType("langchain_aws")
    fake_mod.ChatBedrockConverse = MagicMock(return_value="bedrock-llm")
    fake_mod.BedrockEmbeddings = MagicMock(return_value="bedrock-emb")
    monkeypatch.setitem(sys.modules, "langchain_aws", fake_mod)
    monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
    monkeypatch.setattr(config, "EMBEDDING_PROVIDER", "bedrock")

    assert get_llm() == "bedrock-llm"
    assert get_embeddings_model() == "bedrock-emb"
    fake_mod.ChatBedrockConverse.assert_called_once()
    fake_mod.BedrockEmbeddings.assert_called_once()


def test_load_s3_documents_plain_text_and_textract():
    fake_s3 = MagicMock()
    fake_s3.get_object.return_value = {"Body": MagicMock(read=lambda: b"Leave policy: 20 days.")}

    with patch("hr_assistant.aws_storage.boto3.client", return_value=fake_s3):
        docs = load_s3_documents("my-bucket", "hr_policy.txt", region_name="ap-south-2")

    assert len(docs) == 1
    assert docs[0].page_content == "Leave policy: 20 days."
    assert docs[0].metadata["source"] == "s3://my-bucket/hr_policy.txt"

    fake_textract = MagicMock()
    fake_textract.start_document_text_detection.return_value = {"JobId": "job-123"}
    fake_textract.get_document_text_detection.return_value = {
        "JobStatus": "SUCCEEDED",
        "Blocks": [
            {"BlockType": "PAGE", "Text": ""},
            {"BlockType": "LINE", "Text": "Scanned HR Policy"},
            {"BlockType": "LINE", "Text": "Line Two"},
        ],
    }

    with patch("hr_assistant.aws_storage.boto3.client", return_value=fake_textract):
        extracted = extract_text_with_textract(bucket="my-bucket", key="policy.pdf", region_name="ap-south-2")

    assert extracted == "Scanned HR Policy\nLine Two"


def test_dynamodb_log_and_history_query():
    fake_table = MagicMock()
    fake_table.query.return_value = {
        "Items": [{"PK": "SESSION#s1", "SK": "MSG#1", "question": "WFH?", "answer": "3 days."}]
    }
    fake_resource = MagicMock()
    fake_resource.Table.return_value = fake_table

    with patch("hr_assistant.aws_dynamodb.boto3.resource", return_value=fake_resource):
        sk = log_qa_interaction(
            session_id="s1",
            question="WFH?",
            answer="3 days.",
            user_id="user-42",
            latency_ms=123.6,
            table_name="hr-audit",
            region_name="ap-south-2",
        )
        items = get_session_history("s1", table_name="hr-audit", region_name="ap-south-2")

    assert sk.startswith("MSG#")
    fake_table.put_item.assert_called_once()
    saved_item = fake_table.put_item.call_args.kwargs["Item"]
    assert saved_item["PK"] == "SESSION#s1"
    assert saved_item["user_id"] == "user-42"
    assert saved_item["latency_ms"] == 124
    assert len(items) == 1
    assert items[0]["answer"] == "3 days."


def test_cognito_auth_disabled_and_enabled(monkeypatch):
    monkeypatch.setattr(config, "COGNITO_USER_POOL_ID", None)
    assert get_current_user(None) == {"sub": "anonymous", "auth_enabled": False}

    monkeypatch.setattr(config, "COGNITO_USER_POOL_ID", "ap-south-2_TestPool")
    client = TestClient(api.app)

    res_missing = client.post("/ask", json={"question": "Leave policy?"})
    assert res_missing.status_code == 401

    with patch("hr_assistant.aws_auth.verify_cognito_token", return_value={"sub": "user-99"}), patch(
        "api.build_hr_assistant", return_value=MagicMock()
    ), patch("api.ask", return_value="Allowed.") as mock_ask:
        res_ok = client.post(
            "/ask",
            json={"question": "Leave policy?", "session_id": "sess-9"},
            headers={"Authorization": "Bearer valid.jwt.token"},
        )

    assert res_ok.status_code == 200
    assert res_ok.json() == {"answer": "Allowed."}
    mock_ask.assert_called_once()
    assert mock_ask.call_args.kwargs["session_id"] == "sess-9"
    assert mock_ask.call_args.kwargs["user_id"] == "user-99"
    api._agent = None


def test_history_endpoint(monkeypatch):
    monkeypatch.setattr(config, "COGNITO_USER_POOL_ID", None)
    client = TestClient(api.app)
    with patch("api.get_session_history", return_value=[{"question": "Q", "answer": "A"}]):
        res = client.get("/history/sess-1")
    assert res.status_code == 200
    assert res.json() == {
        "session_id": "sess-1",
        "user_id": "anonymous",
        "items": [{"question": "Q", "answer": "A"}],
    }


def test_cloudwatch_emf_metric_and_xray_noop(monkeypatch, capsys):
    monkeypatch.setattr(config, "ENABLE_XRAY", False)
    with xray_subsegment("test.segment") as sub:
        assert sub is None

    payload = emit_cloudwatch_metric("QuestionCount", 1)
    stdout_line = capsys.readouterr().out.strip()
    parsed = json.loads(stdout_line)
    assert parsed["_aws"]["CloudWatchMetrics"][0]["Namespace"] == config.CLOUDWATCH_NAMESPACE
    assert parsed["QuestionCount"] == 1
    assert payload["QuestionCount"] == 1


def test_ingest_worker_parses_sqs_and_eventbridge_and_reindexes(capsys):
    sqs_event = {
        "Records": [
            {
                "eventSource": "aws:sqs",
                "body": json.dumps(
                    {
                        "Records": [
                            {
                                "s3": {
                                    "bucket": {"name": "hr-docs-bucket"},
                                    "object": {"key": "policies/leave+2026.pdf"},
                                }
                            }
                        ]
                    }
                ),
            }
        ]
    }
    eb_event = {
        "source": "aws.s3",
        "detail": {"bucket": {"name": "hr-docs-bucket"}, "object": {"key": "policies/leave 2026.pdf"}},
    }

    assert ingest_worker.extract_s3_locations(sqs_event) == [("hr-docs-bucket", "policies/leave 2026.pdf")]
    assert ingest_worker.extract_s3_locations(eb_event) == [("hr-docs-bucket", "policies/leave 2026.pdf")]

    fake_doc = [Document(page_content="New policy content " * 5, metadata={"source": "s3://hr-docs-bucket/policies/leave 2026.pdf"})]
    with patch("ingest_worker.config.check_api_keys"), patch(
        "ingest_worker.load_s3_documents", return_value=fake_doc
    ) as mock_load, patch("ingest_worker.upsert_documents_to_vector_store") as mock_upsert, patch(
        "ingest_worker.invalidate_qa_cache"
    ) as mock_invalidate:
        result = ingest_worker.handler(sqs_event)

    _ = capsys.readouterr()
    mock_load.assert_called_once()
    mock_upsert.assert_called_once()
    mock_invalidate.assert_called_once()
    assert result["ingested_files"] == 1
    assert result["ingested_chunks"] >= 1
    assert result["sources"] == ["s3://hr-docs-bucket/policies/leave 2026.pdf"]


class _FakeRedis:
    def __init__(self):
        self.store = {}
        self.ttls = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value
        self.ttls[key] = ex
        return True

    def incr(self, key):
        new_val = int(self.store.get(key, 0)) + 1
        self.store[key] = str(new_val)
        return new_val

    def expire(self, key, seconds):
        self.ttls[key] = seconds
        return True


def test_elasticache_redis_cache_invalidation_and_rate_limit(monkeypatch):
    from hr_assistant import aws_cache
    from hr_assistant import pipeline

    fake_redis = _FakeRedis()
    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.from_url = lambda *a, **kw: fake_redis
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)
    aws_cache._redis_clients.clear()
    monkeypatch.setattr(config, "REDIS_URL", "redis://hr-elasticache:6379/0")
    monkeypatch.setattr(config, "REDIS_CACHE_TTL_SECONDS", 1800)

    # Miss -> stores normalized key -> Hit
    assert aws_cache.get_cached_answer("  How many LEAVE days? ") is None
    assert aws_cache.set_cached_answer("How many leave days?", "20 days.") is True
    assert aws_cache.get_cached_answer("how   many  leave days?") == "20 days."

    # Invalidation bumps version in O(1), bypassing old cached answer
    assert aws_cache.invalidate_qa_cache() == 1
    assert aws_cache.get_cached_answer("how many leave days?") is None
    assert aws_cache.set_cached_answer("WFH days?", "3 days.") is True
    assert aws_cache.invalidate_qa_cache() == 2
    assert aws_cache.get_cached_answer("WFH days?") is None

    # Pipeline hits cache without calling agent.invoke
    fake_agent = MagicMock()
    with patch("hr_assistant.pipeline.check_input", return_value=(True, "")), patch(
        "hr_assistant.pipeline.check_output", return_value=(True, "")
    ):
        fake_agent.invoke.return_value = {"messages": [MagicMock(content="Fresh answer.")]}
        assert pipeline.ask(fake_agent, "Leave carry over?") == "Fresh answer."
        assert pipeline.ask(fake_agent, "leave carry over?") == "Fresh answer."
    fake_agent.invoke.assert_called_once()

    # Distributed rate limiting returns 429 on /ask when exceeded
    monkeypatch.setattr(config, "REDIS_RATE_LIMIT_PER_MIN", 2)
    monkeypatch.setattr(config, "COGNITO_USER_POOL_ID", None)
    client = TestClient(api.app)
    with patch("api.get_agent", return_value=fake_agent), patch("api.ask", return_value="OK"):
        assert client.post("/ask", json={"question": "Q1"}).status_code == 200
        assert client.post("/ask", json={"question": "Q2"}).status_code == 200
        assert client.post("/ask", json={"question": "Q3"}).status_code == 429

    aws_cache._redis_clients.clear()


def test_resolve_elasticache_redis_url_via_boto3(monkeypatch):
    from hr_assistant import aws_cache

    monkeypatch.setattr(config, "REDIS_URL", None)
    monkeypatch.setattr(config, "ELASTICACHE_SERVERLESS_NAME", "hr-assistant-cache")
    monkeypatch.setattr(config, "ELASTICACHE_CLUSTER_ID", None)

    fake_ec = MagicMock()
    fake_ec.describe_serverless_caches.return_value = {
        "ServerlessCaches": [{"Endpoint": {"Address": "hr-cache.serverless.aps2.cache.amazonaws.com", "Port": 6379}}]
    }

    with patch("hr_assistant.aws_cache.boto3.client", return_value=fake_ec):
        resolved = aws_cache.resolve_elasticache_redis_url(region_name="ap-south-2")

    assert resolved == "rediss://hr-cache.serverless.aps2.cache.amazonaws.com:6379/0"
