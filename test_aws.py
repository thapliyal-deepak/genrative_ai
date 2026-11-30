"""End-to-end AWS connection test.

Tests:
  1. API Gateway reachability (no auth)
  2. Cognito login with email + password
  3. API Gateway call with the JWT token
"""
import os
import json
import urllib.request
import urllib.error

import config  # noqa: F401 — loads .env into os.environ on import

API_BASE  = os.environ.get("AWS_API_URL", "https://qnumxqnkhe.execute-api.us-east-1.amazonaws.com/beta")
POOL_ID   = os.environ.get("COGNITO_USER_POOL_ID", "ap-south-2_VjrtysHOV")
CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "5fdb1egc61fc3c2867ah4mmkm7")
REGION    = os.environ.get("COGNITO_REGION", "ap-south-2")
EMAIL     = os.environ.get("MIHIRA_TEST_EMAIL", "")
PASSWORD  = os.environ.get("MIHIRA_TEST_PASSWORD", "")
if not EMAIL or not PASSWORD:
    raise SystemExit("Set MIHIRA_TEST_EMAIL and MIHIRA_TEST_PASSWORD in .env")

# ── 1. API Gateway — no auth ──────────────────────────────────────────────────
print("=" * 50)
print("1. API Gateway (no auth)")
print("=" * 50)
try:
    with urllib.request.urlopen(f"{API_BASE}/projects", timeout=10) as r:
        print(f"Status: {r.status} — open (no auth required)")
except urllib.error.HTTPError as e:
    print(f"HTTP {e.code}: {e.read().decode()[:100]}")
except Exception as e:
    print(f"Error: {e}")

# ── 2. Cognito login ──────────────────────────────────────────────────────────
print()
print("=" * 50)
print("2. Cognito login")
print("=" * 50)
token = None
try:
    import boto3
    c = boto3.client("cognito-idp", region_name=REGION)
    resp = c.initiate_auth(
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": EMAIL, "PASSWORD": PASSWORD},
        ClientId=CLIENT_ID,
    )
    result = resp.get("AuthenticationResult")
    if result:
        token = result["IdToken"]      # IdToken for API Gateway, not AccessToken
        print(f"Login OK — got id token ({len(token)} chars)")
    else:
        print(f"Challenge: {resp.get('ChallengeName')} — USER_PASSWORD_AUTH may not be enabled yet")
except Exception as e:
    print(f"Login error: {e}")

# ── 3. API Gateway with token ─────────────────────────────────────────────────
print()
print("=" * 50)
print("3. API Gateway /projects (with token)")
print("=" * 50)
if not token:
    print("Skipped — no token from step 2")
else:
    try:
        req = urllib.request.Request(f"{API_BASE}/projects")
        req.add_header("Authorization", token)
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
            print(f"Success — {len(data)} projects returned")
            for p in data[:3]:
                print(f"  · {p.get('name') or p.get('id')}")
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read().decode()[:200]}")
    except Exception as e:
        print(f"Error: {e}")

print()
print("Done.")
