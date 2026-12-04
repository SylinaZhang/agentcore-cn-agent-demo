#!/usr/bin/env bash
# Create a deploy role that an existing IAM user can assume. The role gets full access to each
# service this demo uses (deployer-policy.json) instead of AdministratorAccess.
#   infra/deployer/create-deployer-role.sh <iam-user-arn> [role-name]
# Run with the IAM user's own credentials (it needs iam:CreateRole / iam:PutRolePolicy).
set -euo pipefail
cd "$(dirname "$0")"
USER_ARN="${1:?usage: $0 <iam-user-arn, e.g. arn:aws-cn:iam::123456789012:user/alice> [role-name]}"
ROLE_NAME="${2:-agentcore-demo-deployer}"
[[ "$USER_ARN" == arn:aws-cn:iam::*:user/* ]] || { echo "expected an IAM user ARN in the aws-cn partition"; exit 1; }
export AWS_REGION=cn-northwest-1 AWS_DEFAULT_REGION=cn-northwest-1

TRUST=$(printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"AWS":"%s"},"Action":"sts:AssumeRole"}]}' "$USER_ARN")
if aws iam get-role --role-name "$ROLE_NAME" >/dev/null 2>&1; then
  echo "Role $ROLE_NAME already exists; updating its trust and permission policies."
  aws iam update-assume-role-policy --role-name "$ROLE_NAME" --policy-document "$TRUST"
else
  aws iam create-role --role-name "$ROLE_NAME" --max-session-duration 43200 \
    --description "Deploys the AgentCore demo (full access to the services it uses). Delete after the PoC." \
    --assume-role-policy-document "$TRUST" >/dev/null
fi
aws iam put-role-policy --role-name "$ROLE_NAME" --policy-name agentcore-demo-deploy \
  --policy-document "file://$PWD/deployer-policy.json"
echo "Role: $(aws iam get-role --role-name "$ROLE_NAME" --query Role.Arn --output text)"
echo "Next: infra/deployer/with-deployer-role.sh $ROLE_NAME infra/agentcore/deploy.sh"
