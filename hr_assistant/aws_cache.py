"""Amazon ElastiCache (Redis) Q&A response caching, invalidation, and rate limiting."""

import hashlib
import time

import boto3

from hr_assistant import config
from hr_assistant.logger import get_logger

logger = get_logger(__name__)

_VERSION_KEY = "rag:qa:version"
_redis_clients: dict[str, object] = {}


def resolve_elasticache_redis_url(region_name: str | None = None) -> str | None:
    """Resolve Redis URL from REDIS_URL or discover an ElastiCache endpoint via boto3."""
    if config.REDIS_URL:
        return config.REDIS_URL

    serverless_name = getattr(config, "ELASTICACHE_SERVERLESS_NAME", None)
    cluster_id = getattr(config, "ELASTICACHE_CLUSTER_ID", None)
    if not serverless_name and not cluster_id:
        return None

    try:
        ec = boto3.client("elasticache", region_name=region_name or config.AWS_REGION)
        if serverless_name:
            resp = ec.describe_serverless_caches(ServerlessCacheName=serverless_name)
            caches = resp.get("ServerlessCaches", [])
            if caches and caches[0].get("Endpoint"):
                ep = caches[0]["Endpoint"]
                return f"rediss://{ep['Address']}:{ep.get('Port', 6379)}/0"
        if cluster_id:
            resp = ec.describe_cache_clusters(CacheClusterId=cluster_id, ShowCacheNodeInfo=True)
            clusters = resp.get("CacheClusters", [])
            if clusters:
                nodes = clusters[0].get("CacheNodes", [])
                if nodes and nodes[0].get("Endpoint"):
                    ep = nodes[0]["Endpoint"]
                    scheme = "rediss" if clusters[0].get("TransitEncryptionEnabled") else "redis"
                    return f"{scheme}://{ep['Address']}:{ep.get('Port', 6379)}/0"
    except Exception as exc:
        logger.warning("Failed to discover ElastiCache endpoint via boto3: %s", exc)
    return None


def _get_redis_client(redis_url: str | None = None):
    """Return a cached Redis client when configured/discovered via ElastiCache, else None."""
    url = redis_url or resolve_elasticache_redis_url()
    if not url:
        return None
    if url in _redis_clients:
        return _redis_clients[url]

    try:
        import redis
    except ImportError:
        logger.warning("REDIS_URL is set but the 'redis' package is not installed.")
        return None

    client = redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    _redis_clients[url] = client
    return client


def _active_model_name() -> str:
    if config.LLM_PROVIDER == "bedrock":
        return config.BEDROCK_LLM_MODEL_ID
    return config.LLM_MODEL_NAME


def build_qa_cache_key(question: str, version: int = 0) -> str:
    """Build a normalized, provider/model/version-scoped Redis key for a question."""
    normalized = " ".join(question.strip().lower().split())
    fingerprint = f"{config.LLM_PROVIDER}:{_active_model_name()}:{normalized}"
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
    return f"rag:qa:v{version}:{digest}"


def _get_cache_version(client) -> int:
    raw = client.get(_VERSION_KEY)
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def get_cached_answer(question: str, redis_url: str | None = None) -> str | None:
    """Look up a previously cached answer from Amazon ElastiCache (Redis)."""
    client = _get_redis_client(redis_url)
    if client is None:
        return None

    try:
        version = _get_cache_version(client)
        key = build_qa_cache_key(question, version=version)
        answer = client.get(key)
        if answer is not None:
            logger.info("ElastiCache Redis cache HIT (%s)", key)
        return answer
    except Exception as exc:
        logger.warning("ElastiCache Redis lookup failed (failing open): %s", exc)
        return None


def set_cached_answer(
    question: str,
    answer: str,
    ttl_seconds: int | None = None,
    redis_url: str | None = None,
) -> bool:
    """Store an answer in Amazon ElastiCache (Redis) with TTL expiration."""
    client = _get_redis_client(redis_url)
    if client is None:
        return False

    ttl = ttl_seconds if ttl_seconds is not None else config.REDIS_CACHE_TTL_SECONDS
    try:
        version = _get_cache_version(client)
        key = build_qa_cache_key(question, version=version)
        client.set(key, answer, ex=ttl)
        logger.info("Stored answer in ElastiCache Redis (%s, ttl=%ds)", key, ttl)
        return True
    except Exception as exc:
        logger.warning("ElastiCache Redis write failed (failing open): %s", exc)
        return False


def invalidate_qa_cache(redis_url: str | None = None) -> int | None:
    """Invalidate all cached answers in O(1) by bumping the Redis version counter."""
    client = _get_redis_client(redis_url)
    if client is None:
        return None

    try:
        new_version = int(client.incr(_VERSION_KEY))
        logger.info("Invalidated ElastiCache Q&A cache (new version=%d)", new_version)
        return new_version
    except Exception as exc:
        logger.warning("ElastiCache Redis cache invalidation failed: %s", exc)
        return None


def check_rate_limit(
    identifier: str,
    limit_per_min: int | None = None,
    redis_url: str | None = None,
) -> bool:
    """Enforce a per-minute sliding counter in ElastiCache Redis.

    Returns True when the request is allowed (or rate limiting is disabled).
    """
    limit = limit_per_min if limit_per_min is not None else config.REDIS_RATE_LIMIT_PER_MIN
    if limit <= 0:
        return True

    client = _get_redis_client(redis_url)
    if client is None:
        return True

    minute_bucket = int(time.time() // 60)
    key = f"rag:rl:{identifier}:{minute_bucket}"
    try:
        count = int(client.incr(key))
        if count == 1:
            client.expire(key, 60)
        allowed = count <= limit
        if not allowed:
            logger.warning("ElastiCache Redis rate limit exceeded for '%s' (%d/%d)", identifier, count, limit)
        return allowed
    except Exception as exc:
        logger.warning("ElastiCache Redis rate limit check failed (failing open): %s", exc)
        return True
