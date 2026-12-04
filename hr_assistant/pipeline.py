"""Wires all the components together into one ready-to-use agent.

This is the single entry point that main.py (CLI) and app.py (Streamlit)
both call. Each step is handled by its own small module.
"""


import time

from hr_assistant import config
from hr_assistant.agent import create_hr_agent
from hr_assistant.aws_cache import get_cached_answer, set_cached_answer
from hr_assistant.aws_dynamodb import log_qa_interaction
from hr_assistant.aws_observability import (
    configure_cloudwatch_logging,
    emit_cloudwatch_metric,
    xray_subsegment,
)
from hr_assistant.document_loader import load_document
from hr_assistant.llm import get_llm
from hr_assistant.splitter import split_into_chunks
from hr_assistant.tools import create_search_tool
from hr_assistant.guardrails import REFUSAL_MESSAGE , check_input , check_output

from hr_assistant.vector_store import (
    build_vector_store,
    get_retriever,
    load_vector_store,
    vector_store_exists,
)

from hr_assistant.tracing import check_langsmith_tracing

from hr_assistant.logger import get_logger
logger = get_logger(__name__)
configure_cloudwatch_logging()


# data ingestion

def build_vector_store_for_document(file_path: str = config.DATA_FILE_PATH):
    """Load + split + embed the document, 
    reusing the Qdrant Cloud collection if we have one."""
    if vector_store_exists():
        print("Found an existing Qdrant Cloud collection, connecting to it (fast, no re-embedding).")
        logger.info("Qdrant Cloud collection already exists, reusing it")
        return load_vector_store()

    print("No Qdrant Cloud collection found, building one from scratch...")
    logger.info("No Qdrant Cloud collection found, building one from scratch")
    documents = load_document(file_path)
    chunks = split_into_chunks(documents)
    print(f"Loaded '{file_path}' and split it into {len(chunks)} chunks.")

    vector_store = build_vector_store(chunks)
    print("Vector store built and uploaded to Qdrant Cloud.")
    return vector_store
    
# data retreival    
    
def build_hr_assistant(file_path: str = config.DATA_FILE_PATH):
    """Build the full RAG agent, ready to answer questions."""
    logger.info("Building HR assistant...")
    if config.AWS_SECRET_NAME:
        logger.info(
            "Secrets Manager active ('%s'), loaded keys=%s",
            config.AWS_SECRET_NAME,
            config.LOADED_AWS_SECRET_KEYS,
        )
    config.check_api_keys()
    check_langsmith_tracing()

    vector_store = build_vector_store_for_document(file_path)
    retriever = get_retriever(vector_store)
    search_tool = create_search_tool(retriever)

    llm = get_llm()
    agent = create_hr_agent(llm, [search_tool])

    logger.info("HR assistant is ready to take questions")
    return agent


def _record_qa_audit(
    session_id: str | None,
    user_id: str,
    question: str,
    answer: str,
    latency_ms: float,
    blocked: bool,
) -> None:
    """Persist Q&A audit logs to DynamoDB and emit CloudWatch EMF metrics."""
    emit_cloudwatch_metric("QuestionCount", 1)
    emit_cloudwatch_metric("AnswerLatencyMs", latency_ms, unit="Milliseconds")
    if blocked:
        emit_cloudwatch_metric("BlockedRequestCount", 1)

    if session_id:
        try:
            log_qa_interaction(
                session_id=session_id,
                question=question,
                answer=answer,
                user_id=user_id,
                latency_ms=latency_ms,
                blocked=blocked,
            )
        except Exception as exc:
            logger.warning("Failed to persist Q&A audit log to DynamoDB: %s", exc)


def ask(
    agent,
    question: str,
    session_id: str | None = None,
    user_id: str = "anonymous",
) -> str:
    """Ask the agent a question and return its final answer as plain text."""
    started = time.perf_counter()
    logger.info("User question: %s", question)

    with xray_subsegment("guardrails.input"):
        input_is_safe, _ = check_input(question)
    if not input_is_safe:
        latency_ms = (time.perf_counter() - started) * 1000.0
        _record_qa_audit(session_id, user_id, question, REFUSAL_MESSAGE, latency_ms, blocked=True)
        return REFUSAL_MESSAGE

    with xray_subsegment("cache.lookup"):
        cached_answer = get_cached_answer(question)
    if cached_answer is not None:
        emit_cloudwatch_metric("CacheHitCount", 1)
        latency_ms = (time.perf_counter() - started) * 1000.0
        _record_qa_audit(session_id, user_id, question, cached_answer, latency_ms, blocked=False)
        return cached_answer
    if config.REDIS_URL:
        emit_cloudwatch_metric("CacheMissCount", 1)

    with xray_subsegment("rag.agent_invoke", annotations={"provider": config.LLM_PROVIDER}):
        response = agent.invoke({"messages": [{"role": "user", "content": question}]})
    answer = response["messages"][-1].content
    logger.info("Final answer: %s", answer)

    with xray_subsegment("guardrails.output"):
        output_is_safe, _ = check_output(answer)
    if not output_is_safe:
        latency_ms = (time.perf_counter() - started) * 1000.0
        _record_qa_audit(session_id, user_id, question, REFUSAL_MESSAGE, latency_ms, blocked=True)
        return REFUSAL_MESSAGE

    with xray_subsegment("cache.store"):
        set_cached_answer(question, answer)

    latency_ms = (time.perf_counter() - started) * 1000.0
    _record_qa_audit(session_id, user_id, question, answer, latency_ms, blocked=False)
    return answer


