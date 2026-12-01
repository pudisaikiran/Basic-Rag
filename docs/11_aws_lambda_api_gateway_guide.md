# 11. Serverless CI/CD Deployment Guide (API Gateway + AWS Lambda + ECR + GitHub Actions)

This guide explains how to deploy the **HR Policy Assistant** using **Amazon API Gateway + AWS Lambda (Container Image from ECR) + GitHub Actions**—replacing the always-on EC2 server and SSH (`hr.pem`) setup from [Guide 10](10_aws_ecr_ec2_github_actions_guide.md).

---

## 1. Architecture Overview

```text
Developer (VS Code)
   │  git push origin main
   ▼
GitHub Actions
   ├── 1. test            ──► pytest tests/test_ask.py
   ├── 2. evaluate        ──► python evaluate.py (5 LangSmith examples)
   ├── 3. build-and-push  ──► Build Lambda container image → Push to Amazon ECR (ap-south-2)
   └── 4. deploy-lambda   ──► aws lambda update-function-code --image-uri <ECR_IMAGE>
                              aws lambda wait function-updated
                                        │
                                        ▼
Client / Frontend ──HTTPS──► Amazon API Gateway (HTTP API)
                                 │  POST /ask | GET /health
                                 ▼
                             AWS Lambda (Container from ECR)
                                 • Cold start: build_hr_assistant()
                                 • Warm calls: ask(agent, question)
                                 • Talks to Qdrant Cloud, Groq, Jina, LangSmith
```

### Why the Entry Point Changes (Streamlit → FastAPI + Mangum)
- **EC2** runs a long-lived `streamlit run app.py` server with persistent WebSockets (`/_stcore/stream`).
- **AWS Lambda** is stateless and event-driven (runs per HTTP request and scales to zero when idle), so Streamlit cannot run natively inside Lambda.
- Instead, we wrap `build_hr_assistant()` and `ask(agent, question)` from `hr_assistant/pipeline.py` in a small **FastAPI** API with **Mangum** (an ASGI-to-Lambda adapter), package it as a **Lambda container image** in ECR, and expose it over HTTPS via **API Gateway**.
- *(Optional)* Your Streamlit UI (`app.py`) or any frontend can then simply send `POST` requests to the API Gateway URL.

---

## 2. Code Additions Required for Lambda (Overview)

To switch the app from a Streamlit container to a Lambda container, you add three small pieces:

### A. Dependencies (`requirements.txt`)
Add:
```text
fastapi
mangum
```

### B. Serverless API Handler (`api.py`)
```python
from fastapi import FastAPI, HTTPException
from mangum import Mangum
from pydantic import BaseModel
import groq

from hr_assistant.pipeline import ask, build_hr_assistant

app = FastAPI(title="HR Policy Assistant API")

# Lazy-initialized once per Lambda execution environment (reused across warm calls)
_agent = None


def get_agent():
    global _agent
    if _agent is None:
        _agent = build_hr_assistant()
    return _agent


class AskRequest(BaseModel):
    question: str


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/ask")
def ask_endpoint(payload: AskRequest):
    try:
        answer = ask(get_agent(), payload.question)
        return {"answer": answer}
    except groq.RateLimitError:
        raise HTTPException(status_code=429, detail="Rate limit reached, retry shortly.")


# AWS Lambda entrypoint
handler = Mangum(app)
```

### C. Lambda Container Dockerfile (`Dockerfile.lambda`)
AWS Lambda supports container images up to **10 GB** from Amazon ECR using the AWS Lambda Python base image:
```dockerfile
FROM public.ecr.aws/lambda/python:3.11

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR ${LAMBDA_TASK_ROOT}

COPY requirements.txt .
RUN uv pip install --system --no-cache -r requirements.txt

COPY hr_assistant/ ./hr_assistant/
COPY data/ ./data/
COPY api.py .

# Module.function entrypoint inside ${LAMBDA_TASK_ROOT}
CMD ["api.handler"]
```

> **Architecture note:** Build on `x86_64` (standard GitHub `ubuntu-latest` runner) and select **`x86_64`** when creating the Lambda function so the container architecture matches.

---

## 3. Step-by-Step AWS Console Setup (`ap-south-2`)

### Step 1 — Create (or Reuse) an Amazon ECR Repository
1. Go to **AWS Console → Amazon ECR → Private registry → Repositories → Create repository**.
2. Region: `ap-south-2` (Asia Pacific – Hyderabad).
3. Repository name: `hr-assistant-lambda` *(or reuse `hr-assistant`)*.
4. **Important:** AWS Lambda requires at least **one container image already pushed to ECR** before you can create a Container-image Lambda function. Push an initial image first (from local Docker or your `build-and-push` workflow step).

### Step 2 — Create an IAM Execution Role for Lambda
Lambda itself needs permission to write logs to CloudWatch:
1. Go to **IAM → Roles → Create role**.
2. Trusted entity type: **AWS service** → Use case: **Lambda** → Next.
3. Attach policy: **`AWSLambdaBasicExecutionRole`**.
4. Role name: `hr-assistant-lambda-role` → Create role.

