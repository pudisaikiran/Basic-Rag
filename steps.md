# Complete End-to-End Deployment Steps (EC2 + ECR and API Gateway + AWS Lambda + ECR)

This document records **every step used to build, test, containerize, and deploy** the **HR Policy Assistant** RAG application on AWS using **GitHub Actions CI/CD** across both branches:
- **`main` branch:** Always-on Streamlit app on **Amazon EC2 + Amazon ECR**
- **`development` branch:** Serverless FastAPI + Chat UI on **Amazon API Gateway + AWS Lambda + Amazon ECR**

> **Security rule:** Never commit `.env`, `*.pem`, or `*_accessKeys.csv` to Git. All three are ignored in `.gitignore`.

---

## 1. Application Architecture & Files Used

### Core RAG Pipeline (`hr_assistant/`) — Shared by Both Deployments
- `hr_assistant/config.py` — Loads `.env` (`load_dotenv()`), reads `GROQ_API_KEY`, `JINA_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_COLLECTION_NAME` (`hr_policy`), and `LANGSMITH_*`, and sets:
  - `LLM_MODEL_NAME = "openai/gpt-oss-20b"`
  - `GUARD_MODEL_NAME = "openai/gpt-oss-20b"`
  - `EMBEDDING_MODEL_NAME = "jina-embeddings-v2-base-en"`
  - `CHUNK_SIZE = 500`, `CHUNK_OVERLAP = 60`, `TOP_K_RESULTS = 3`
