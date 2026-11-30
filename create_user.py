"""Creates your user account in the Cognito pool and sets a permanent password.
Run once after fix_cognito_client.py.
"""
import os, sys



EMAIL    = "deepak.t@mihira.studio"
PASSWORD = "MihiraStudio@2024!"   # change this to whatever you want

POOL_ID  = "ap-south-2_VjrtysHOV"
REGION   = "ap-south-2"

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
if ACCESS_KEY_ID:
    os.environ["AWS_ACCESS_KEY_ID"]     = ACCESS_KEY_ID
    os.environ["AWS_SECRET_ACCESS_KEY"] = SECRET_ACCESS_KEY
    os.environ["AWS_SESSION_TOKEN"]     = SESSION_TOKEN

import boto3
c = boto3.client("cognito-idp", region_name=REGION)

# Create user
try:
    c.admin_create_user(
        UserPoolId=POOL_ID,
        Username=EMAIL,
        TemporaryPassword=PASSWORD,
        MessageAction="SUPPRESS",   # don't send welcome email
        UserAttributes=[{"Name": "email", "Value": EMAIL},
                        {"Name": "email_verified", "Value": "true"}],
    )
    print(f"User {EMAIL} created.")
except c.exceptions.UsernameExistsException:
    print(f"User {EMAIL} already exists — skipping creation.")
except Exception as e:
    print(f"Create user error: {e}")
    sys.exit(1)

# Set permanent password (skips forced-change-on-first-login)
try:
    c.admin_set_user_password(
        UserPoolId=POOL_ID,
        Username=EMAIL,
        Password=PASSWORD,
        Permanent=True,
    )
    print(f"Password set permanently.")
    print(f"\nReady to log in:")
    print(f"  Email   : {EMAIL}")
    print(f"  Password: {PASSWORD}")
except Exception as e:
    print(f"Set password error: {e}")
