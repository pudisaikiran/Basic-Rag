# 10. End-to-End CI/CD Deployment Guide (AWS ECR + IAM + EC2 + GitHub Actions)

This guide explains **every piece of the AWS + GitHub Actions deployment setup** used in this project, in the exact order you set it up and how each piece connects when you run `git push origin main`.

---

## 1. Big Picture: How Everything Connects

```text
Developer (VS Code)
   │  git push origin main
   ▼
GitHub Actions (.github/workflows/deploy.yml — name: deploy)
   ├── 1. test            ──► Runs pytest smoke test (tests/test_ask.py)
   ├── 2. evaluate        ──► Runs 5 LangSmith evaluations (evaluate.py)
   ├── 3. build-and-push  ──► Uses IAM Access Keys (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY)
   │                          to build Dockerfile & push image to Amazon ECR (ap-south-2)
   └── 4. deploy          ──► Uses SSH Private Key (EC2_SSH_KEY from hr.pem) to log into EC2,
                              writes .env, logs into ECR, pulls the new image, restarts container
                              on port 8501, and checks /_stcore/health
```

**Why each credential exists (in one sentence each):**
- **IAM Access Keys (`hr-rag_accessKeys.csv`):** Programmatic AWS username/password that lets **GitHub Actions** (and **EC2**) authenticate with AWS to push/pull Docker images in **Amazon ECR**. *(They are for AWS APIs, not for your Python RAG code.)*
- **EC2 Key Pair (`hr.pem`):** Private **SSH key** that lets **GitHub Actions** (or you) log into the EC2 Linux terminal remotely over port `22` to run `docker pull` and `docker run`.
- **`.env` (`APP_ENV_FILE`):** Your application's runtime secrets (Groq, Jina, Qdrant, LangSmith), kept out of Git and injected onto the EC2 container at runtime.

---

## 2. Step-by-Step AWS Setup (What We Created & Why)

### Step 1 — Create an Amazon ECR Repository (Docker Image Registry)
- **Service:** Amazon Elastic Container Registry (ECR) → **Private registry → Repositories**
- **Region:** `ap-south-2` (Asia Pacific – Hyderabad)
- **Repository name:** `hr-assistant`
- **URI format:** `<AWS_ACCOUNT_ID>.dkr.ecr.ap-south-2.amazonaws.com/hr-assistant`
- **What it does:** Acts as a private Docker Hub inside your AWS account. Every time the pipeline runs, it builds your app using `Dockerfile` and pushes two tags here:
  - `<commit-sha>` (exact version for that commit)
  - `latest` (most recent passing build)

### Step 2 — Launch an EC2 Instance (The Cloud Server)
- **Service:** Amazon EC2 → **Launch instances**
- **Instance details (example from setup):** Ubuntu Linux (`m7i-flex.large`, region `ap-south-2`)
- **Key pair (SSH):** Created/selected `hr` and downloaded **`hr.pem`**.
  - AWS keeps the **public half** on the EC2 instance; you keep the **private key (`hr.pem`)**.
  - Anyone with `hr.pem` (such as GitHub Actions via `EC2_SSH_KEY`) can open a remote shell on the EC2 server over SSH.
- **Security Group (Firewall rules):** Allow inbound TCP traffic on:
  - **Port `22` (SSH):** So GitHub Actions (and you) can connect and run deployment commands.
  - **Port `8501` (Custom TCP):** So users can open the Streamlit web app at `http://<EC2_PUBLIC_IP>:8501`.
- **Public IPv4:** Note the instance's public IP (e.g., `16.112.70.129`), which becomes `EC2_HOST`.

### Step 3 — Create an IAM User & Access Keys (`hr-rag`)
- **Service:** AWS IAM → **Users → Create user** (`hr-rag`)
- **Attached Permissions:**
  - `AmazonEC2ContainerRegistryFullAccess` (push/pull Docker images in ECR)
  - `AmazonEC2FullAccess` (EC2 access)
  - Custom inline policy (`hr-rag-policy`) as needed
- **Access Keys:** Under **Security credentials → Create access key**, downloaded **`hr-rag_accessKeys.csv`** containing:
  - `Access key ID` → stored in GitHub Secret `AWS_ACCESS_KEY_ID`
  - `Secret access key` → stored in GitHub Secret `AWS_SECRET_ACCESS_KEY`
- **What these keys do:**
  1. In **Job 3 (`build-and-push`)**, GitHub Actions uses these keys to log into ECR (`aws-actions/amazon-ecr-login@v2`) and push the new Docker image.
  2. In **Job 4 (`deploy`)**, GitHub Actions passes these keys into the EC2 SSH session so the EC2 server can run `aws ecr get-login-password` and `docker pull` from your private ECR repository.

> **Security Rule:** Never commit `.env`, `hr.pem`, or `hr-rag_accessKeys.csv` to Git! Always keep them out of tracked commits (and listed in `.gitignore`).

---

## 3. GitHub Repository Secrets Setup

