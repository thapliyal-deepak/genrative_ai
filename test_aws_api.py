"""
Test all AWS API routes we need.
Run: python test_aws_api.py
"""
import os
import boto3
import requests
from botocore.exceptions import ClientError

import config  # noqa: F401 — loads .env into os.environ on import

# ── Config (secrets come from .env — never hardcode) ───
REGION    = os.environ.get("COGNITO_REGION", "ap-south-2")
CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "5fdb1egc61fc3c2867ah4mmkm7")
USERNAME  = os.environ.get("MIHIRA_TEST_EMAIL", "")
PASSWORD  = os.environ.get("MIHIRA_TEST_PASSWORD", "")
BASE_URL  = os.environ.get("AWS_API_URL", "https://qnumxqnkhe.execute-api.us-east-1.amazonaws.com/beta")
if not USERNAME or not PASSWORD:
    raise SystemExit("Set MIHIRA_TEST_EMAIL and MIHIRA_TEST_PASSWORD in .env")
# ───────────────────────────────────────────────────────


def get_token():
    client = boto3.client("cognito-idp", region_name=REGION)
    try:
        res = client.initiate_auth(
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": USERNAME, "PASSWORD": PASSWORD},
            ClientId=CLIENT_ID,
        )
        return res["AuthenticationResult"]["IdToken"]
    except ClientError as e:
        print(f"Auth failed: {e}")
        return None


def api(method, path, token, payload=None, params=None):
    url = f"{BASE_URL}{path}"
    headers = {"Authorization": token, "Content-Type": "application/json"}
    res = requests.request(method, url, headers=headers, json=payload, params=params)
    print(f"\n{method.upper()} {path} -> {res.status_code}")
    try:
        data = res.json()
        if isinstance(data, list):
            print(f"  [{len(data)} items]")
            if data:
                print(f"  first item keys: {list(data[0].keys()) if isinstance(data[0], dict) else data[0]}")
                print(f"  first item: {data[0]}")
        else:
            print(f"  {data}")
    except Exception:
        print(f"  {res.text[:300]}")
    return res


if __name__ == "__main__":
    token = get_token()
    if not token:
        exit(1)
    print("Token obtained\n")

    # 1. List projects — response is {"projects": [...]}
    r = api("GET", "/projects", token)
    projects = []
    try:
        body = r.json()
        if isinstance(body, list):
            projects = body
        elif isinstance(body, dict):
            projects = body.get("projects", [])
    except Exception:
        pass

    project_id = (projects[0].get("id") or projects[0].get("projectId")) if projects else None
    print(f"\nUsing project_id: {project_id}")

    # 2. Try /asset-types (may be IAM-protected)
    api("GET", "/asset-types", token)

    # 3. Probe asset type slug routes — find which ones the backend exposes
    if project_id:
        for slug in ["characters", "props", "environments", "vehicles",
                     "character", "prop", "environment",
                     "assets", "asset"]:
            api("GET", f"/{slug}/{project_id}", token)
    else:
        print("\nNo projects found — add a project in the backend, then re-run.")
        print("Probing /asset-types slugs without project_id:")
        for slug in ["characters", "props", "environments", "vehicles", "assets"]:
            api("GET", f"/{slug}", token)
