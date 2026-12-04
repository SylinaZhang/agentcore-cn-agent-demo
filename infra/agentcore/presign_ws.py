"""Generate a SigV4-presigned WebSocket URL for the chat page ($connect route uses AWS_IAM).

Runs on the operator's machine with *role* credentials (aws sso login / assumed role). IAM-user
long-term keys are refused unless ALLOW_IAM_USER_KEYS=1. The URL is short-lived (default 5 minutes
to connect).

  python infra/agentcore/presign_ws.py --url wss://<api>.execute-api.cn-northwest-1.amazonaws.com.cn/prod
"""
from __future__ import annotations

import argparse
import os
import sys
import urllib.parse
import uuid

import boto3
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest

REGION = "cn-northwest-1"


def presign(ws_url: str, session_id: str, expires: int = 300, session=None) -> str:
    if not ws_url.startswith("wss://") or f".execute-api.{REGION}." not in ws_url:
        raise ValueError(f"expected a wss:// API Gateway URL in {REGION}")
    creds = (session or boto3.Session(region_name=REGION)).get_credentials()
    if creds is None:
        raise SystemExit("no AWS credentials; run `aws sso login` or assume the operator role first")
    frozen = creds.get_frozen_credentials()
    if frozen.access_key.startswith("AKIA"):
        if os.environ.get("ALLOW_IAM_USER_KEYS") != "1":
            raise SystemExit("refusing to sign with long-term IAM user keys; use role credentials, "
                             "or set ALLOW_IAM_USER_KEYS=1 to allow")
        print("WARNING: signing with IAM user long-term keys (ALLOW_IAM_USER_KEYS=1)", file=sys.stderr)
    https = "https://" + ws_url[len("wss://"):]
    url = https + ("&" if "?" in https else "?") + urllib.parse.urlencode({"session_id": session_id})
    req = AWSRequest(method="GET", url=url)
    SigV4QueryAuth(frozen, "execute-api", REGION, expires=expires).add_auth(req)
    return "wss://" + req.url[len("https://"):]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--session-id", default=f"demo-{uuid.uuid4().hex[:12]}")
    ap.add_argument("--expires", type=int, default=300)
    a = ap.parse_args()
    signed = presign(a.url, a.session_id, a.expires)
    print(signed)
    print("\nOpen: frontend/index.html?ws=" + urllib.parse.quote(signed, safe=""))


if __name__ == "__main__":
    main()
