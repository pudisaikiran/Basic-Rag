"""FastAPI + Mangum serverless API entrypoint for AWS Lambda.

Local run:   uvicorn api:app --reload
Lambda CMD:  api.handler
"""

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse
import groq
from mangum import Mangum
from pydantic import BaseModel, Field

from hr_assistant.aws_auth import get_current_user
from hr_assistant.aws_cache import check_rate_limit
from hr_assistant.aws_dynamodb import get_session_history
from hr_assistant.aws_observability import configure_xray, emit_cloudwatch_metric
from hr_assistant.logger import get_logger
from hr_assistant.pipeline import ask, build_hr_assistant

logger = get_logger(__name__)

app = FastAPI(title="HR Policy Assistant API")
configure_xray(app)

_agent = None


def get_agent():
    """Lazily build and cache the RAG agent across warm Lambda invocations."""
    global _agent
    if _agent is None:
        _agent = build_hr_assistant()
    return _agent


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1)
    session_id: str | None = None


class AskResponse(BaseModel):
    answer: str


CHAT_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>HR Policy Assistant</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #f5f7fb; margin: 0; color: #1f2937; }
    .wrap { max-width: 760px; margin: 24px auto; padding: 0 16px; }
    .card { background: #fff; border-radius: 12px; box-shadow: 0 2px 10px rgba(0,0,0,.06); overflow: hidden; display: flex; flex-direction: column; height: 86vh; }
    .head { padding: 16px 20px; border-bottom: 1px solid #e5e7eb; }
    .head h1 { margin: 0; font-size: 20px; }
    .head p { margin: 4px 0 0; font-size: 13px; color: #6b7280; }
    .msgs { flex: 1; overflow-y: auto; padding: 16px 20px; display: flex; flex-direction: column; gap: 12px; }
    .msg { max-width: 82%; padding: 10px 14px; border-radius: 10px; line-height: 1.45; white-space: pre-wrap; font-size: 14px; }
    .user { align-self: flex-end; background: #2563eb; color: #fff; }
    .bot { align-self: flex-start; background: #f3f4f6; color: #111827; }
    .err { align-self: flex-start; background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; }
    form { display: flex; gap: 8px; padding: 12px 16px; border-top: 1px solid #e5e7eb; background: #fff; }
    input { flex: 1; padding: 10px 12px; border: 1px solid #d1d5db; border-radius: 8px; font-size: 14px; }
    button { padding: 10px 18px; border: 0; border-radius: 8px; background: #2563eb; color: #fff; font-weight: 600; cursor: pointer; }
    button:disabled { opacity: .6; cursor: not-allowed; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="head">
        <h1>HR Policy Assistant</h1>
        <p>Serverless API Gateway + AWS Lambda</p>
      </div>
      <div id="msgs" class="msgs"></div>
      <form id="form">
        <input id="q" type="text" placeholder="Ask a question about HR policy..." autocomplete="off" required />
        <button id="btn" type="submit">Send</button>
      </form>
    </div>
  </div>
  <script>
    const msgs = document.getElementById("msgs");
    const form = document.getElementById("form");
    const input = document.getElementById("q");
    const btn = document.getElementById("btn");

    function addMsg(text, cls) {
      const div = document.createElement("div");
      div.className = "msg " + cls;
      div.textContent = text;
      msgs.appendChild(div);
      msgs.scrollTop = msgs.scrollHeight;
      return div;
    }

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const question = input.value.trim();
      if (!question) return;
      input.value = "";
      addMsg(question, "user");
      const thinking = addMsg("Thinking...", "bot");
      btn.disabled = true;
      try {
        const res = await fetch("/ask", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question }),
        });
        const data = await res.json();
        if (!res.ok) {
          thinking.className = "msg err";
          thinking.textContent = data.detail || ("Error " + res.status);
        } else {
          thinking.textContent = data.answer;
        }
      } catch (err) {
        thinking.className = "msg err";
        thinking.textContent = "Request failed: " + err.message;
      } finally {
        btn.disabled = false;
        input.focus();
      }
    });
  </script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.get("/chat", response_class=HTMLResponse, include_in_schema=False)
def chat_ui():
    """Serve a lightweight browser chat UI backed by POST /ask."""
    return HTMLResponse(content=CHAT_HTML)


@app.get("/health")
def health():
    """Health check endpoint for API Gateway."""
    return {"status": "ok"}


@app.post("/ask", response_model=AskResponse)
def ask_endpoint(payload: AskRequest, user: dict = Depends(get_current_user)):
    """Answer an HR policy question through the RAG pipeline and guardrails."""
    question = payload.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question must not be empty.")

    if not check_rate_limit(user.get("sub", "anonymous")):
        emit_cloudwatch_metric("ErrorCount", 1)
        raise HTTPException(
            status_code=429,
            detail="Too many requests — please wait a minute and try again.",
        )

    logger.info("=== API run: new question received ===")
    try:
        if payload.session_id or user.get("auth_enabled"):
            answer = ask(
                get_agent(),
                question,
                session_id=payload.session_id or "default",
                user_id=user.get("sub", "anonymous"),
            )
        else:
            answer = ask(get_agent(), question)
    except groq.RateLimitError:
        emit_cloudwatch_metric("ErrorCount", 1)
        logger.warning("Groq rate limit reached while answering API request")
        raise HTTPException(
            status_code=429,
            detail="Rate limit reached — please wait a few seconds and try again.",
        )
    return AskResponse(answer=answer)


@app.get("/history/{session_id}")
def history_endpoint(session_id: str, limit: int = 50, user: dict = Depends(get_current_user)):
    """Return persisted Q&A audit logs for a chat session from Amazon DynamoDB."""
    items = get_session_history(session_id=session_id, limit=limit)
    return {"session_id": session_id, "user_id": user.get("sub", "anonymous"), "items": items}


# AWS Lambda entrypoint
handler = Mangum(app)

