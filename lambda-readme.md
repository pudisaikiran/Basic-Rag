# HR Policy Assistant — Serverless Deployment Guide (API Gateway + AWS Lambda + ECR + GitHub Actions)

This README covers the **serverless deployment** on the `development` branch using **GitHub Actions → Amazon ECR → AWS Lambda (Container Image) → Amazon API Gateway** (`ap-south-2`, Hyderabad).

---

## 1. Architecture & Request Flow

```text
Developer (VS Code)
   │  git push origin development
   ▼
GitHub Actions (.github/workflows/deploy-lambda.yml)
   ├── 1. test            ──► python -m pytest tests/ -v
   ├── 2. evaluate        ──► EVAL_LIMIT=5 python evaluate.py (LangSmith)
   ├── 3. build-and-push  ──► Build Dockerfile.lambda (--provenance=false --sbom=false --load)
   │                          ──► Push image to Amazon ECR (hr-assistant-lambda)
   └── 4. deploy          ──► aws lambda update-function-code --function-name hr-assistant-api
                              ──► AWS Lambda pulls the new image directly from ECR

Client / Browser
   │  HTTPS (/chat, /ask, /health, /docs)
   ▼
Amazon API Gateway (hr-assistant-gateway — HTTP API, $default stage, ANY /{proxy+})
   │  Invokes Lambda with HTTP event JSON
   ▼
AWS Lambda (hr-assistant-api — Container image from ECR hr-assistant-lambda)
   │  CMD ["api.handler"] → Mangum(app) → FastAPI
   │  • Cold start: build_hr_assistant() connects to Qdrant Cloud & Groq
   │  • Warm calls: ask(get_agent(), question)
   ▼
Qdrant Cloud (hr_policy) + Groq (openai/gpt-oss-20b) + Jina + LangSmith
```

---

## 2. Files Added / Used for Lambda Deployment