In your GitHub repository, go to **Settings → Secrets and variables → Actions → Repository secrets** and add:

| Secret Name | What to Paste | Used By |
|---|---|---|
| `APP_ENV_FILE` | Full contents of your runtime `.env` (`GROQ_API_KEY`, `JINA_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY`, `QDRANT_COLLECTION_NAME`, `LANGSMITH_*`) | `test`, `evaluate`, and `deploy` (written to `$HOME/.env` on EC2) |
| `AWS_ACCESS_KEY_ID` | `Access key ID` from `hr-rag_accessKeys.csv` | `build-and-push` and `deploy` (ECR login) |
| `AWS_SECRET_ACCESS_KEY` | `Secret access key` from `hr-rag_accessKeys.csv` | `build-and-push` and `deploy` (ECR login) |
| `EC2_HOST` | Public IPv4 of the EC2 instance (e.g. `16.112.70.129`) | `deploy` (SSH target) |
| `EC2_USER` | Linux SSH username (`ubuntu` for Ubuntu AMI) | `deploy` (SSH user) |
| `EC2_SSH_KEY` | Entire contents of `hr.pem` (`-----BEGIN RSA PRIVATE KEY----- ... -----END RSA PRIVATE KEY-----`) | `deploy` (SSH authentication) |

*(Note: `AWS_REGION`, `ECR_REPOSITORY`, `CONTAINER_NAME`, and `APP_PORT` are configured in the `env:` block at the top of `.github/workflows/deploy.yml`.)*

---

## 4. What Happens Automatically When You `git push` to `main`

The workflow file [`.github/workflows/deploy.yml`](../.github/workflows/deploy.yml) (`name: deploy`) triggers automatically on every push to `main` (or manually from the **Actions** tab via `workflow_dispatch`).

It runs **4 gated jobs in order** (if any job fails, the pipeline stops immediately so broken code never reaches EC2):

### Job 1: `test` (Smoke Test)
- Starts an `ubuntu-latest` runner with Python `3.11`.
- Writes `.env` from `secrets.APP_ENV_FILE`.
- Installs dependencies from `requirements.txt` using `uv`.
- Runs `python -m pytest tests/ -v` (`tests/test_ask.py`), sending a real test question through the RAG pipeline (Groq + Jina + Qdrant) to verify it works end-to-end.

### Job 2: `evaluate` (Quality Gate — `needs: test`)
- Sets `EVAL_LIMIT="5"` and runs `python evaluate.py`.
- Evaluates 5 dataset examples in LangSmith for **correctness** and **groundedness** sequentially (`max_concurrency=1`).

### Job 3: `build-and-push` (Package & Upload Image — `needs: evaluate`)
- Configures AWS credentials (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `ap-south-2`).
- Logs Docker into your private Amazon ECR repository (`hr-assistant`).
- Builds the image from `Dockerfile`:
  - Base image: `python:3.11-slim`
  - Installs `requirements.txt` via `uv`
  - Copies project code and runs `streamlit run app.py --server.address=0.0.0.0` on port `8501`
- Tags and pushes `<ECR_URI>:<GITHUB_SHA>` and `<ECR_URI>:latest`.

### Job 4: `deploy` (SSH & Restart Container on EC2 — `needs: build-and-push`)
Uses `appleboy/ssh-action@v1` with `EC2_HOST`, `EC2_USER`, and `EC2_SSH_KEY` (`hr.pem`) to run the deployment script directly on your EC2 server:
1. **First-time server bootstrap:** Installs `docker.io` and AWS CLI v2 if not already installed on the EC2 instance.
2. **Write runtime secrets:** Writes `APP_ENV_FILE` to `$HOME/.env` with `chmod 600`.
3. **Pull new image from ECR:** Logs into ECR using `aws ecr get-login-password` and runs `docker pull "$IMAGE"`.
4. **Zero-fuss container restart:**
   - Stops and removes the old `hr-assistant` container (`docker stop` / `docker rm`).
   - Starts the new container with:
     ```bash
     docker run -d \
       --name hr-assistant \
       --restart unless-stopped \
       -p 8501:8501 \
       --env-file "$HOME/.env" \
       "$IMAGE"
     ```
   - Prunes old unused images (`docker image prune -f`) so disk space doesn't fill up.
5. **Health check:** Polls `http://localhost:8501/_stcore/health` for up to 60 seconds (20 attempts × 3s). Once it returns HTTP `200`, the workflow turns green and your updated app is live at `http://<EC2_HOST>:8501`.

---

## 5. Quick Recap for Presenting in Class

1. **You push code** (`git push origin main`) — no keys or `.env` are in Git.
2. **GitHub Actions tests & evaluates** the RAG chatbot first (`test` → `evaluate`).
3. **GitHub Actions packages & stores** the app as a Docker image in **Amazon ECR** using the **IAM user's Access Keys**.
4. **GitHub Actions SSHes into EC2** using the **`.pem` private key**, pulls that exact Docker image from ECR, injects `.env` at runtime, restarts the container on port `8501`, and verifies the health endpoint.