- `hr_assistant/document_loader.py` & `hr_assistant/splitter.py` — Loads `data/hr_policy.txt` and splits it into 9 chunks.
- `hr_assistant/embeddings.py` & `hr_assistant/vector_store.py` — Uses Jina embeddings and stores/reuses vectors in **Qdrant Cloud** (`hr_policy`).
- `hr_assistant/tools.py` — Exposes `search_hr_policy` retriever tool (`top_k = 3`).
- `hr_assistant/llm.py` — Uses `ChatGroq(model=config.LLM_MODEL_NAME, max_retries=5)`.
- `hr_assistant/guardrails.py` — Runs `check_input` and `check_output` via `ChatGroq(model=config.GUARD_MODEL_NAME, temperature=0, max_retries=5, model_kwargs={"response_format": {"type": "json_object"}})`.
- `hr_assistant/pipeline.py` — `build_hr_assistant()` builds/reuses the Qdrant vector store + agent; `ask(agent, question)` runs input guard → agent → output guard.
- `hr_assistant/logger.py` — Logs to `logs/` locally/EC2, and automatically switches to `/tmp/logs` when `AWS_LAMBDA_FUNCTION_NAME` is set (because Lambda's `/var/task` filesystem is read-only).
- `hr_assistant/evaluation.py` & `evaluate.py` — Uploads/reuses LangSmith dataset `hr-policy-qna`, honors `EVAL_LIMIT` (`5` in CI), and runs sequential evaluation (`max_concurrency=1`) for correctness & groundedness.

### Deployment-Specific Entrypoints & Dockerfiles
| File | Branch | Purpose |
|---|---|---|
| `app.py` | `main` | Streamlit web UI (runs on port `8501`) |
| `Dockerfile` | `main` | `python:3.11-slim` + `uv` + `requirements.txt` → `CMD ["streamlit", "run", "app.py", "--server.address=0.0.0.0"]` |
| `.github/workflows/deploy.yml` | `main` | CI/CD pipeline deploying to **ECR + EC2** |
| `api.py` | `development` | FastAPI + `Mangum(app)` (`handler = Mangum(app)`) serving `/chat`, `/`, `/health`, `/ask`, and `/docs` |
| `requirements.lambda.txt` | `development` | Slim runtime-only dependencies (excludes `streamlit`/`pyarrow`, `openevals`/`tiktoken`, `jupyter`, `pytest`) |
| `Dockerfile.lambda` | `development` | `public.ecr.aws/lambda/python:3.12` + `uv` + `requirements.lambda.txt` → `CMD ["api.handler"]` |
| `.github/workflows/deploy-lambda.yml` | `development` | CI/CD pipeline deploying to **ECR + AWS Lambda** |
| `tests/test_ask.py` | both | Live integration smoke test (`ask(agent, question)`) |
| `tests/test_api.py` | `development` | FastAPI unit tests (`/health`, `/`, `/chat`, `/ask`, `400`, `429`) |

---

## 2. Step-by-Step: IAM User & Credentials Setup (One-Time, AWS Console)

1. Go to **AWS Console → IAM → Users → Create user** → name it **`hr-rag`**.
2. Under **Permissions → Attach policies directly**, attach:
   - `AmazonEC2ContainerRegistryFullAccess` (create ECR repos and push/pull container images)
   - `AmazonEC2FullAccess` (for EC2 management)
   - `AWSLambda_FullAccess` (so GitHub Actions can run `aws lambda get-function`, `update-function-code`, and `wait function-updated`)
3. Open user **`hr-rag` → Security credentials → Create access key**:
   - Download **`hr-rag_accessKeys.csv`** containing:
     - `Access key ID` → used as `AWS_ACCESS_KEY_ID`
     - `Secret access key` → used as `AWS_SECRET_ACCESS_KEY`
4. Ensure `.gitignore` ignores local secrets:
   - `.env`, `hr-rag_accessKeys.csv`, `*.pem`

---

## 3. Step-by-Step: GitHub Repository Secrets Setup (One-Time)

In GitHub: **Repository (`pudisaikiran/Basic-Rag`) → Settings → Secrets and variables → Actions → Repository secrets**, add:

| Secret Name | Value | Used By |
|---|---|---|
| `APP_ENV_FILE` | Runtime `.env` lines (`GROQ_API_KEY`, `JINA_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_COLLECTION_NAME`, `LANGSMITH_*`) | `test`, `evaluate`, and `deploy` (EC2) |
| `AWS_ACCESS_KEY_ID` | From `hr-rag_accessKeys.csv` | `build-and-push` and `deploy` |
| `AWS_SECRET_ACCESS_KEY` | From `hr-rag_accessKeys.csv` | `build-and-push` and `deploy` |
| `EC2_HOST` | EC2 Public IPv4 (e.g. `16.112.70.129`) | `deploy` on `main` (EC2 only) |
| `EC2_USER` | `ubuntu` | `deploy` on `main` (EC2 only) |
| `EC2_SSH_KEY` | Full contents of `hr.pem` (`-----BEGIN RSA PRIVATE KEY----- ...`) | `deploy` on `main` (EC2 only) |

> **GitHub PAT note:** When pushing commits that touch `.github/workflows/*.yml`, your GitHub Personal Access Token must have the **`workflow`** scope enabled (which automatically includes `repo`).

---

## 4. Deployment Path A: EC2 + ECR (`main` Branch)

### Step A1 — Create ECR Repository (`ap-south-2` Hyderabad)
1. **AWS Console → Amazon ECR → Private registry → Repositories → Create repository**.
2. Name: **`hr-assistant`** (region `ap-south-2`).

### Step A2 — Launch EC2 Instance (`ap-south-2`)
1. **AWS Console → EC2 → Launch instances**:
   - OS: **Ubuntu** (instance type e.g. `m7i-flex.large`)
   - **Key pair:** Create/select key pair and download **`hr.pem`**
   - **Security Group (Inbound rules):**
     - TCP port **`22`** (SSH — for GitHub Actions `appleboy/ssh-action@v1`)
     - TCP port **`8501`** (Custom TCP — for public access to Streamlit)
2. Copy the instance's **Public IPv4 address** (e.g. `16.112.70.129`) into GitHub Secret `EC2_HOST`.

### Step A3 — Push to `main` (`.github/workflows/deploy.yml`)
1. **`test`:** Writes `.env` from `APP_ENV_FILE`, installs `requirements.txt` via `uv`, runs `python -m pytest tests/ -v`.
2. **`evaluate`:** Sets `EVAL_LIMIT="5"` and runs `python evaluate.py` against LangSmith.
3. **`build-and-push`:** Logs into ECR (`ap-south-2`), builds `Dockerfile`, tags `<ECR_ACCOUNT>.dkr.ecr.ap-south-2.amazonaws.com/hr-assistant:<GITHUB_SHA>` and `:latest`, and pushes both to ECR.
4. **`deploy`:**
   - SSHes into EC2 using `EC2_HOST`, `EC2_USER` (`ubuntu`), and `EC2_SSH_KEY` (`hr.pem`).
   - Installs `docker.io` and AWS CLI v2 if missing.
   - Writes `$HOME/.env` from `APP_ENV_FILE` (`chmod 600`).
   - Logs into ECR (`aws ecr get-login-password`) and runs `docker pull "$IMAGE"`.
   - Stops/removes any old `hr-assistant` container and runs the new one:
     ```bash
     docker run -d --name hr-assistant --restart unless-stopped \
       -p 8501:8501 --env-file "$HOME/.env" "$IMAGE"
     ```
   - Prunes old images and health-checks `http://localhost:8501/_stcore/health`.
5. **Access URL:** `http://16.112.70.129:8501`

---

## 5. Deployment Path B: API Gateway + AWS Lambda + ECR (`development` Branch)

### Step B1 — Push `development` Branch to Generate & Store the Lambda Image in ECR
1. Create and switch to `development` (keeping `main` on EC2):
   ```powershell
   git checkout -b development
   git push -u origin development
   ```
2. GitHub Actions triggers **`.github/workflows/deploy-lambda.yml`**:
   - **`test`:** Runs `python -m pytest tests/ -v` (both `test_ask.py` and `test_api.py`).
   - **`evaluate`:** Runs `EVAL_LIMIT="5" python evaluate.py`.
   - **`build-and-push`:**
     - Logs into Amazon ECR (`ap-south-2`).
     - Runs `aws ecr describe-repositories --repository-names hr-assistant-lambda` and creates **`hr-assistant-lambda`** if it doesn't exist yet.
     - Builds `Dockerfile.lambda` on the `ubuntu-latest` (`x86_64`) runner using:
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
       *(Important: `--provenance=false --sbom=false --load` produces a single-architecture Docker manifest instead of an OCI Image Index, which AWS Lambda requires.)*
     - Pushes `<ECR_ACCOUNT>.dkr.ecr.ap-south-2.amazonaws.com/hr-assistant-lambda:<GITHUB_SHA>` and `:latest` to **Amazon ECR**.
   - **`deploy`:**
     - Checks `aws lambda get-function --function-name hr-assistant-api`.
     - On the **very first run** (before `hr-assistant-api` is created in AWS Console), it prints the pushed ECR image URI and exits cleanly so you can create the Lambda function from that ECR image.

### Step B2 — Create the Lambda Function (`hr-assistant-api`) in AWS Console (`ap-south-2`)
1. Open **AWS Console → Lambda (Region: `ap-south-2` Hyderabad) → Create an Event Function**.
2. Choose **Container image** (3rd card on the right).
3. **Function name:** `hr-assistant-api`
4. **Container image URI:** Click **Browse images** → select repository **`hr-assistant-lambda`** → pick the clean **`latest`** image (`x86_64`).
5. Leave **Container image overrides** (`ENTRYPOINT`, `CMD`, `WORKDIR`) empty (`Dockerfile.lambda` already sets `WORKDIR ${LAMBDA_TASK_ROOT}` and `CMD ["api.handler"]`).
6. Leave default execution role (creates basic CloudWatch Logs role) and click **Create Event Function**.
7. Open **`hr-assistant-api` → Configuration**:
   - **General configuration → Edit:**
     - **Memory:** `1024 MB` *(Lambda default `128 MB` is too small for LangChain/FastAPI cold start)*
     - **Timeout:** `30 sec` *(Lambda default `3 sec` will time out)*
   - **Environment variables → Edit:** Add these **9** runtime keys (no quotes, no leading spaces/tabs, and do **not** add reserved `AWS_*` keys):
     - `GROQ_API_KEY`
     - `JINA_API_KEY`
     - `QDRANT_URL`
     - `QDRANT_API_KEY`
     - `QDRANT_COLLECTION_NAME` = `hr_policy`
     - `LANGSMITH_TRACING` = `true`
     - `LANGSMITH_ENDPOINT` = `https://api.smith.langchain.com`
     - `LANGSMITH_API_KEY`
     - `LANGSMITH_PROJECT` = `sai-project`

### Step B3 — Create Amazon API Gateway (`hr-assistant-gateway`) in AWS Console (`ap-south-2`)
1. Open **AWS Console → API Gateway (`ap-south-2`) → Create API → HTTP API → Build**.
2. **Step 1 (Configure API):**
   - **API name:** `hr-assistant-gateway`
   - **IP address type:** `IPv4`
   - **Integrations → Add integration:** Change dropdown from `HTTP` to **`Lambda`** → select **`hr-assistant-api`** → **Next**.
3. **Step 2 / Develop → Routes:**
   - Create route: Method **`ANY`**, Resource path **`/{proxy+}`**.
   - Under **Integrations → Attach integrations to routes**, select **`ANY /{proxy+}`** → **Choose an existing integration** → **`hr-assistant-api`** → **Attach integration**.
   - *(This catch-all route forwards `/chat`, `/ask`, `/health`, `/docs`, and `/openapi.json` to Lambda.)*
4. **Step 3 (Stages):**
   - Keep **`$default`** with **Auto-deploy: enabled** (so changes apply immediately with no stage prefix in the URL).
5. Copy your generated **Invoke URL**, e.g.:
   `https://7y4ris94ld.execute-api.ap-south-2.amazonaws.com`

### Step B4 — How Every Subsequent Push to `development` Deploys
1. Edit code locally → commit → `git push origin development`.
2. GitHub Actions runs `test` → `evaluate` → `build-and-push` (builds new container image on GitHub runner and pushes it to **ECR: `hr-assistant-lambda`**).
3. `deploy` runs:
   ```bash
   aws lambda update-function-code \
     --function-name hr-assistant-api \
     --image-uri "$IMAGE"
   aws lambda wait function-updated \
     --function-name hr-assistant-api
   ```
4. **AWS Lambda pulls the new container image directly from ECR** (`PackageType: Image`, `CodeSize: 0`)—no EC2, no SSH, no `hr.pem`.

### Step B5 — Live Serverless URLs & Request Flow
- **Browser Chat UI:** `https://<api-id>.execute-api.ap-south-2.amazonaws.com/chat`
- **Swagger API Docs:** `https://<api-id>.execute-api.ap-south-2.amazonaws.com/docs`
- **Health Check:** `https://<api-id>.execute-api.ap-south-2.amazonaws.com/health` (`{"status":"ok"}`)
- **API Endpoint:** `POST https://<api-id>.execute-api.ap-south-2.amazonaws.com/ask` with `{"question": "..."}`

```text
Browser / Client
   │  HTTPS request (/chat or /ask)
   ▼
Amazon API Gateway (hr-assistant-gateway)
   │  Matches ANY /{proxy+} → invokes Lambda hr-assistant-api
   ▼
AWS Lambda (container pulled from ECR hr-assistant-lambda)
   │  CMD ["api.handler"] → Mangum(app) → FastAPI route
   │  Cold start: build_hr_assistant() | Warm call: ask(get_agent(), question)
   ▼
Qdrant Cloud (hr_policy) + Groq (openai/gpt-oss-20b) + Jina + LangSmith
```

---

## 6. Side-by-Side Comparison: EC2 + ECR vs. API Gateway + Lambda + ECR

| Feature | `main` (EC2 + ECR) | `development` (API Gateway + Lambda + ECR) |
|---|---|---|
| **Where image is built** | GitHub Actions runner (`ubuntu-latest`) | GitHub Actions runner (`ubuntu-latest`) |
| **Where image is stored** | Amazon ECR (`hr-assistant`) | Amazon ECR (`hr-assistant-lambda`) |
| **Who pulls & runs image** | EC2 server (via SSH `hr.pem` + `docker pull`) | AWS Lambda service (via `aws lambda update-function-code`) |
| **App UI / Protocol** | Streamlit (`app.py`, WebSockets on `:8501`) | FastAPI + Mangum (`api.py`, `/chat`, `/ask`, `/health`, `/docs`) |
| **Where `.env` lives** | `$HOME/.env` on EC2 | Lambda Configuration → Environment variables |
| **Server & Scaling** | Always-on EC2 (`m7i-flex.large`) | Serverless (scales to 0 when idle, auto-scales on traffic) |
| **Public URL** | `http://<EC2_IP>:8501` (`IP:Port`) | `https://<api-id>.execute-api.ap-south-2.amazonaws.com/chat` (HTTPS) |
| **Logs** | `docker logs` on EC2 + `logs/` | CloudWatch Logs (`/aws/lambda/hr-assistant-api`) + `/tmp/logs` |

---

## 7. Key Issues Encountered & Fixes Applied Along the Way

1. **GitHub PAT rejected `.github/workflows/*.yml`:** Added `workflow` scope to the GitHub Personal Access Token.
2. **Untracked secret files (`hr-rag_accessKeys.csv`, `hr.pem`):** Added `hr-rag_accessKeys.csv` and `*.pem` to `.gitignore` and kept them out of Git history.
3. **Portkey `401 Invalid API Key`:** Removed Portkey (`gateway.py`, `portkey-ai`, `langchain-openai`) and switched `llm.py` and `evaluation.py` to `ChatGroq` directly.
4. **Groq `429 RateLimitError` on `openai/gpt-oss-safeguard-20b` (3 RPM cap) & CI `evaluate`:** Switched `GUARD_MODEL_NAME` to `openai/gpt-oss-20b`, added `max_retries=5`, wired `EVAL_LIMIT` (`5`) and `max_concurrency=1` in `evaluation.py`, and handled `429` gracefully in `app.py` and `api.py`.
5. **Lambda Docker build failed compiling `tiktoken` (no Rust compiler):** Switched `Dockerfile.lambda` to `public.ecr.aws/lambda/python:3.12` (AL2023 modern `glibc`) with slim `requirements.lambda.txt`.
6. **Lambda `"image manifest ... media type is not supported"`:** Built with `docker buildx build --platform linux/amd64 --provenance=false --sbom=false --load`.
7. **Lambda read-only `/var/task` on `mkdir logs`:** Updated `hr_assistant/logger.py` to write to `/tmp/logs` when `AWS_LAMBDA_FUNCTION_NAME` is set.
8. **API Gateway `Not Found`:** Attached `hr-assistant-api` integration to route `ANY /{proxy+}`.
9. **API Gateway `Internal Server Error` on `/health`:** Increased Lambda Memory to `1024 MB`, Timeout to `30 sec`, and saved all 9 app environment variables in Lambda Configuration.

