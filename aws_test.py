import boto3
import requests
from botocore.exceptions import ClientError

# ── Config ─────────────────────────────────────────────
REGION        = "ap-south-2"
CLIENT_ID     = "5fdb1egc61fc3c2867ah4mmkm7"
USERNAME      = "deepak.t@mihira.studio"
PASSWORD      = "MihiraStudio@2024!"
BASE_URL      = "https://fkv70nfxo8.execute-api.us-east-1.amazonaws.com/dev"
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
        print(f"❌ Auth failed: {e}")
        return None

def api(method, path, token, payload=None, params=None):
    url = f"{BASE_URL}{path}"
    headers = {"Authorization": token, "Content-Type": "application/json"}
    res = requests.request(method, url, headers=headers, json=payload, params=params)
    print(f"\n{method.upper()} {path} → {res.status_code}")
    try:
        print(res.json())
    except Exception:
        print(res.text)
    return res

# ── Tests ───────────────────────────────────────────────
if __name__ == "__main__":
    token = get_token()
    if not token:
        exit()

    print("✅ Token obtained\n")

    # GET
    api("GET", "/projects", token)
