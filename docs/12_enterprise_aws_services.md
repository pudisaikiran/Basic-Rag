# Enterprise AWS Services Architecture Guide

All existing deployments (`.github/workflows/deploy.yml`, `deploy-lambda.yml`, `deploy-k8s.yml`) keep working with **zero required changes** because every AWS integration below is opt-in via environment variables.

---

## 1. Networking: ALB (HTTPS + Path Routing) + Route 53 Custom Domain

- **Existing NLB (`k8s/service.yaml`)**: Layer-4 Network Load Balancer on HTTP port 80 (`hr-assistant-service`).
- **Enterprise ALB (`k8s/ingress-alb.yaml`)**: Layer-7 Application Load Balancer with:
  - ACM TLS termination (`HTTPS:443`) + automatic `HTTP:80 -> HTTPS:443` redirect
  - Path-based routing (`/` -> Streamlit UI, `/api/*` -> FastAPI service)
  - Route 53 custom domain (`hr.example.com`) via Alias record or `external-dns` annotation

```bash
# Request ACM TLS certificate for hr.example.com in ap-south-2, then apply Ingress:
kubectl apply -f k8s/ingress-alb.yaml
```

---

## 2. Storage & AI/ML: Amazon S3 + Textract + Amazon Bedrock

- **S3 Document Source** (`hr_assistant/aws_storage.py`, `hr_assistant/document_loader.py`):
  - Set `S3_BUCKET_NAME` and `S3_DOCUMENT_KEY` to load `s3://<bucket>/<key>` instead of local `data/hr_policy.txt`.
- **Amazon Textract OCR**:
  - Automatically runs for `.pdf`, `.png`, `.jpg`, `.jpeg`, `.tiff` objects or whenever `TEXTRACT_ENABLED=true`.
- **Amazon Bedrock Toggle** (`hr_assistant/llm.py`, `hr_assistant/embeddings.py`, `hr_assistant/guardrails.py`):
  - Default uses Groq + Jina (`LLM_PROVIDER=groq`, `EMBEDDING_PROVIDER=jina`).
  - Switch to AWS-native models anytime with:
    ```bash
    LLM_PROVIDER=bedrock
    EMBEDDING_PROVIDER=bedrock
    GUARD_PROVIDER=bedrock
    BEDROCK_LLM_MODEL_ID=apac.amazon.nova-lite-v1:0
    BEDROCK_EMBEDDING_MODEL_ID=amazon.titan-embed-text-v2:0
    ```
  - Note: Bedrock Titan Embed (`1024` dims) vs Jina v2 (`768` dims) require a matching Qdrant collection (`QDRANT_COLLECTION_NAME`).

---

## 3. Databases: Amazon DynamoDB (Chat History & Q&A Audit Logs)

- Implemented in `hr_assistant/aws_dynamodb.py` and exposed on `GET /history/{session_id}` + `POST /ask` + Streamlit (`app.py`).
- Single-table schema (`PK = SESSION#<session_id>`, `SK = MSG#<ISO_UTC>#<uuid>`):

```bash
aws dynamodb create-table \
  --table-name hr-assistant-audit \
  --attribute-definitions AttributeName=PK,AttributeType=S AttributeName=SK,AttributeType=S \
  --key-schema AttributeName=PK,KeyType=HASH AttributeName=SK,KeyType=RANGE \
  --billing-mode PAY_PER_REQUEST \
  --region ap-south-2
```

Set `DYNAMODB_TABLE_NAME=hr-assistant-audit` to enable persistence.

---

## 3b. Caching & Rate Limiting: Amazon ElastiCache (Redis)

- Implemented in `hr_assistant/aws_cache.py` and wired into `pipeline.ask()`, `api.py`, and `ingest_worker.py`.
- **Q&A Response Caching**: Normalized questions (`rag:qa:v<version>:<sha256>`) are served directly from ElastiCache Redis after passing input guardrails, avoiding redundant LLM/Qdrant latency and API rate limits.
- **Zero-Downtime Cache Invalidation**: Whenever `ingest_worker.handler` re-indexes a new HR policy document from S3, it bumps `rag:qa:version` in O(1) so stale policy answers are immediately invalidated.
- **Distributed Rate Limiting**: Optional per-user per-minute quota shared across all EKS pods / Lambda containers (`REDIS_RATE_LIMIT_PER_MIN`).

```bash
# Enable Amazon ElastiCache (direct endpoint OR boto3 auto-discovery)
REDIS_URL=rediss://hr-cache-xxx.serverless.aps2.cache.amazonaws.com:6379/0
# Or let boto3 discover the endpoint automatically from AWS ElastiCache:
# ELASTICACHE_SERVERLESS_NAME=hr-assistant-cache
# ELASTICACHE_CLUSTER_ID=hr-assistant-redis
REDIS_CACHE_TTL_SECONDS=3600
REDIS_RATE_LIMIT_PER_MIN=30
```

