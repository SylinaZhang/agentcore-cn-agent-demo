#!/usr/bin/env bash
# Delete the deploy role created by create-deployer-role.sh. DESTRUCTIVE (asks for 'yes').
#   infra/deployer/delete-deployer-role.sh [role-name]
# Run with the IAM user's own credentials, after infra/*/destroy.sh.
set -euo pipefail
ROLE_NAME="${1:-agentcore-demo-deployer}"
read -r -p "Delete IAM role $ROLE_NAME? Type 'yes': " ans; [[ "$ans" == "yes" ]] || exit 1
aws iam delete-role-policy --role-name "$ROLE_NAME" --policy-name agentcore-demo-deploy 2>/dev/null || true
aws iam delete-role --role-name "$ROLE_NAME"
echo "Deleted $ROLE_NAME."
