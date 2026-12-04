#!/usr/bin/env bash
# Run one command with temporary credentials of the deploy role. The temporary keys exist only in
# this command's environment; nothing is written to disk.
#   infra/deployer/with-deployer-role.sh <role-name> <command> [args...]
#   e.g. infra/deployer/with-deployer-role.sh agentcore-demo-deployer infra/agentcore/deploy.sh
# Uses the IAM user's own credentials (default profile, or AWS_PROFILE) to call sts:AssumeRole.
set -euo pipefail
ROLE_NAME="${1:?usage: $0 <role-name> <command> [args...]}"; shift
[[ $# -gt 0 ]] || { echo "usage: $0 <role-name> <command> [args...]"; exit 1; }
export AWS_REGION=cn-northwest-1 AWS_DEFAULT_REGION=cn-northwest-1
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
read -r AK SK ST < <(aws sts assume-role --role-arn "arn:aws-cn:iam::${ACCOUNT}:role/${ROLE_NAME}" \
  --role-session-name "agentcore-demo-$(date +%s)" --duration-seconds 43200 \
  --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text)
[[ -n "${ST:-}" ]] || { echo "assume-role failed: check the role name and that your IAM user may assume it"; exit 1; }
unset AWS_PROFILE
export AWS_ACCESS_KEY_ID="$AK" AWS_SECRET_ACCESS_KEY="$SK" AWS_SESSION_TOKEN="$ST"
exec "$@"
