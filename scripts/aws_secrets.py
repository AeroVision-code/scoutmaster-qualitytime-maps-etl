# The ScoutMaster API login of this task comes from AWS Secrets Manager, not from environment variables. Same secret
# and keys as the sentinel and elevation tasks. The task role needs secretsmanager:GetSecretValue on it; locally, sign
# in to AWS with a profile that may read it. Never print or log the values.
import json
import os

import boto3
from botocore.config import Config

# Not split per environment. SM_API_CLIENT_SECRET_ID picks another secret (a name, not a credential).
API_SECRET_ID = os.getenv("SM_API_CLIENT_SECRET_ID", "ScoutMaster_API_admin_client")
SECRET_REGION = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "eu-central-1"

# Fail fast on a network hiccup instead of waiting on botocore's default timeouts.
_BOTO_CONFIG = Config(connect_timeout=5, read_timeout=5, retries={"max_attempts": 2})


def get_secret(secret_id):
    """A JSON secret from AWS Secrets Manager, as a dict."""
    client = boto3.client("secretsmanager", region_name=SECRET_REGION, config=_BOTO_CONFIG)
    return json.loads(client.get_secret_value(SecretId=secret_id)["SecretString"])


def get_api_credentials():
    """(client_id, client_secret) of the ScoutMaster API client."""
    secret = get_secret(API_SECRET_ID)
    return secret["SM_CLIENT_ID"], secret["SM_CLIENT_SECRET"]
