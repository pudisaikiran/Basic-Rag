"""FastAPI + Mangum serverless API entrypoint for AWS Lambda.

Local run:   uvicorn api:app --reload
Lambda CMD:  api.handler
"""

from fastapi import FastAPI, HTTPException
import groq
from mangum import Mangum
from pydantic import BaseModel, Field

from hr_assistant.logger import get_logger
from hr_assistant.pipeline import ask, build_hr_assistant

logger = get_logger(__name__)

app = FastAPI(title="HR Policy Assistant API")

_agent = None


def get_agent():
    """Lazily build and cache the RAG agent across warm Lambda invocations."""
    global _agent
    if _agent is None:
        _agent = build_hr_assistant()
    return _agent


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1)


class AskResponse(BaseModel):
    answer: str


@app.get("/health")
def health():
    """Health check endpoint for API Gateway."""
    return {"status": "ok"}


@app.post("/ask", response_model=AskResponse)
def ask_endpoint(payload: AskRequest):
    """Answer an HR policy question through the RAG pipeline and guardrails."""
    question = payload.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question must not be empty.")

    logger.info("=== API run: new question received ===")
    try:
        answer = ask(get_agent(), question)
    except groq.RateLimitError:
        logger.warning("Groq rate limit reached while answering API request")
        raise HTTPException(
            status_code=429,
            detail="Rate limit reached — please wait a few seconds and try again.",
        )
    return AskResponse(answer=answer)


# AWS Lambda entrypoint
handler = Mangum(app)

