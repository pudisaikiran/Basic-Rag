"""Amazon Cognito JWT verification for FastAPI / API Gateway endpoints."""

from functools import lru_cache

from fastapi import Header, HTTPException
import jwt

from hr_assistant import config
from hr_assistant.logger import get_logger

logger = get_logger(__name__)


@lru_cache(maxsize=4)
def _get_jwk_client(jwks_url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(jwks_url)


def verify_cognito_token(token: str) -> dict:
    """Validate an Amazon Cognito ID or Access JWT and return its decoded claims."""
    pool_id = config.COGNITO_USER_POOL_ID
    region = config.COGNITO_REGION or config.AWS_REGION
    issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
    jwks_url = f"{issuer}/.well-known/jwks.json"

    jwk_client = _get_jwk_client(jwks_url)
    signing_key = jwk_client.get_signing_key_from_jwt(token)

    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],
        issuer=issuer,
        options={"verify_aud": False},
    )

    token_use = claims.get("token_use")
    if token_use not in ("id", "access"):
        raise jwt.InvalidTokenError(f"Unexpected Cognito token_use: {token_use!r}")

    expected_client = config.COGNITO_APP_CLIENT_ID
    if expected_client:
        aud_or_client = claims.get("aud") if token_use == "id" else claims.get("client_id")
        if aud_or_client != expected_client:
            raise jwt.InvalidAudienceError("Token does not match configured COGNITO_APP_CLIENT_ID.")

    return claims


def get_current_user(authorization: str | None = Header(default=None)) -> dict:
    """FastAPI dependency enforcing Cognito Bearer JWT when COGNITO_USER_POOL_ID is set."""
    if not config.COGNITO_USER_POOL_ID:
        return {"sub": "anonymous", "auth_enabled": False}

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Bearer token.")

    token = authorization.split(" ", 1)[1].strip()
    try:
        claims = verify_cognito_token(token)
        claims["auth_enabled"] = True
        return claims
    except Exception as exc:
        logger.warning("Cognito JWT verification failed: %s", exc)
        raise HTTPException(status_code=401, detail="Invalid or expired Cognito token.") from exc
