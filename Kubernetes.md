# HR Policy Assistant — Kubernetes (AWS EKS) Deployment Guide

This guide explains **what we deployed on Kubernetes**, **why every piece exists**, and **how to set it up from scratch**—written in simple, step-by-step terms so you can explain it easily to juniors.

---

## 1. Big Picture in Plain English (Restaurant Analogy)

Think of our HR Chatbot like running a restaurant:

| Kubernetes / AWS Term | Simple Meaning | In Our Project (`dev` branch) |
|---|---|---|
| **Docker Image (`Dockerfile`)** | A sealed box containing our app + Python + libraries | Built from `Dockerfile` (`streamlit run app.py` on port `8501`) |
| **Amazon ECR** | Private warehouse that stores our Docker image boxes | Repository `hr-assistant-k8s` in `ap-south-2` (Hyderabad) |
| **EKS Cluster** | The Kubernetes "brain" + EC2 server(s) that run containers | `hr-assistant-cluster` (AWS EKS Auto Mode) |
| **Pod** | One running copy of our container (a waiter serving users) | `hr-assistant-xxxx` (running Streamlit on `:8501`) |
| **Deployment (`k8s/deployment.yaml`)** | The manager that makes sure **2 pods** stay healthy & running | Keeps `replicas: 2`, restarts crashed pods via `/_stcore/health` |
| **Kubernetes Secret** | Locked box holding `.env` API keys (not baked into the image) | `hr-assistant-env` (created from GitHub Secret `APP_ENV_FILE`) |
| **Service (`k8s/service.yaml`)** | The front door + receptionist giving users one stable URL | `type: LoadBalancer` (AWS NLB on port `80` → pods `:8501`) |
| **GitHub Actions (`.github/workflows/deploy-k8s.yml`)** | Automatic robot that tests, builds, pushes, and deploys on `git push` | Triggers on every push to branch **`dev`** |

---

## 2. How Everything Connects (End-to-End Flow)

```text
Developer runs: git push origin dev
        │
        ▼
GitHub Actions (.github/workflows/deploy-k8s.yml)
   ├── 1. test            ──► Runs pytest (tests/test_ask.py + tests/test_api.py)
   ├── 2. evaluate        ──► Runs 5 LangSmith quality checks (evaluate.py)
   ├── 3. build-and-push  ──► Builds Dockerfile → Pushes image to ECR (hr-assistant-k8s)
   └── 4. deploy          ──► Connects to EKS (hr-assistant-cluster)
                              ├── Syncs Secret: hr-assistant-env
                              ├── Applies Deployment: k8s/deployment.yaml (2 pods)
                              └── Applies Service: k8s/service.yaml (public NLB)

User's Browser (http://<NLB-DNS-NAME>)
        │  HTTP port 80
        ▼
AWS Network Load Balancer (Internet-facing)
        │  forwards to port 8501
        ▼
EKS Worker Node (EC2 instance managed by EKS Auto Mode)
   ├── Pod 1 (hr-assistant) ──► Qdrant Cloud + Groq + Jina + LangSmith
   └── Pod 2 (hr-assistant) ──► Qdrant Cloud + Groq + Jina + LangSmith
```

---

## 3. Files Used for Kubernetes (`dev` Branch)

We only added **3** files for Kubernetes (all your Python RAG code in `hr_assistant/` and `app.py` stayed the same):

1. **[`k8s/deployment.yaml`](k8s/deployment.yaml) — *What to run***
   - Tells Kubernetes to run **2 pods** (`replicas: 2`) of our ECR image.
   - Injects API keys from Secret `hr-assistant-env` (`envFrom -> secretRef`).
   - Checks `http://localhost:8501/_stcore/health` (`readinessProbe` and `livenessProbe`) so traffic only goes to healthy pods, and crashed pods auto-restart.
   - Sets CPU/RAM requests & limits (`512Mi` requested, `1Gi` max).

2. **[`k8s/service.yaml`](k8s/service.yaml) — *How users reach it***
   - Pod IPs change every time a pod restarts.
   - `Service` (`type: LoadBalancer`) with annotation `service.beta.kubernetes.io/aws-load-balancer-scheme: "internet-facing"` tells AWS EKS Auto Mode to create a **public AWS Network Load Balancer** listening on port **`80`** and forwarding traffic to **`8501`** on our pods.

3. **[`.github/workflows/deploy-k8s.yml`](.github/workflows/deploy-k8s.yml) — *Automatic CI/CD pipeline***
   - Triggers on `push` to **`dev`** (or manual `workflow_dispatch`).
   - Runs `test` → `evaluate` → `build-and-push` → `deploy`.
   - Uses `aws eks update-kubeconfig` + `kubectl apply` to roll out new pods with zero manual SSH.

---

## 4. Step-by-Step Setup (How We Built It from Scratch)

### Step 1: Create the EKS Cluster (`ap-south-2` Hyderabad)
1. Go to **AWS Console → Amazon EKS → Create EKS cluster**.
2. **Name:** `hr-assistant-cluster` *(must match `EKS_CLUSTER_NAME` in `deploy-k8s.yml`)*.
3. **Cluster IAM role & Node IAM role:** Click **Create new role** next to each and select them (`AmazonEKSAutoClusterRole` / `AmazonEKSAutoNodeRole` in EKS Auto Mode).
4. Keep **Endpoint access** public (so GitHub Actions can reach the Kubernetes API) and click **Create** (~10–15 minutes until Status = `Active`).

