"""Enables ALLOW_USER_PASSWORD_AUTH on the MVL-Imaginarium app client.
Run once, then delete this file.
"""
import os, sys


# Credentials come from the environment, never from this file. They used to be
# pasted in here — which put live AWS keys into a tracked file and into every
# clone of the repository's history. Set them in your shell instead:
#
#   $env:AWS_ACCESS_KEY_ID="..."; $env:AWS_SECRET_ACCESS_KEY="..."
#   $env:AWS_SESSION_TOKEN="..."
#
ACCESS_KEY_ID     = os.environ.get("AWS_ACCESS_KEY_ID", "")
SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
SESSION_TOKEN     = os.environ.get("AWS_SESSION_TOKEN", "")
POOL_ID   = "ap-south-2_VjrtysHOV"
CLIENT_ID = "5fdb1egc61fc3c2867ah4mmkm7"
REGION    = "ap-south-2"

if ACCESS_KEY_ID:
    os.environ["AWS_ACCESS_KEY_ID"]     = ACCESS_KEY_ID
    os.environ["AWS_SECRET_ACCESS_KEY"] = SECRET_ACCESS_KEY
    os.environ["AWS_SESSION_TOKEN"]     = SESSION_TOKEN

import boto3
c = boto3.client("cognito-idp", region_name=REGION)

# Get current settings so we don't wipe anything
current = c.describe_user_pool_client(UserPoolId=POOL_ID, ClientId=CLIENT_ID)["UserPoolClient"]
flows   = set(current.get("ExplicitAuthFlows", []))

# Add the flows we need
flows.add("ALLOW_USER_PASSWORD_AUTH")
flows.add("ALLOW_REFRESH_TOKEN_AUTH")

c.update_user_pool_client(
    UserPoolId        = POOL_ID,
    ClientId          = CLIENT_ID,
    ExplicitAuthFlows = list(flows),
)

print("Done — ALLOW_USER_PASSWORD_AUTH enabled on MVL-Imaginarium.")
print("You can delete this file now.")