### Step 3 — Grant Your CI/CD IAM User (`hr-rag`) Lambda Deploy Permissions
In **IAM → Users → `hr-rag` → Permissions**:
- Keep **`AmazonEC2ContainerRegistryFullAccess`** (to push images to ECR).
- You no longer need `AmazonEC2FullAccess` for deployment; instead attach Lambda deployment permissions (e.g., `AWSLambda_FullAccess` or a scoped inline policy with `lambda:UpdateFunctionCode`, `lambda:UpdateFunctionConfiguration`, `lambda:GetFunction`, `lambda:PublishVersion`).
- Your existing `hr-rag_accessKeys.csv` (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`) stays in GitHub Secrets.

### Step 4 — Create the AWS Lambda Function (from ECR Image)
1. Go to **AWS Console → Lambda → Functions → Create function**.
2. Choose **Container image**.
3. **Function name:** `hr-assistant-api`
4. **Container image URI:** Click **Browse images** → select `hr-assistant-lambda` and the pushed tag (e.g. `latest`).
5. **Architecture:** `x86_64` (must match the Docker build machine).
6. **Execution role:** Choose **Use an existing role** → `hr-assistant-lambda-role`.
7. Click **Create function**.
8. Configure runtime settings on the new function:
   - **Configuration → General configuration → Edit:**
     - **Memory:** `1024 MB` (gives faster cold starts and CPU)
     - **Timeout:** `30 sec` (matches API Gateway's max timeout)
   - **Configuration → Environment variables → Edit:**
     Add your runtime app keys (no quotes):
     - `GROQ_API_KEY`
     - `JINA_API_KEY`
     - `QDRANT_URL`
     - `QDRANT_API_KEY`
     - `QDRANT_COLLECTION_NAME=hr_policy`
     - `LANGSMITH_TRACING=true`
     - `LANGSMITH_ENDPOINT=https://api.smith.langchain.com`
     - `LANGSMITH_API_KEY`
     - `LANGSMITH_PROJECT=sai-project`

### Step 5 — Expose the Lambda Function via Amazon API Gateway
1. Go to **AWS Console → API Gateway → Create API**.
2. Choose **HTTP API** → **Build** *(simpler, faster, and cheaper than REST API)*.
3. **Integrations → Add integration:**
   - Integration type: **Lambda**
   - Lambda function: `hr-assistant-api`
   - API name: `hr-assistant-gateway` → Next.
4. **Configure routes:**
   - Route 1: Method `GET`, Resource path `/health` → Integration target `hr-assistant-api`
   - Route 2: Method `POST`, Resource path `/ask` → Integration target `hr-assistant-api`
   *(Or use `ANY /{proxy+}` to forward all FastAPI routes automatically.)*
5. **Configure stages:** Keep `$default` with **Auto-deploy** enabled → Next → **Create**.
6. Copy the **Invoke URL**, e.g.:
   ```text
   https://<api-id>.execute-api.ap-south-2.amazonaws.com
   ```

---

## 4. GitHub Secrets & CI/CD Workflow Changes

### Secrets Needed (Simpler than EC2!)
Under **GitHub → Settings → Secrets and variables → Actions**:
- Keep: `APP_ENV_FILE` (for `test` & `evaluate`), `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`
- **No longer needed:** `EC2_HOST`, `EC2_USER`, `EC2_SSH_KEY` (`hr.pem`)
- Optional: `API_GATEWAY_URL` (for automated post-deploy health check)

### Updated `build-and-push` and `deploy` Jobs (`.github/workflows/deploy.yml`)
1. **`test`** and **`evaluate`** stay identical (`pytest tests/ -v` → `EVAL_LIMIT=5 python evaluate.py`).
2. **`build-and-push`** builds `Dockerfile.lambda` and pushes `$REGISTRY/$ECR_REPOSITORY:$GITHUB_SHA` to ECR.
3. **`deploy`** replaces `appleboy/ssh-action` with two AWS CLI commands:
   ```yaml
   deploy:
     needs: build-and-push
     runs-on: ubuntu-latest
     steps:
       - name: Configure AWS credentials
         uses: aws-actions/configure-aws-credentials@v6
         with:
           aws-access-key-id: ${{ secrets.AWS_ACCESS_KEY_ID }}
           aws-secret-access-key: ${{ secrets.AWS_SECRET_ACCESS_KEY }}
           aws-region: ${{ env.AWS_REGION }}

       - name: Update Lambda container image
         env:
           IMAGE: ${{ needs.build-and-push.outputs.image }}
           LAMBDA_FUNCTION_NAME: hr-assistant-api
         run: |
           aws lambda update-function-code \
             --function-name "$LAMBDA_FUNCTION_NAME" \
             --image-uri "$IMAGE"

           aws lambda wait function-updated \
             --function-name "$LAMBDA_FUNCTION_NAME"
   ```

---

## 5. Testing the Deployed Serverless API

### Health check
```bash
curl https://<api-id>.execute-api.ap-south-2.amazonaws.com/health
# {"status":"ok"}
```

### Ask an HR question
```bash
curl -X POST https://<api-id>.execute-api.ap-south-2.amazonaws.com/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "How many paid annual leave days do I get?"}'
```

In PowerShell:
```powershell
Invoke-RestMethod -Method Post `
  -Uri "https://<api-id>.execute-api.ap-south-2.amazonaws.com/ask" `
  -ContentType "application/json" `
  -Body '{"question": "How many paid annual leave days do I get?"}'
```

---

## 6. Class Recap: EC2 + ECR vs. API Gateway + Lambda (ECR)

| Topic | EC2 + ECR (Guide 10) | API Gateway + Lambda + ECR (This Guide) |
|---|---|---|
| **Server management** | You manage the EC2 OS, Docker, ports `22`/`8501`, and `hr.pem` | AWS manages everything—no EC2, no SSH, no `hr.pem` |
| **Billing** | Pays 24/7 while EC2 is running | Pay-per-request (scales to zero when idle) |
| **Best suited for** | Full Streamlit UI (`app.py`), WebSockets, long-running jobs | Stateless HTTP APIs (`POST /ask`), event-driven workloads |
| **Cold start** | None (container stays running) | First idle request initializes `build_hr_assistant()` (~few seconds) |
| **Request timeout** | Unlimited (controlled by app) | API Gateway HTTP API limit (~30 seconds) |