> **Why EKS Auto Mode is nice for learning:** AWS automatically provisions the EC2 worker node(s) and the Network Load Balancer whenever you deploy—you don't have to install load balancer controllers or manage node groups manually.

### Step 2: Give Your CI/CD IAM User (`hr-rag`) Permission to Deploy to EKS
GitHub Actions logs in as IAM user **`hr-rag`** (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` in GitHub Secrets). It needs **two** permissions:
1. **IAM Inline Policy on `hr-rag`** (lets `aws eks update-kubeconfig` read cluster info):
   - **IAM → Users → `hr-rag` → Add permissions → Create inline policy (JSON):**
     ```json
     {
       "Version": "2012-10-17",
       "Statement": [
         {
           "Sid": "AllowEKSDescribe",
           "Effect": "Allow",
           "Action": ["eks:DescribeCluster", "eks:ListClusters"],
           "Resource": "*"
         }
       ]
     }
     ```
2. **EKS Access Entry on `hr-assistant-cluster`** (lets `kubectl apply` create secrets/pods/services):
   - **EKS → `hr-assistant-cluster` → Access → IAM access entries → Create**:
     - **IAM principal:** `arn:aws:iam::<ACCOUNT_ID>:user/hr-rag`
     - **Access policy:** **`AmazonEKSClusterAdminPolicy`** (Scope: **`Cluster`**)

### Step 3: GitHub Secrets (Same Secrets Already Used!)
In **GitHub → Settings → Secrets and variables → Actions**, ensure these 3 secrets exist:
- `APP_ENV_FILE` (your `.env` keys: Groq, Jina, Qdrant, LangSmith)
- `AWS_ACCESS_KEY_ID`
- `AWS_SECRET_ACCESS_KEY`

*(No EC2 IP, no `hr.pem` SSH key needed!)*

### Step 4: Push to `dev` and Deploy
```powershell
git push -u origin dev
```
1. GitHub Actions runs `test` → `evaluate` → builds & pushes image to **ECR (`hr-assistant-k8s`)** → applies `hr-assistant-env`, `k8s/deployment.yaml`, and `k8s/service.yaml` to **`hr-assistant-cluster`**.
2. Once `deploy` turns green (~1 min), get the public Load Balancer URL from:
   - **EKS → `hr-assistant-cluster` → Resources → Service and networking → Services → `hr-assistant`** → copy **Load balancer URL**.
3. Open **`http://<LOAD-BALANCER-DNS>`** in your browser *(use `http://`, not `https://`)*.

---

## 5. Where to Check Everything Running in AWS Console

- **Running Pods (Containers) & Logs:**
  **EKS → `hr-assistant-cluster` → Resources → Workloads → Pods** (you'll see 2 `Running` pods; click either pod → **Logs**).
- **Deployment Status:**
  **EKS → `hr-assistant-cluster` → Resources → Workloads → Deployments → `hr-assistant`** (`2/2` ready).
- **Service & Endpoints:**
  **EKS → `hr-assistant-cluster` → Resources → Service and networking → Services → `hr-assistant`**.
- **Secrets:**
  **EKS → `hr-assistant-cluster` → Resources → Config and secrets → Secrets → `hr-assistant-env`**.
- **Worker Node & Load Balancer:**
  - **EKS → `hr-assistant-cluster` → Compute** (and **EC2 → Instances**) shows the EC2 node running your pods.
  - **EC2 → Load Balancers** shows the active **Internet-facing Network Load Balancer**.

### Checking from Terminal (`AWS CloudShell`)
```bash
aws eks update-kubeconfig --region ap-south-2 --name hr-assistant-cluster
kubectl get nodes
kubectl get pods -o wide
kubectl get svc hr-assistant
kubectl logs -l app=hr-assistant --tail=50
```

---

## 6. How Our 3 Deployments Compare (Quick Cheat Sheet for Juniors)

| Branch | Architecture | How It Runs | Best For |
|---|---|---|---|
| `main` | **EC2 + ECR** | 1 Docker container on 1 EC2 VM (`IP:8501`) | Simple single-server hosting |
| `development` | **API Gateway + Lambda + ECR** | Serverless FastAPI (`api.py`) scaling to 0 when idle | Stateless APIs, pay-per-request, no server management |
| `dev` | **EKS (Kubernetes) + ECR + NLB** | Multiple self-healing pods behind an AWS Load Balancer | Scalable production apps, rolling zero-downtime updates, multi-pod high availability |

---

## 7. Cost-Saving Cleanup Reminder
EKS control plane (~$0.10/hour) + EC2 worker nodes + NLB charge while running. When you finish practicing or presenting:
1. Go to **AWS Console → EKS → Clusters → `hr-assistant-cluster` → Delete** (this also cleans up the Auto Mode EC2 node and Load Balancer).
2. Confirm under **EC2 → Load Balancers** and **EC2 → Instances** that EKS resources are gone.
