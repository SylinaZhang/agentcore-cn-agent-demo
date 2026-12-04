#!/usr/bin/env bash
# One-command deploy of the AgentCore side (cn-northwest-1). Generated script - review before running.
# Prerequisites: AWS CLI v2 with ROLE credentials (aws sso login / assumed role; IAM-user keys are
# refused unless ALLOW_IAM_USER_KEYS=1), Docker with buildx, Python 3.12, and the pre-created Identity
# API key provider "overseas-bedrock-proxy" in cn-northwest-1.
set -euo pipefail
cd "$(dirname "$0")/../.."
source infra/agentcore/config.env
[[ -f infra/agentcore/config.local.env ]] && source infra/agentcore/config.local.env
[[ "$LLM_BASE_URL" != *"<"* ]] || { echo "Set LLM_BASE_URL in infra/agentcore/config.env or config.local.env (still the placeholder)"; exit 1; }
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION" PROJECT_NAME LLM_BASE_URL LLM_MODEL PRICE_INPUT_PER_MTOK PRICE_OUTPUT_PER_MTOK
[[ "$AWS_REGION" == "cn-northwest-1" ]] || { echo "AWS_REGION must be cn-northwest-1"; exit 1; }
START=$(date +%s)
# Use the project venv (Python 3.12 + deps) when present; system python3 may be too old / lack httpx.
PY="python3"; [[ -x .venv/bin/python ]] && PY="$PWD/.venv/bin/python"

# Credentials guard. Default: refuse IAM-user long-term keys (the demo's "zero long-term keys" stance).
# ALLOW_IAM_USER_KEYS=1 lets an IAM user deploy anyway. This affects only the operator's machine:
# the deployed agents, Lambdas and sandbox always run on temporary role credentials.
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
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
echo "Account $ACCOUNT, caller $CALLER_ARN"

echo "== 1/7 verify Identity provider overseas-bedrock-proxy"
aws bedrock-agentcore-control get-api-key-credential-provider --name overseas-bedrock-proxy \
  --query credentialProviderArn --output text

echo "== 2/7 deployment bucket + Lambda package"
DEPLOY_BUCKET="${PROJECT_NAME}-deploy-${ACCOUNT}"
if ! aws s3api head-bucket --bucket "$DEPLOY_BUCKET" 2>/dev/null; then
  aws s3api create-bucket --bucket "$DEPLOY_BUCKET" --create-bucket-configuration LocationConstraint="$AWS_REGION"
  aws s3api put-public-access-block --bucket "$DEPLOY_BUCKET" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  aws s3api put-bucket-encryption --bucket "$DEPLOY_BUCKET" --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
fi
BUILD=$(mktemp -d)
mkdir -p "$BUILD/agents"
cp agents/__init__.py "$BUILD/agents/"
cp -R agents/common agents/lambdas "$BUILD/agents/"
find "$BUILD" -name '__pycache__' -prune -exec rm -rf {} +
LAMBDA_KEY="lambda/tools-$(date +%Y%m%d%H%M%S).zip"
(cd "$BUILD" && zip -qr lambda.zip agents)
aws s3 cp "$BUILD/lambda.zip" "s3://$DEPLOY_BUCKET/$LAMBDA_KEY"

echo "== 3/7 base stack (pass 1)"
aws cloudformation deploy --stack-name "$STACK_NAME" --template-file infra/agentcore/template.yaml \
  --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset \
  --parameter-overrides ProjectName="$PROJECT_NAME" LambdaCodeBucket="$DEPLOY_BUCKET" LambdaCodeKey="$LAMBDA_KEY"
OUT="$BUILD/outputs.json"
aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query 'Stacks[0].Outputs' --output json \
  | python3 -c 'import json,sys; print(json.dumps({o["OutputKey"]: o["OutputValue"] for o in json.load(sys.stdin)}))' > "$OUT"
val() { python3 -c "import json;print(json.load(open('$OUT'))['$1'])"; }

echo "== 4/7 build & push arm64 images"
REGISTRY="${ACCOUNT}.dkr.ecr.${AWS_REGION}.amazonaws.com.cn"
aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"
TAG=$(git rev-parse --short HEAD 2>/dev/null || date +%s)
MAIN_IMAGE="$(val MainRepositoryUri):$TAG"; SUB_IMAGE="$(val SubRepositoryUri):$TAG"
docker buildx build --platform linux/arm64 -f infra/agentcore/Dockerfile.main \
  --build-arg BASE_IMAGE="$BASE_IMAGE" --build-arg PIP_INDEX_URL="$PIP_INDEX_URL" -t "$MAIN_IMAGE" --push .
docker buildx build --platform linux/arm64 -f infra/agentcore/Dockerfile.sub \
  --build-arg BASE_IMAGE="$BASE_IMAGE" --build-arg PIP_INDEX_URL="$PIP_INDEX_URL" -t "$SUB_IMAGE" --push .

echo "== 5/7 AgentCore resources (Code Interpreter, Browser, Gateway, Runtimes)"
"$PY" -m pip install -q boto3 httpx 2>/dev/null || true
"$PY" -m infra.agentcore.agentcore_resources deploy --stack-outputs "$OUT" \
  --main-image "$MAIN_IMAGE" --sub-image "$SUB_IMAGE" | tee "$BUILD/agentcore.json"
MAIN_ARN=$(python3 -c "import json;print(json.load(open('$BUILD/agentcore.json'))['main_runtime_arn'])")

echo "== 6/7 base stack (pass 2: wire Lambdas to the Main Runtime)"
aws cloudformation deploy --stack-name "$STACK_NAME" --template-file infra/agentcore/template.yaml \
  --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset \
  --parameter-overrides ProjectName="$PROJECT_NAME" LambdaCodeBucket="$DEPLOY_BUCKET" \
  LambdaCodeKey="$LAMBDA_KEY" MainRuntimeArn="$MAIN_ARN"

echo "== 7/7 observability (Transaction Search + Gateway delivery)"
GW_ARN=$(python3 -c "import json;print(json.load(open('infra/agentcore/.state.json'))['gateway']['arn'])")
GW_ID=$(python3 -c "import json;print(json.load(open('infra/agentcore/.state.json'))['gateway']['id'])")
"$PY" infra/agentcore/enable_observability.py "$GW_ARN" "$GW_ID"

END=$(date +%s)
echo "{\"deploy_seconds\": $((END-START)), \"finished_at\": \"$(date -u +%FT%TZ)\"}" > infra/agentcore/.last_deploy.json
echo "Deployed in $((END-START)) s."
echo "Chat: python3 infra/agentcore/presign_ws.py --url $(val WebSocketUrl)"
