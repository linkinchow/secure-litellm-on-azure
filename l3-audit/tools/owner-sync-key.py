"""Create the read-only LiteLLM user and key that the L3 key owner sync uses.

Runs INSIDE a LiteLLM gateway pod against localhost:4000; the master key is read from the mounted secret.
The new key is the ONLY thing written to stdout so it can be piped straight into Key Vault; all status goes
to stderr. Nothing is created when a key with the sync alias already exists (delete it first to rotate).

  kubectl exec -i <litellm pod> -- python - [--check] < owner-sync-key.py > <tmpfs file>

The user has role proxy_admin_viewer (read-only across keys, users and teams) and the key may call only
the two list routes the sync needs; it cannot call models or change anything.
"""
import json, os, sys, urllib.error, urllib.parse, urllib.request

BASE = os.environ.get("LLMGW_BASE", "http://127.0.0.1:4000")
MASTER = open(os.environ.get("LLMGW_MASTER_KEY_FILE", "/mnt/backend-secrets/LITELLM_MASTER_KEY")).read().strip()
USER_ID = "l3-owner-sync"
ALIAS = "l3-owner-sync"
ROUTES = ["/key/list", "/team/list"]
CHECK = "--check" in sys.argv[1:]


def log(message):
    print(message, file=sys.stderr)


def api(path, body=None, **params):
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    request = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None,
                                     {"Authorization": "Bearer " + MASTER, "content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, {}


status, info = api("/user/info", user_id=USER_ID)
user = (info.get("user_info") or {}) if status == 200 else {}
if user.get("user_id") == USER_ID and user.get("user_role") != "proxy_admin_viewer":
    sys.exit(f"STOP user {USER_ID} exists with role {user.get('user_role')}; expected proxy_admin_viewer")
status, keys = api("/key/list", key_alias=ALIAS, return_full_object="true", size=10)
existing = [k for k in keys.get("keys", []) if isinstance(k, dict)] if status == 200 else []
log(json.dumps({"user": "exists" if user.get("user_id") == USER_ID else "missing", "existingKeys": len(existing),
                "existingKeyPrefixes": [str(k.get("token", ""))[:12] for k in existing]}))
if CHECK:
    sys.exit(0)
if existing:
    sys.exit("STOP a key with alias l3-owner-sync already exists; delete it in the Admin UI first to rotate")
if user.get("user_id") != USER_ID:
    status, _ = api("/user/new", {"user_id": USER_ID, "user_alias": "L3 key owner sync", "user_role": "proxy_admin_viewer",
                                  "auto_create_key": False, "metadata": {"purpose": "l3-key-owner-sync"}})
    if status != 200:
        sys.exit(f"STOP creating user failed: {status}")
status, created = api("/key/generate", {"user_id": USER_ID, "key_alias": ALIAS, "allowed_routes": ROUTES,
                                        "models": ["no-default-models"], "metadata": {"purpose": "l3-key-owner-sync"}})
key = created.get("key") if status == 200 else None
if not isinstance(key, str) or not key.startswith("sk-"):
    sys.exit(f"STOP creating key failed: {status}")
log(json.dumps({"created": ALIAS, "keyPrefix": str(created.get("token", ""))[:12], "allowedRoutes": ROUTES}))
sys.stdout.write(key)
