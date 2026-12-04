#!/usr/bin/env bash
# One-command teardown of the AgentCore side (cn-northwest-1). DESTRUCTIVE: deletes the runtimes,
# gateway (and its log/trace deliveries), built-in tool resources, the base stack (DynamoDB tables,
# artifacts, Lambdas, roles), the demo log groups and the deployment bucket.
# The Identity provider overseas-bedrock-proxy is NOT touched.
set -euo pipefail
cd "$(dirname "$0")/../.."
source infra/agentcore/config.env
[[ -f infra/agentcore/config.local.env ]] && source infra/agentcore/config.local.env
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION" PROJECT_NAME
[[ "$AWS_REGION" == "cn-northwest-1" ]] || { echo "AWS_REGION must be cn-northwest-1"; exit 1; }
# Use the project venv (Python 3.12 + deps) when present.
PY="python3"; [[ -x .venv/bin/python ]] && PY="$PWD/.venv/bin/python"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
echo "This will DELETE stack $STACK_NAME, its data and the AgentCore resources in account $ACCOUNT ($AWS_REGION)."
if [[ "${CONFIRM:-}" != "yes" ]]; then read -r -p "Type 'yes' to continue: " ans; [[ "$ans" == "yes" ]] || exit 1; fi

"$PY" -m infra.agentcore.agentcore_resources destroy || echo "AgentCore resources: nothing to delete or partial"
BUCKET="${PROJECT_NAME}-artifacts-${ACCOUNT}"
if aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  "$PY" - "$BUCKET" <<'PY'
import sys, boto3
b = boto3.resource("s3", region_name="cn-northwest-1").Bucket(sys.argv[1])
b.object_versions.delete()
PY
fi
aws cloudformation delete-stack --stack-name "$STACK_NAME"
aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
# Lambda log groups are created by Lambda at first invocation, not by the stack, so the stack leaves them.
for fn in completion-callback gateway-tools timeout-sweeper ws-handler; do
  aws logs delete-log-group --log-group-name "/aws/lambda/${PROJECT_NAME}-${fn}" 2>/dev/null || true
done
DEPLOY_BUCKET="${PROJECT_NAME}-deploy-${ACCOUNT}"
aws s3 rb "s3://$DEPLOY_BUCKET" --force 2>/dev/null || true
echo "Destroyed."