| File | Role |
|---|---|
| `api.py` | FastAPI + `Mangum(app)` serverless entrypoint (`handler = Mangum(app)`). Serves `GET /chat` & `GET /` (browser Chat UI), `GET /health` (`{"status": "ok"}`), `POST /ask` (`{"question": "..."}` → `{"answer": "..."}`, returns HTTP `429` on Groq rate limit), and `GET /docs` (Swagger UI). Caches `_agent = build_hr_assistant()` across warm Lambda invocations. |
| `requirements.lambda.txt` | Slim runtime-only dependencies for Lambda (`python-dotenv`, `langchain`, `langchain-core`, `langchain-community`, `langchain-groq`, `langchain-text-splitters`, `langchain-qdrant`, `qdrant-client`, `fastapi`, `mangum`). Excludes `streamlit`/`pyarrow`, `openevals`/`tiktoken`, `jupyter`, and `pytest`. |
| `Dockerfile.lambda` | Uses `public.ecr.aws/lambda/python:3.12` (Amazon Linux 2023 with modern `glibc`), installs `uv`, installs `requirements.lambda.txt`, copies `hr_assistant/`, `data/`, and `api.py` into `${LAMBDA_TASK_ROOT}`, and runs `CMD ["api.handler"]`. |
| `.github/workflows/deploy-lambda.yml` | Runs automatically on `push` to `development` (and manual `workflow_dispatch`): `test` → `evaluate` → `build-and-push` → `deploy`. |
| `hr_assistant/logger.py` | Writes logs to `/tmp/logs` when `AWS_LAMBDA_FUNCTION_NAME` is set (since Lambda's `/var/task` directory is read-only) while streaming logs to CloudWatch Logs. |
| `tests/test_api.py` | Unit tests covering `/health`, `/`, `/chat`, `/ask`, blank question (`400`), and rate limit (`429`). |

---

## 3. Prerequisites: IAM User & GitHub Secrets (One-Time)

### A. AWS IAM User (`hr-rag`)
1. Go to **AWS Console → IAM → Users → `hr-rag`**.
2. Attach policies:
   - **`AmazonEC2ContainerRegistryFullAccess`** (create ECR repo + push/pull images)
   - **`AWSLambda_FullAccess`** (check & update Lambda function code from CI/CD)
3. Under **Security credentials → Create access key**, download `hr-rag_accessKeys.csv` (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`).

### B. GitHub Repository Secrets
In **GitHub Repo → Settings → Secrets and variables → Actions → Repository secrets**, set:

| Secret Name | Value | Used By |
|---|---|---|
| `APP_ENV_FILE` | Runtime app env vars (`GROQ_API_KEY`, `JINA_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_COLLECTION_NAME`, `LANGSMITH_*`) | `test` and `evaluate` jobs |
| `AWS_ACCESS_KEY_ID` | From `hr-rag_accessKeys.csv` | `build-and-push` and `deploy` jobs |
| `AWS_SECRET_ACCESS_KEY` | From `hr-rag_accessKeys.csv` | `build-and-push` and `deploy` jobs |

*(No `EC2_HOST`, `EC2_USER`, or `EC2_SSH_KEY` / `hr.pem` is needed for Lambda.)*

> **GitHub PAT requirement:** To push changes under `.github/workflows/`, your GitHub token must include the **`workflow`** scope. Never commit `.env`, `*.pem`, or `*_accessKeys.csv`.

---

## 4. Step-by-Step Setup & Deployment

### Step 1 — Push `development` to Build & Push the Container Image to ECR
1. Push your `development` branch:
   ```powershell
   git push -u origin development
   ```
2. GitHub Actions triggers **`.github/workflows/deploy-lambda.yml`**:
   - **`test`:** Writes `.env` from `APP_ENV_FILE`, installs `requirements.txt`, runs `python -m pytest tests/ -v`.
   - **`evaluate`:** Sets `EVAL_LIMIT="5"` and runs `python evaluate.py`.
   - **`build-and-push`:**
     - Authenticates with AWS (`ap-south-2`) and logs into ECR.
     - Checks if ECR repository **`hr-assistant-lambda`** exists (`aws ecr describe-repositories || aws ecr create-repository`).
     - Builds `Dockerfile.lambda` on the `ubuntu-latest` (`x86_64`) runner:
       ```bash
       docker buildx build \
         --platform linux/amd64 \
         --provenance=false \
         --sbom=false \
         --load \
         -f Dockerfile.lambda \
         -t "$IMAGE:$GITHUB_SHA" \
         -t "$IMAGE:latest" \
         .
       ```
       *(`--provenance=false --sbom=false --load` guarantees a single-arch Docker manifest without OCI Index/attestation layers, which AWS Lambda requires.)*
     - Pushes `<ACCOUNT_ID>.dkr.ecr.ap-south-2.amazonaws.com/hr-assistant-lambda:<GITHUB_SHA>` and `:latest` to **Amazon ECR**.
   - **`deploy` (first run):** Checks `aws lambda get-function --function-name hr-assistant-api`. Before the Lambda is created in AWS Console, it prints the pushed ECR image URI so you can complete Step 2.

---

### Step 2 — Create the AWS Lambda Function (`hr-assistant-api`) in AWS Console (`ap-south-2`)
1. Go to **AWS Console → Lambda (Region: `ap-south-2` Hyderabad) → Create an Event Function**.
2. Choose **Container image** (3rd card on the right).
3. **Function name:** `hr-assistant-api`
4. **Container image URI:** Click **Browse images** → select **`hr-assistant-lambda`** → pick **`latest`** (the clean single-manifest SHA).
5. Leave **Container image overrides** (`ENTRYPOINT`, `CMD`, `WORKDIR`) empty.
6. Leave default execution role (creates CloudWatch Logs permissions) and click **Create Event Function**.
7. Open **`hr-assistant-api` → Configuration**:
   - **General configuration → Edit:**
     - **Memory:** `1024 MB`
     - **Timeout:** `30 sec`
   - **Environment variables → Edit:** Add these **9** keys (no quotes, no leading spaces/tabs, and do **not** add reserved `AWS_*` keys):
     - `GROQ_API_KEY`
     - `JINA_API_KEY`
     - `QDRANT_URL`
     - `QDRANT_API_KEY`
     - `QDRANT_COLLECTION_NAME` = `hr_policy`
     - `LANGSMITH_TRACING` = `true`
     - `LANGSMITH_ENDPOINT` = `https://api.smith.langchain.com`
     - `LANGSMITH_API_KEY`
     - `LANGSMITH_PROJECT` = `sai-project`

---

### Step 3 — Create Amazon API Gateway (`hr-assistant-gateway`) in AWS Console (`ap-south-2`)
1. Go to **AWS Console → API Gateway (`ap-south-2`) → Create API → HTTP API → Build**.
2. **Configure API:**
   - **API name:** `hr-assistant-gateway`
   - **IP address type:** `IPv4`
   - **Integrations → Add integration:** Select **`Lambda`** (not `HTTP`) → pick **`hr-assistant-api`** → **Next**.
3. **Configure routes:**
   - Create route: Method **`ANY`**, Resource path **`/{proxy+}`**.
   - Under **Develop → Integrations → Attach integrations to routes**, select **`ANY /{proxy+}`** → **Choose an existing integration** → **`hr-assistant-api`** → **Attach integration**.
4. **Stages:**
   - Keep **`$default`** with **Auto-deploy: enabled** (so URLs have no `/prod` prefix and route updates apply automatically).
5. Copy the **Invoke URL**, e.g. `https://<api-id>.execute-api.ap-south-2.amazonaws.com`.

---

## 5. Subsequent Automatic Deploys

Once Steps 1–3 are complete, every push to `development`:
1. Runs `test` → `evaluate` → `build-and-push` (pushes new image to **ECR `hr-assistant-lambda`**).
2. Runs `deploy`:
   ```bash
   aws lambda update-function-code \
     --function-name hr-assistant-api \
     --image-uri "$IMAGE"
   aws lambda wait function-updated \
     --function-name hr-assistant-api
   ```
3. **AWS Lambda pulls the new image from ECR** (`PackageType: Image`, `CodeSize: 0`) and swaps live traffic automatically.

---

## 6. Testing & Using the Live Serverless App

- **Web Chat UI:** `https://<api-id>.execute-api.ap-south-2.amazonaws.com/chat`
- **Swagger UI:** `https://<api-id>.execute-api.ap-south-2.amazonaws.com/docs`
- **Health Check:** `https://<api-id>.execute-api.ap-south-2.amazonaws.com/health` → `{"status":"ok"}`
- **PowerShell API call:**
  ```powershell
  Invoke-RestMethod -Method Post `
    -Uri "https://<api-id>.execute-api.ap-south-2.amazonaws.com/ask" `
    -ContentType "application/json" `
    -Body '{"question": "How many paid annual leave days do I get?"}'
  ```
- **Logs:** View runtime logs in **AWS CloudWatch → Log groups → `/aws/lambda/hr-assistant-api`**.

### Local Testing
```powershell
uvicorn api:app --reload
python -m pytest tests/test_api.py -v
```

---

## 7. Key Fixes Applied for Lambda Compatibility

- **Image manifest rejected by Lambda:** Added `--provenance=false --sbom=false --load` in `deploy-lambda.yml` so Docker pushes a standard single-arch manifest instead of an OCI Image Index.
- **`tiktoken` Rust build error on AL2 (`python:3.11`):** Switched `Dockerfile.lambda` to `public.ecr.aws/lambda/python:3.12` (AL2023) and slim `requirements.lambda.txt`.
- **Read-only `/var/task` in Lambda:** `hr_assistant/logger.py` writes log files to `/tmp/logs` when `AWS_LAMBDA_FUNCTION_NAME` is set.
- **Groq 3 RPM guardrail limit (`429`):** Switched `GUARD_MODEL_NAME` to `openai/gpt-oss-20b`, added `max_retries=5`, and returned HTTP `429` cleanly in `api.py`.
- **API Gateway `Not Found` / `Internal Server Error`:** Attached `hr-assistant-api` to `ANY /{proxy+}`, increased Lambda Memory to `1024 MB` and Timeout to `30 sec`, and added the 9 runtime environment variables in Lambda Configuration.

