"""Why Cognito is refusing a sign-in that works in the console.

Reports what the app client allows and what state the user is in — the two
things that make InitiateAuth answer "Incorrect username or password" for a
password that is perfectly correct:

  * the client has a secret, so InitiateAuth needs a SECRET_HASH we do not send
  * ALLOW_USER_PASSWORD_AUTH is off, so the flow is refused rather than tried
  * the user's username is not their email, so USERNAME=<email> matches nobody
  * the account is disabled, or waiting on a forced password change

Credentials come from the environment. Run:
    python check_cognito.py                    # the pool config.py points at
    python check_cognito.py someone@x.com      # and one user's state
"""
import os
import sys

# ── Paste your credentials here ───────────────────────────────────────────────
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
# ──────────────────────────────────────────────────────────────────────────────

POOL_ID = "ap-south-2_VjrtysHOV"
REGIONS  = ["ap-south-2", "us-east-1"]

try:
    import boto3
except ImportError:
    print("boto3 not installed. Run: pip install boto3")
    sys.exit(1)

if ACCESS_KEY_ID:
    os.environ["AWS_ACCESS_KEY_ID"]     = ACCESS_KEY_ID
    os.environ["AWS_SECRET_ACCESS_KEY"] = SECRET_ACCESS_KEY
    os.environ["AWS_SESSION_TOKEN"]     = SESSION_TOKEN

if not os.environ.get("AWS_ACCESS_KEY_ID"):
    print("No credentials. Set them in your shell first:")
    print('  $env:AWS_ACCESS_KEY_ID="..."')
    print('  $env:AWS_SECRET_ACCESS_KEY="..."')
    print('  $env:AWS_SESSION_TOKEN="..."')
    sys.exit(1)

for region in REGIONS:
    print(f"\n--- Trying region: {region} ---")
    try:
        client = boto3.client("cognito-idp", region_name=region)

        # List user pools to confirm pool exists in this region
        pools = client.list_user_pools(MaxResults=20)
        pool_ids = [p["Id"] for p in pools["UserPools"]]
        if POOL_ID not in pool_ids:
            print(f"Pool {POOL_ID} not found in {region}")
            continue

        print(f"Pool found in {region}!")

        # List app clients
        resp = client.list_user_pool_clients(UserPoolId=POOL_ID, MaxResults=20)
        clients = resp.get("UserPoolClients", [])

        if not clients:
            print("No app clients found on this pool.")
            continue

        print(f"\n{len(clients)} app client(s):\n")
        for c in clients:
            cid  = c["ClientId"]
            name = c["ClientName"]

            # Get full client details to check auth flows
            try:
                detail = client.describe_user_pool_client(
                    UserPoolId=POOL_ID,
                    ClientId=cid,
                )["UserPoolClient"]
                flows      = detail.get("ExplicitAuthFlows", [])
                has_upauth = "ALLOW_USER_PASSWORD_AUTH" in flows
                secret     = bool(detail.get("ClientSecret"))
            except Exception:
                flows      = []
                has_upauth = False
                secret     = False

            print(f"  Name      : {name}")
            print(f"  Client ID : {cid}")
            print(f"  Has secret: {secret}  (must be False for desktop apps)")
            print(f"  USER_PASSWORD_AUTH: {has_upauth}")
            print()

            if has_upauth and not secret:
                print(f"  ✓ USE THIS CLIENT ID: {cid}")
            elif not has_upauth:
                print(f"  ✗ ALLOW_USER_PASSWORD_AUTH not enabled — needs to be turned on")
            elif secret:
                print(f"  ✗ Has a client secret — won't work for desktop apps")
            print()

    except Exception as e:
        print(f"Error in {region}: {e}")

print("\nDone.")


# ── the user, if one was named ───────────────────────────────────────────────
who = sys.argv[1] if len(sys.argv) > 1 else ""
if who:
    print()
    print(f"=== the user {who} ===")
    for region in REGIONS:
        try:
            client = boto3.client("cognito-idp", region_name=region)
            u = client.admin_get_user(UserPoolId=POOL_ID, Username=who)
        except Exception as e:
            print(f"  {region}: {type(e).__name__}: {e}")
            continue
        attrs = {a["Name"]: a["Value"] for a in u.get("UserAttributes", [])}
        print(f"  region        : {region}")
        print(f"  username      : {u['Username']}")
        print(f"  email         : {attrs.get('email', '(none)')}")
        print(f"  status        : {u['UserStatus']}")
        print(f"  enabled       : {u['Enabled']}")
        # The one that catches people out: signing in by email only works when
        # the username IS the email, or the pool lists email as an alias.
        # Deliberately NOT flagged just because the username is a uuid. A pool
        # with UsernameAttributes=['email'] stores a uuid as the username and
        # signs people in by email anyway — saying "try the uuid" there sends
        # you chasing a problem you do not have. The pool lookup below decides.
        pool_info = {}
        try:
            pool_info = boto3.client(
                "cognito-idp", region_name=region).describe_user_pool(
                    UserPoolId=POOL_ID)["UserPool"]
        except Exception:
            pass
        signs_in_by_email = ("email" in (pool_info.get("UsernameAttributes") or [])
                             or "email" in (pool_info.get("AliasAttributes") or []))
        if u["Username"].lower() != who.lower() and not signs_in_by_email:
            print(f"  NOTE: this pool signs in by username, and the username is")
            print(f"        not the email — USERNAME={who} matches nobody.")
            print(f"        Try USERNAME={u['Username']}.")
        elif signs_in_by_email:
            print(f"  sign-in by  : email (so USERNAME={who} is correct)")
        if u["UserStatus"] == "FORCE_CHANGE_PASSWORD":
            print("  NOTE: still on the temporary password — it must be changed")
            print("        before USER_PASSWORD_AUTH will accept it.")
        break

    # Does the pool even allow signing in by email?
    try:
        pool = boto3.client("cognito-idp", region_name=REGIONS[0]).describe_user_pool(
            UserPoolId=POOL_ID)["UserPool"]
        print(f"  pool aliases  : {pool.get('AliasAttributes') or '(none)'}")
        print(f"  username attrs: {pool.get('UsernameAttributes') or '(none)'}")
    except Exception as e:
        print(f"  pool lookup   : {e}")
