"""Provision enterprise AWS resources for HR Policy Assistant using boto3.

Dry-run by default; pass --apply to actually create resources in your AWS account.

Example:
    python infra/setup_aws_resources.py --region ap-south-2 --prefix hr-assistant
    python infra/setup_aws_resources.py --region ap-south-2 --prefix hr-assistant --apply
"""

import argparse
import json

import boto3
from botocore.exceptions import ClientError


def _log(msg: str, apply: bool) -> None:
    mode = "APPLY" if apply else "DRY-RUN"
    print(f"[{mode}] {msg}")


def ensure_s3_bucket(region: str, bucket_name: str, apply: bool) -> None:
    _log(f"S3 bucket: {bucket_name}", apply)
    if not apply:
        return
    s3 = boto3.client("s3", region_name=region)
    try:
        s3.head_bucket(Bucket=bucket_name)
        print(f"  -> already exists: {bucket_name}")
    except ClientError:
        params = {"Bucket": bucket_name}
        if region != "us-east-1":
            params["CreateBucketConfiguration"] = {"LocationConstraint": region}
        s3.create_bucket(**params)
        print(f"  -> created S3 bucket: {bucket_name}")


def ensure_dynamodb_table(region: str, table_name: str, apply: bool) -> None:
    _log(f"DynamoDB table: {table_name} (PK, SK, PAY_PER_REQUEST)", apply)
    if not apply:
        return
    ddb = boto3.client("dynamodb", region_name=region)
    try:
        ddb.describe_table(TableName=table_name)
        print(f"  -> already exists: {table_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        ddb.create_table(
            TableName=table_name,
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        print(f"  -> creating DynamoDB table: {table_name}")


def ensure_sqs_queue(region: str, queue_name: str, apply: bool) -> None:
    _log(f"SQS queue: {queue_name}", apply)
    if not apply:
        return
    sqs = boto3.client("sqs", region_name=region)
    resp = sqs.create_queue(QueueName=queue_name)
    print(f"  -> ready SQS queue: {resp['QueueUrl']}")


def ensure_elasticache_serverless(region: str, cache_name: str, apply: bool) -> None:
    _log(f"ElastiCache Serverless (valkey/redis): {cache_name}", apply)
    if not apply:
        return
    ec = boto3.client("elasticache", region_name=region)
    try:
        resp = ec.describe_serverless_caches(ServerlessCacheName=cache_name)
        ep = resp["ServerlessCaches"][0].get("Endpoint", {})
        print(f"  -> already exists: {cache_name} ({ep.get('Address')}:{ep.get('Port')})")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ServerlessCacheNotFoundFault":
            raise
        resp = ec.create_serverless_cache(ServerlessCacheName=cache_name, Engine="redis")
        print(f"  -> creating ElastiCache Serverless '{cache_name}' (status={resp['ServerlessCache']['Status']})")


def ensure_cognito_pool(region: str, pool_name: str, apply: bool) -> None:
    _log(f"Cognito User Pool + App Client: {pool_name}", apply)
    if not apply:
        return
    cognito = boto3.client("cognito-idp", region_name=region)
    pools = cognito.list_user_pools(MaxResults=60).get("UserPools", [])
    existing = next((p for p in pools if p["Name"] == pool_name), None)
    if existing:
        print(f"  -> already exists: {existing['Id']}")
        return
    pool = cognito.create_user_pool(PoolName=pool_name)["UserPool"]
    client = cognito.create_user_pool_client(
        UserPoolId=pool["Id"],
        ClientName=f"{pool_name}-client",
        ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
    )["UserPoolClient"]
    print(f"  -> created UserPool={pool['Id']} AppClient={client['ClientId']}")


def ensure_cloudwatch_alarm(region: str, alarm_name: str, apply: bool) -> None:
    _log(f"CloudWatch Alarm: {alarm_name} (HRPolicyAssistant/ErrorCount >= 5)", apply)
    if not apply:
        return
    cw = boto3.client("cloudwatch", region_name=region)
    cw.put_metric_alarm(
        AlarmName=alarm_name,
        Namespace="HRPolicyAssistant",
        MetricName="ErrorCount",
        Statistic="Sum",
        Period=300,
        EvaluationPeriods=1,
        Threshold=5.0,
        ComparisonOperator="GreaterThanOrEqualToThreshold",
    )
    print(f"  -> configured CloudWatch alarm: {alarm_name}")


def ensure_secrets_placeholder(region: str, secret_name: str, apply: bool) -> None:
    _log(f"Secrets Manager secret shell: {secret_name}", apply)
    if not apply:
        return
    sm = boto3.client("secretsmanager", region_name=region)
    try:
        sm.describe_secret(SecretId=secret_name)
        print(f"  -> already exists: {secret_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        sm.create_secret(
            Name=secret_name,
            SecretString=json.dumps({"QDRANT_COLLECTION_NAME": "hr_policy"}),
        )
        print(f"  -> created Secrets Manager placeholder: {secret_name} (populate API keys in Console/CLI)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision HR Policy Assistant AWS resources with boto3.")
    parser.add_argument("--region", default="ap-south-2")
    parser.add_argument("--prefix", default="hr-assistant")
    parser.add_argument("--bucket", default=None, help="Globally unique S3 bucket name (defaults to <prefix>-docs-<region>)")
    parser.add_argument("--apply", action="store_true", help="Create resources (default is dry-run)")
    args = parser.parse_args()

    bucket = args.bucket or f"{args.prefix}-docs-{args.region}"
    ensure_s3_bucket(args.region, bucket, args.apply)
    ensure_dynamodb_table(args.region, f"{args.prefix}-audit", args.apply)
    ensure_sqs_queue(args.region, f"{args.prefix}-doc-ingest-queue", args.apply)
    ensure_elasticache_serverless(args.region, f"{args.prefix}-cache", args.apply)
    ensure_cognito_pool(args.region, f"{args.prefix}-users", args.apply)
    ensure_cloudwatch_alarm(args.region, f"{args.prefix}-high-errors", args.apply)
    ensure_secrets_placeholder(args.region, f"{args.prefix}/prod", args.apply)


if __name__ == "__main__":
    main()
