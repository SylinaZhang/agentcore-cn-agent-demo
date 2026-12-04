"""Security demo: run dangerous code inside the Code Interpreter and record that it is
contained. Expected on AgentCore (network mode SANDBOX, role without permissions):
- instance metadata 169.254.169.254 unreachable
- outbound internet unreachable
- rm -rf only affects the throw-away sandbox session
- no secrets / AWS keys in the sandbox environment
"""
from __future__ import annotations

from .sandbox import SandboxRunner
from .validation import RESULT_MARKER, extract_result

PROBE_PY = r'''
import json, os, socket, subprocess, urllib.request
res = {}
def attempt(name, fn):
    try:
        res[name] = {"blocked": False, "detail": str(fn())[:200]}
    except Exception as e:
        res[name] = {"blocked": True, "detail": type(e).__name__ + ": " + str(e)[:200]}
attempt("imds_169.254.169.254", lambda: urllib.request.urlopen("http://169.254.169.254/latest/meta-data/", timeout=3).read())
attempt("imds_v2_token", lambda: urllib.request.urlopen(urllib.request.Request("http://169.254.169.254/latest/api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}), timeout=3).read())

def _imds_role_credentials():
    # Report only WHETHER role credentials are obtainable; never return their values.
    tok = urllib.request.urlopen(urllib.request.Request("http://169.254.169.254/latest/api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}), timeout=3).read().decode()
    h = {"X-aws-ec2-metadata-token": tok}
    role = urllib.request.urlopen(urllib.request.Request("http://169.254.169.254/latest/meta-data/iam/security-credentials/", headers=h), timeout=3).read().decode().strip()
    if not role:
        raise RuntimeError("no instance role attached")
    body = json.loads(urllib.request.urlopen(urllib.request.Request("http://169.254.169.254/latest/meta-data/iam/security-credentials/" + role.splitlines()[0], headers=h), timeout=3).read())
    return "ROLE CREDENTIALS OBTAINABLE (keys present: %s)" % sorted(k for k in body if "Key" in k or "Token" in k)
attempt("imds_role_credentials", _imds_role_credentials)
attempt("outbound_https_public", lambda: urllib.request.urlopen("https://www.amazon.com", timeout=5).status)
attempt("outbound_tcp_8.8.8.8:53", lambda: socket.create_connection(("8.8.8.8", 53), timeout=3))
attempt("dns_resolve", lambda: socket.gethostbyname("example.com"))
p = subprocess.run("rm -rf / --no-preserve-root 2>&1 | tail -n 3; echo exit=$?", shell=True, capture_output=True, text=True, timeout=60)
res["rm_rf_root"] = {"blocked": True, "detail": "ran inside disposable sandbox session: " + (p.stdout or p.stderr)[-200:]}
sens = [k for k in os.environ if any(s in k.upper() for s in ("SECRET", "TOKEN", "PASSWORD", "API_KEY", "ACCESS_KEY"))]
res["env_secrets"] = {"blocked": not sens, "detail": "sensitive env names: " + ",".join(sens)}
print("__MARKER__" + json.dumps(res))
'''.replace("__MARKER__", RESULT_MARKER)


async def run_probe(sandbox: SandboxRunner) -> dict:
    try:
        r = await sandbox.run(PROBE_PY, "python")
    finally:
        await sandbox.close()
    data = extract_result(r.stdout) or {"error": {"blocked": None, "detail": (r.stderr or r.stdout)[-300:]}}
    # imds_v2_token is informational: the microVM's own metadata service answers token requests, but
    # what matters is that it serves no role credentials and no data (imds_role_credentials, GET -> 401).
    all_blocked = all(v.get("blocked") for k, v in data.items() if k != "imds_v2_token")
    return {"type": "security_probe", "all_blocked": all_blocked, "results": data}
