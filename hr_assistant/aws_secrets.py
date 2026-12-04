"""Load runtime secrets from AWS Secrets Manager into environment variables."""

import json
import os

import boto3

from hr_assistant.logger import get_logger

logger = get_logger(__name__)


def load_aws_secrets(
    secret_name: str,
    region_name: str | None = None,
    overwrite: bool = False,
) -> dict[str, str]:
    """Fetch a JSON secret from AWS Secrets Manager and populate os.environ.

    When AWS_SECRET_NAME is configured in production (EKS, Lambda, ECS, EC2),
    this replaces the need to ship static API keys inside .env files or container images.
    """
    if not secret_name:
        return {}

    print(f"[SecretsManager] Loading runtime secrets from '{secret_name}' (region={region_name})...", flush=True)
    logger.info("Loading runtime secrets from AWS Secrets Manager: '%s'", secret_name)
    client = boto3.client("secretsmanager", region_name=region_name)
    response = client.get_secret_value(SecretId=secret_name)

    secret_string = response.get("SecretString")
    if not secret_string:
        print(f"[SecretsManager] Warning: secret '{secret_name}' has no SecretString payload", flush=True)
        logger.warning("Secrets Manager secret '%s' has no SecretString payload", secret_name)
        return {}

    secrets = json.loads(secret_string)
    loaded: dict[str, str] = {}
    for key, value in secrets.items():
        if value is None:
            continue
        str_value = str(value)
        if overwrite or key not in os.environ:
            os.environ[key] = str_value
            loaded[key] = str_value

    key_names = sorted(loaded.keys())
    print(f"[SecretsManager] Loaded {len(loaded)} key(s) from '{secret_name}': {key_names}", flush=True)
    logger.info("Loaded %d secret key(s) from Secrets Manager '%s': %s", len(loaded), secret_name, key_names)
    return loaded
