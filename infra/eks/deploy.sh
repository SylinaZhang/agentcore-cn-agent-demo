#!/usr/bin/env bash
# One-command deploy of the EKS control group (cn-northwest-1). Generated - review before running.
# Needs: aws CLI (role credentials; IAM-user keys refused unless ALLOW_IAM_USER_KEYS=1), eksctl, kubectl,
# docker buildx, envsubst. AgentCore stack first.
set -euo pipefail
cd "$(dirname "$0")/../.."
source infra/eks/config.env
[[ -f infra/eks/config.local.env ]] && source infra/eks/config.local.env
[[ "$LLM_BASE_URL" != *"<"* ]] || { echo "Set LLM_BASE_URL in infra/eks/config.env or config.local.env (still the placeholder)"; exit 1; }
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION" LLM_BASE_URL LLM_MODEL INSTALLER_IMAGE GVISOR_RELEASE_URL ADOT_IMAGE
[[ "$AWS_REGION" == "cn-northwest-1" ]] || { echo "AWS_REGION must be cn-northwest-1"; exit 1; }
CALLER_ARN=$(aws sts get-caller-identity --query Arn --output text)
if [[ "$CALLER_ARN" == *":user/"* ]]; then
  if [[ "${ALLOW_IAM_USER_KEYS:-}" == "1" ]]; then
    echo "WARNING: deploying with IAM user long-term credentials ($CALLER_ARN), allowed by ALLOW_IAM_USER_KEYS=1."
  else
    echo "Refusing: caller is an IAM user ($CALLER_ARN). Use role credentials (SSO / assume-role),"
    echo "or re-run with ALLOW_IAM_USER_KEYS=1 to allow IAM user keys (see docs, deploy guide section 1.2)."
    exit 1
  fi
fi
START=$(date +%s)
export ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
out() { aws cloudformation describe-stacks --stack-name "$1" --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue" --output text; }

echo "== 1/6 cluster (eksctl, IRSA, VPC CNI network policy, sandbox node group)"
eksctl get cluster --name "$CLUSTER_NAME" >/dev/null 2>&1 || eksctl create cluster -f infra/eks/cluster.yaml

echo "== 2/6 queues"
aws cloudformation deploy --stack-name "$QUEUE_STACK" --template-file infra/eks/queues.yaml \
  --parameter-overrides TaskEventsTopicArn="$(out "$AGENTCORE_STACK" TaskEventsTopicArn)" --no-fail-on-empty-changeset
export TASK_QUEUE_URL=$(out "$QUEUE_STACK" TaskQueueUrl) TASK_QUEUE_ARN=$(out "$QUEUE_STACK" TaskQueueArn)
export EVENTS_QUEUE_URL=$(out "$QUEUE_STACK" EventsQueueUrl) EVENTS_QUEUE_ARN=$(out "$QUEUE_STACK" EventsQueueArn)

echo "== 3/6 workload identity for the LLM key (AgentCore Identity, no K8s Secret)"
aws bedrock-agentcore-control get-workload-identity --name gomoku_eks >/dev/null 2>&1 || \
  aws bedrock-agentcore-control create-workload-identity --name gomoku_eks >/dev/null

echo "== 4/6 IRSA roles (temporary credentials only)"
for sa in main worker; do
  envsubst < "infra/eks/iam/${sa}-policy.json" > "/tmp/gomoku-${sa}-policy.json"
  ARN="arn:aws-cn:iam::${ACCOUNT}:policy/gomoku-eks-${sa}"
  aws iam get-policy --policy-arn "$ARN" >/dev/null 2>&1 || \
    aws iam create-policy --policy-name "gomoku-eks-${sa}" --policy-document "file:///tmp/gomoku-${sa}-policy.json" >/dev/null
  eksctl create iamserviceaccount --cluster "$CLUSTER_NAME" --namespace gomoku --name "gomoku-${sa}" \
    --role-name "gomoku-eks-${sa}" --attach-policy-arn "$ARN" --role-only --approve
done
export MAIN_ROLE_ARN="arn:aws-cn:iam::${ACCOUNT}:role/gomoku-eks-main" WORKER_ROLE_ARN="arn:aws-cn:iam::${ACCOUNT}:role/gomoku-eks-worker"

echo "== 5/6 images (main reused from AgentCore build; worker + sandbox runner)"
REGISTRY="${ACCOUNT}.dkr.ecr.${AWS_REGION}.amazonaws.com.cn"
aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"
for r in gomoku-eks-worker gomoku-eks-sandbox gomoku-eks-gvisor; do aws ecr describe-repositories --repository-names $r >/dev/null 2>&1 || \
  aws ecr create-repository --repository-name $r --image-scanning-configuration scanOnPush=true >/dev/null; done
TAG=$(git rev-parse --short HEAD 2>/dev/null || date +%s)
export MAIN_IMAGE="$(out "$AGENTCORE_STACK" MainRepositoryUri):$TAG"
export WORKER_IMAGE="$REGISTRY/gomoku-eks-worker:$TAG" SANDBOX_IMAGE="$REGISTRY/gomoku-eks-sandbox:$TAG"
docker buildx build --platform linux/arm64 -f infra/eks/Dockerfile.worker --build-arg BASE_IMAGE="$BASE_IMAGE" \
  --build-arg PIP_INDEX_URL="$PIP_INDEX_URL" -t "$WORKER_IMAGE" --push .
docker buildx build --platform linux/arm64 -f infra/eks/Dockerfile.sandbox-runner -t "$SANDBOX_IMAGE" --push .
# gVisor binaries: download once on the operator machine (fast), verify sha512, ship via ECR.
mkdir -p infra/eks/gvisor
for f in runsc containerd-shim-runsc-v1; do
  [[ -s "infra/eks/gvisor/$f" ]] || curl -fsSL -o "infra/eks/gvisor/$f" "$GVISOR_RELEASE_URL/aarch64/$f"
  curl -fsSL -o "infra/eks/gvisor/$f.sha512" "$GVISOR_RELEASE_URL/aarch64/$f.sha512"
  (cd infra/eks/gvisor && shasum -a 512 -c "$f.sha512")
done
export GVISOR_INSTALLER_IMAGE="$REGISTRY/gomoku-eks-gvisor:$TAG"
docker buildx build --platform linux/arm64 -f infra/eks/Dockerfile.gvisor-installer --build-arg BASE_IMAGE="$BASE_IMAGE" \
  -t "$GVISOR_INSTALLER_IMAGE" --push infra/eks/gvisor
export GATEWAY_URL=$(python3 -c "import json;print(json.load(open('infra/agentcore/.state.json'))['gateway']['url'])")

echo "== 6/6 apply manifests"
aws eks update-kubeconfig --name "$CLUSTER_NAME"
# Substitute only exported variables, so shell variables inside manifests ($URL, ${ARCH}) survive.
SUBST_VARS="$(compgen -e | sed 's/.*/${&}/' | tr '\n' ' ')"
for f in infra/eks/manifests/*.yaml; do envsubst "$SUBST_VARS" < "$f" | kubectl apply -f -; done
kubectl -n gomoku rollout status deploy/gomoku-main --timeout=300s
kubectl -n gomoku rollout status deploy/gomoku-worker --timeout=300s
END=$(date +%s)
echo "{\"deploy_seconds\": $((END-START)), \"finished_at\": \"$(date -u +%FT%TZ)\"}" > infra/eks/.last_deploy.json
echo "EKS deployed in $((END-START)) s. Chat: kubectl -n gomoku port-forward svc/gomoku-main 8080:80"
