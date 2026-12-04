#!/usr/bin/env bash
# One-command teardown of the EKS control group. DESTRUCTIVE: deletes the cluster, queues, IRSA
# roles/policies, ECR repos and the cluster log group created by deploy.sh. Shared AgentCore resources are untouched.
set -euo pipefail
cd "$(dirname "$0")/../.."
source infra/eks/config.env
[[ -f infra/eks/config.local.env ]] && source infra/eks/config.local.env
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"
[[ "$AWS_REGION" == "cn-northwest-1" ]] || exit 1
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
echo "This will DELETE EKS cluster $CLUSTER_NAME and its queues/roles in $ACCOUNT ($AWS_REGION)."
if [[ "${CONFIRM:-}" != "yes" ]]; then read -r -p "Type 'yes' to continue: " ans; [[ "$ans" == "yes" ]] || exit 1; fi
eksctl delete cluster --name "$CLUSTER_NAME" --wait || true
aws cloudformation delete-stack --stack-name "$QUEUE_STACK"
aws cloudformation wait stack-delete-complete --stack-name "$QUEUE_STACK"
for sa in main worker; do
  aws iam detach-role-policy --role-name "gomoku-eks-${sa}" --policy-arn "arn:aws-cn:iam::${ACCOUNT}:policy/gomoku-eks-${sa}" 2>/dev/null || true
  aws iam delete-role --role-name "gomoku-eks-${sa}" 2>/dev/null || true
  aws iam delete-policy --policy-arn "arn:aws-cn:iam::${ACCOUNT}:policy/gomoku-eks-${sa}" 2>/dev/null || true
done
for r in gomoku-eks-worker gomoku-eks-sandbox gomoku-eks-gvisor; do aws ecr delete-repository --repository-name $r --force >/dev/null 2>&1 || true; done
aws logs delete-log-group --log-group-name "/aws/eks/${CLUSTER_NAME}/cluster" 2>/dev/null || true
aws bedrock-agentcore-control delete-workload-identity --name gomoku_eks 2>/dev/null || true
echo "EKS control group destroyed."
