# Step-by-Step Serverless Deployment Playbook (GitHub Actions → ECR → AWS Lambda → API Gateway)

Use this guide to explain or repeat the **complete end-to-end serverless deployment** of the **HR Policy Assistant** from scratch (`development` branch, AWS region `ap-south-2` Hyderabad).

---

## Architecture at a Glance

```text
1. Developer pushes code (git push origin development)
        │
        ▼
2. GitHub Actions (.github/workflows/deploy-lambda.yml)
   ├── test            ──► pytest tests/ -v
   ├── evaluate        ──► EVAL_LIMIT=5 python evaluate.py (LangSmith)
   ├── build-and-push  ──► Builds Dockerfile.lambda → Pushes image to Amazon ECR (hr-assistant-lambda)
   └── deploy          ──► aws lambda update-function-code --function-name hr-assistant-api
                                │
                                ▼
3. Amazon ECR (stores the Docker container image)
                                │ (Lambda pulls image)
                                ▼
4. AWS Lambda: hr-assistant-api (runs api.handler via Mangum + FastAPI)
                                ▲
                                │ (forwards HTTPS requests via ANY /{proxy+})
5. Amazon API Gateway: hr-assistant-gateway-live (public HTTPS URL: /chat, /ask, /health, /docs)
```

---

## Phase 1: Code & Container Files (`development` Branch)