To provision ElastiCache, DynamoDB, S3, SQS, Cognito, Secrets Manager, and CloudWatch Alarms programmatically via `boto3` instead of clicking in the AWS Console:

```bash
python infra/setup_aws_resources.py --region ap-south-2 --prefix hr-assistant          # dry-run
python infra/setup_aws_resources.py --region ap-south-2 --prefix hr-assistant --apply  # create
```

---

## 4. Messaging: S3 -> SQS / EventBridge -> Lambda (or CLI Worker) Async Re-Indexing

- Worker entrypoint: `ingest_worker.handler` (`ingest_worker.py`) — also supports long-polling directly via `python ingest_worker.py` (`SQS_QUEUE_URL`).
- Automatically parses **S3 ObjectCreated**, **SQS batches wrapping S3 events**, and **EventBridge `aws.s3` events**.
- Whenever a new HR document (`.txt`, `.pdf`, scanned image, or **`.zip` archive** containing multiple `.txt`/`.md`/`.pdf`/image files) is uploaded to S3, the worker extracts text, chunks it, calls `upsert_documents_to_vector_store()` against Qdrant Cloud, and invalidates ElastiCache Redis.

```bash
# Example SQS queue + Lambda or local worker poll
aws sqs create-queue --queue-name hr-doc-ingest-queue --region ap-south-2
# Point S3 Event Notification (s3:ObjectCreated:*) -> SQS queue -> ingest_worker.handler
# Or poll directly with SQS_QUEUE_URL set:
python ingest_worker.py --once
```

---

## 5. Security: AWS Secrets Manager + Amazon Cognito JWT

- **AWS Secrets Manager** (`hr_assistant/aws_secrets.py`, `hr_assistant/config.py`):
  - Store `GROQ_API_KEY`, `JINA_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY`, `LANGSMITH_API_KEY` as a JSON secret (`hr-assistant/prod`) and set `AWS_SECRET_NAME=hr-assistant/prod`.
  - Loaded automatically at startup without shipping `.env` files to production.
- **Amazon Cognito JWT** (`hr_assistant/aws_auth.py`):
  - Set `COGNITO_USER_POOL_ID` and `COGNITO_APP_CLIENT_ID`.
  - Every `/ask` and `/history/{session_id}` call validates `Authorization: Bearer <JWT>` against Cognito's RS256 JWKS endpoint and attaches `user_id` (`sub`) to DynamoDB audit records.

---

## 6. Monitoring: CloudWatch Metrics, CloudWatch Logs, Alarms + AWS X-Ray

- **CloudWatch Metrics & Logs** (`hr_assistant/aws_observability.py`):
  - Emits structured CloudWatch EMF JSON to stdout for Lambda/EKS (`QuestionCount`, `CacheHitCount`, `CacheMissCount`, `BlockedRequestCount`, `ErrorCount`, `AnswerLatencyMs`, `IngestedDocumentsCount`, `IngestedChunksCount`).
  - Set `CLOUDWATCH_PUSH_METRICS=true` to also push metrics directly to AWS CloudWatch via `boto3.put_metric_data` (works from EC2, EKS, or local laptop without CloudWatch Agent).
  - Set `CLOUDWATCH_LOG_GROUP=/hr-assistant/app` to stream application logs directly to AWS CloudWatch Logs (`Log groups`).
- **CloudWatch Alarm example** (alert if high latency or error spike):
  ```bash
  aws cloudwatch put-metric-alarm \
    --alarm-name hr-assistant-high-errors \
    --namespace HRPolicyAssistant \
    --metric-name ErrorCount \
    --statistic Sum \
    --period 300 \
    --threshold 5 \
    --comparison-operator GreaterThanOrEqualToThreshold \
    --evaluation-periods 1 \
    --region ap-south-2
  ```
- **AWS X-Ray** (`ENABLE_XRAY=true`):
  - Attaches FastAPI request segment middleware + subsegments (`guardrails.input`, `rag.agent_invoke`, `guardrails.output`, `ingest.s3_document`).

---

## 7. Content Delivery: CloudFront CDN in Front of Web UI / API Gateway

- Create one CloudFront distribution with two origins:
  1. **S3 static bucket origin** (with Origin Access Control / OAC) for cached static chat frontend assets (`/`).
  2. **API Gateway HTTP API origin** (forward `Authorization`, `Content-Type`, disable caching with `CachingDisabled` policy) for dynamic `/ask`, `/history/*`, and `/health` paths.
- Attach AWS WAF WebACL to CloudFront for edge rate-limiting and managed OWASP rules, and point your Route 53 Alias record to the CloudFront domain.