| File | What It Does |
|---|---|
| `api.py` | FastAPI + `Mangum(app)` entrypoint (`handler = Mangum(app)`). Serves the browser Chat UI (`GET /` and `GET /chat`), health check (`GET /health`), Q&A API (`POST /ask`), and Swagger docs (`GET /docs`). Caches `build_hr_assistant()` across warm Lambda invocations. |
| `requirements.lambda.txt` | Slim runtime dependencies for Lambda (`python-dotenv`, `langchain`, `langchain-core`, `langchain-community`, `langchain-groq`, `langchain-text-splitters`, `langchain-qdrant`, `qdrant-client`, `fastapi`, `mangum`). Excludes `streamlit`, `openevals`/`tiktoken`, `jupyter`, and `pytest`. |
| `Dockerfile.lambda` | Uses `public.ecr.aws/lambda/python:3.12` (Amazon Linux 2023), installs `requirements.lambda.txt` with `uv`, copies `hr_assistant/`, `data/`, and `api.py` into `${LAMBDA_TASK_ROOT}`, and sets `CMD ["api.handler"]`. |
| `hr_assistant/logger.py` | Writes file logs to `/tmp/logs` when `AWS_LAMBDA_FUNCTION_NAME` is set (Lambda's `/var/task` directory is read-only) while streaming to CloudWatch Logs. |
| `.github/workflows/deploy-lambda.yml` | Automated CI/CD pipeline triggered on `push` to `development` (and manual `workflow_dispatch`). |

---

## Phase 2: One-Time IAM & GitHub Secrets Setup

### 1. Create IAM User & Access Keys (AWS Console)
1. Go to **AWS Console → IAM → Users → Create user** → name it **`hr-rag`**.
2. Attach these managed policies directly:
   - **`AmazonEC2ContainerRegistryFullAccess`** (create ECR repo + push/pull Docker images)
   - **`AWSLambda_FullAccess`** (let GitHub Actions inspect and update the Lambda function)
3. Go to **`hr-rag` → Security credentials → Create access key** and download the CSV (`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`).

### 2. Add GitHub Repository Secrets
In **GitHub Repo → Settings → Secrets and variables → Actions → Repository secrets**, add:

| Secret Name | Value | Used By |
|---|---|---|
| `APP_ENV_FILE` | Runtime app environment variables (`GROQ_API_KEY`, `JINA_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_COLLECTION_NAME`, `LANGSMITH_*`) | `test` and `evaluate` jobs |
| `AWS_ACCESS_KEY_ID` | Access key ID from IAM user `hr-rag` | `build-and-push` and `deploy` jobs |
| `AWS_SECRET_ACCESS_KEY` | Secret access key from IAM user `hr-rag` | `build-and-push` and `deploy` jobs |

> **Important rules:**
> - Never commit `.env`, `*.pem`, or `*_accessKeys.csv` (keep them in `.gitignore`).
> - When pushing commits that edit `.github/workflows/*.yml`, your GitHub Personal Access Token must have the **`workflow`** scope.

---

## Phase 3: Push Code to Build & Store the Image in Amazon ECR

*(AWS Lambda requires a container image to already exist in ECR before you can create a container-based Lambda function.)*

1. Push the `development` branch:
   ```powershell
   git push -u origin development
   ```
2. Open **GitHub → Actions → `deploy-lambda`** and wait for:
   - **`test`** → runs `python -m pytest tests/ -v`
   - **`evaluate`** → runs `EVAL_LIMIT=5 python evaluate.py`
   - **`build-and-push`** →
     - Creates ECR repository **`hr-assistant-lambda`** in `ap-south-2` if it doesn't exist yet
     - Builds `Dockerfile.lambda` with:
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
       *(`--provenance=false --sbom=false --load` ensures a single-architecture Docker manifest without OCI Index/attestation layers, which AWS Lambda requires.)*
     - Pushes the image to **Amazon ECR** (`hr-assistant-lambda:latest` and `:<sha>`).
   - **`deploy`** → on the very first run (before Lambda exists), prints the pushed ECR image URI cleanly so you can proceed to Phase 4.

---

## Phase 4: Create the AWS Lambda Function (`hr-assistant-api`)

**Order matters:** Always create **ECR Image → Lambda Function → API Gateway** (because Lambda needs the ECR image, and API Gateway needs the Lambda function).

1. Go to **AWS Console → Lambda** (confirm region at top-right is **`ap-south-2` Hyderabad**).
2. Click **Create Event Function** → choose the **3rd card on the right: `Container image`**.
3. Fill in:
   - **Function name:** `hr-assistant-api` *(must match `LAMBDA_FUNCTION_NAME` in `.github/workflows/deploy-lambda.yml`)*
   - **Container image URI:** Click **Browse images** → select **`hr-assistant-lambda`** → pick the newest **`latest`** image.
   - **Container image overrides:** leave empty (`Dockerfile.lambda` already sets `WORKDIR` and `CMD ["api.handler"]`).
   - **Additional settings → Architecture:** `x86_64`.
   - **Permissions:** keep the default basic CloudWatch Logs execution role.
4. Click **Create Event Function**.
5. Once created, open the **`Configuration`** tab on `hr-assistant-api`:
   - **General configuration → Edit:**
     - **Memory:** `1024 MB` *(default `128 MB` is too small for LangChain cold start)*
     - **Timeout:** `30 sec` *(default `3 secs` will time out)*
     - Click **Save**.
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
     - Click **Save**.

---

## Phase 5: Create Amazon API Gateway (`hr-assistant-gateway-live`)

1. Go to **AWS Console → API Gateway (`ap-south-2`) → Create API → HTTP API → Build**.
2. **Step 1 — Configure API:**
   - **API name:** `hr-assistant-gateway-live`
   - **IP address type:** `IPv4`
   - **Integrations → Add integration:** select **`Lambda`** → select **`hr-assistant-api`** → click **Next**.
3. **Step 2 — Configure routes:**
   - **Method:** **`ANY`** *(allows `GET`, `POST`, etc. so FastAPI handles method validation)*
   - **Resource path:** **`/{proxy+}`** *(must include the leading `/`; wildcard forwards `/chat`, `/ask`, `/health`, `/docs`, etc. to FastAPI)*
   - **Integration target:** **`hr-assistant-api`** → click **Next**.
4. **Step 3 — Define stages:**
   - Keep **`$default`** with **Auto-deploy: enabled** → click **Next**.
5. **Step 4 — Review and create:**
   - Verify `ANY /{proxy+} → hr-assistant-api (Lambda)` is listed → click **Create**.

> **If `ANY /{proxy+}` shows no integration attached after creation:**
> Go to **Develop → Integrations → Attach integrations to routes**, select **`ANY`**, click **Create and attach an integration** → **Integration type:** `Lambda function` → **Lambda function:** `hr-assistant-api` (with **Invoke permissions** enabled) → **Create**.

---

## Phase 6: Test the Live Serverless Application

Copy your **Invoke URL** from API Gateway (`https://<api-id>.execute-api.ap-south-2.amazonaws.com`):

- **Chat UI (Browser):** `https://<api-id>.execute-api.ap-south-2.amazonaws.com` (or `/chat`)
- **Health Check:** `https://<api-id>.execute-api.ap-south-2.amazonaws.com/health` → `{"status":"ok"}`
- **Swagger UI:** `https://<api-id>.execute-api.ap-south-2.amazonaws.com/docs`
- **PowerShell API call:**
  ```powershell
  Invoke-RestMethod -Method Post `
    -Uri "https://<api-id>.execute-api.ap-south-2.amazonaws.com/ask" `
    -ContentType "application/json" `
    -Body '{"question": "What is the leave policy?"}'
  ```
- **Logs:** **AWS Console → CloudWatch → Log groups → `/aws/lambda/hr-assistant-api`**.

---

## Phase 7: How Future Updates Deploy Automatically

You never need to repeat Phases 4 or 5 again:
1. Edit your code and run `git push origin development`.
2. GitHub Actions runs `test` → `evaluate` → builds & pushes a new image to **ECR (`hr-assistant-lambda`)**.
3. The `deploy` job runs `aws lambda update-function-code --function-name hr-assistant-api --image-uri "$IMAGE"` and waits until active.
4. **API Gateway** already points to `hr-assistant-api`, so your public HTTPS URL immediately serves the new deployment.

---

## Quick Troubleshooting Reference

| Issue | Cause | Fix |
|---|---|---|
| Lambda rejects ECR image (`manifest media type ... not supported`) | OCI Image Index / attestation layers pushed by Docker Buildx | Build with `--provenance=false --sbom=false --load` in `deploy-lambda.yml` |
| `tiktoken` build fails (`can't find Rust compiler`) | AL2 (`python:3.11`) older `glibc` + unused `openevals` in container | Use `public.ecr.aws/lambda/python:3.12` + slim `requirements.lambda.txt` |
| `{"message":"Not Found"}` from API Gateway | Missing `ANY /{proxy+}` route or unattached integration | Add/attach `ANY /{proxy+}` → `hr-assistant-api` |
| `{"message":"Internal Server Error"}` | Default `128 MB` / `3s` timeout, missing env vars, or deleted/recreated Lambda missing invoke permission | Set `1024 MB` / `30s`, add all 9 env vars, and re-attach/create integration with Invoke permissions |
| Route path error (`Format should be ...` or `path is empty`) | Typed `{proxy+}` without leading `/` | Always write **`/{proxy+}`** |

