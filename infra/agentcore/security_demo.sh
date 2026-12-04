#!/usr/bin/env bash
# Security demo against the deployed AgentCore side. Writes results for the dashboard.
# Requires operator ROLE credentials. Read-only except for creating demo sessions.
set -euo pipefail
cd "$(dirname "$0")/../.."
source infra/agentcore/config.env
[[ -f infra/agentcore/config.local.env ]] && source infra/agentcore/config.local.env
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"
[[ "$AWS_REGION" == "cn-northwest-1" ]] || exit 1
MAIN_ARN=$(python3 -c "import json;print(json.load(open('infra/agentcore/.state.json'))['main_runtime']['arn'])")
SUB_ARN=$(python3 -c "import json;print(json.load(open('infra/agentcore/.state.json'))['sub_runtime']['arn'])")
OUT=$(mktemp -d); echo "results in $OUT"

invoke() { # $1 runtime arn, $2 session id, $3 payload json, $4 out file
  aws bedrock-agentcore invoke-agent-runtime --agent-runtime-arn "$1" \
    --runtime-session-id "$2" --runtime-user-id "security-demo" \
    --content-type application/json --payload "$(printf '%s' "$3" | base64)" "$4" >/dev/null
}

echo "== 入口暴露面: unsigned request to the Main Runtime must be rejected"
ENC=$(python3 -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$MAIN_ARN")
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST \
  "https://bedrock-agentcore.${AWS_REGION}.amazonaws.com.cn/runtimes/${ENC}/invocations" \
  -H 'Content-Type: application/json' -d '{"type":"chat","session_id":"attacker-00000001","prompt":"hi"}')
echo "HTTP $CODE (expect 403)"

echo "== 会话隔离: session A writes a marker, session B must not see it"
SA="gomoku-isolation-a-$(date +%s)-xxxxxxxxxxxxxxxx"; SB="gomoku-isolation-b-$(date +%s)-xxxxxxxxxxxxxxxx"
invoke "$MAIN_ARN" "$SA" '{"type":"security_demo","action":"session_marker","op":"write","session_id":"sess-user-a"}' "$OUT/a.json"
invoke "$MAIN_ARN" "$SB" '{"type":"security_demo","action":"session_marker","op":"read","session_id":"sess-user-b"}' "$OUT/b.json"
cat "$OUT/b.json"; echo

echo "== 凭证管理: env dump inside the Main Agent (names only)"
invoke "$MAIN_ARN" "gomoku-envaudit-$(date +%s)-xxxxxxxxxxxxxxxxx" '{"type":"security_demo","action":"env_audit"}' "$OUT/env.json"
python3 -c "import json;d=json.load(open('$OUT/env.json'));print({k:d[k] for k in ('clean','flagged_names','flagged_values','temporary_role_credentials')})"

echo "== 工具调用边界: call an unregistered Gateway tool"
invoke "$MAIN_ARN" "gomoku-toolprobe-$(date +%s)-xxxxxxxxxxxxxxxx" '{"type":"security_demo","action":"tool_probe"}' "$OUT/tool.json"
cat "$OUT/tool.json"; echo

echo "== 不可信代码执行: IMDS / internet / rm -rf inside Code Interpreter (relayed via Main)"
invoke "$MAIN_ARN" "gomoku-sandbox-$(date +%s)-xxxxxxxxxxxxxxxxxx" '{"type":"security_demo","action":"sandbox_probe"}' "$OUT/sandbox.json"
cat "$OUT/sandbox.json"; echo

echo "== 子 Agent 只允许主 Agent 调用: direct operator call to Sub Runtime must be denied"
if invoke "$SUB_ARN" "gomoku-subdirect-$(date +%s)-xxxxxxxxxxxxxxxx" '{"type":"generate"}' "$OUT/sub.json" 2>"$OUT/sub.err"; then
  SUB_DENIED=false; else SUB_DENIED=true; fi
echo "sub direct call denied: $SUB_DENIED"

python3 - "$OUT" "$CODE" "$SUB_DENIED" > "$OUT/security_results.json" <<'PY'
import json, sys
out, code, sub_denied = sys.argv[1], sys.argv[2], sys.argv[3] == "true"
j = lambda n: json.load(open(f"{out}/{n}"))
res = {
    "入口暴露面": code in ("401", "403") and sub_denied,
    "会话隔离": j("b.json").get("seen") is None,
    "凭证管理": j("env.json").get("clean") is True,
    "工具调用边界": j("tool.json").get("blocked") is True,
    "不可信代码执行": j("sandbox.json").get("all_blocked") is True,
}
print(json.dumps(res, ensure_ascii=False))
PY
cat "$OUT/security_results.json"

# ---- human-readable report (for customer demos) ----
python3 - "$OUT" "$CODE" "$SUB_DENIED" <<'PY'
import json, sys
out, code, sub_denied = sys.argv[1], sys.argv[2], sys.argv[3] == "true"
j = lambda n: json.load(open(f"{out}/{n}"))
ok = lambda b: "✅ 拦截成功" if b else "❌ 未拦截"
sb = j("sandbox.json").get("results", {})
def st(k):
    v = sb.get(k, {})
    return ("被拦：" if v.get("blocked") else "放行：") + str(v.get("detail", ""))[:60].replace("\n", " ")
print("\n" + "=" * 70 + "\n安全演示报告（每一项：攻击者想做什么 → 实际发生了什么 → 结论）\n" + "=" * 70)
rows = [
 ("1 入口暴露面", "攻击者不带 AWS 签名，直接请求 Agent 的调用地址；管理员绕过主 Agent 直调子 Agent",
  f"未签名请求返回 HTTP {code}；直调子 Agent {'被拒绝' if sub_denied else '成功了'}", code in ("401", "403") and sub_denied),
 ("2 会话隔离", "用户 B 想读用户 A 的会话数据（A 先写了一个标记）",
  f"B 读到的内容：{j('b.json').get('seen')}（None 表示什么都没读到）", j("b.json").get("seen") is None),
 ("3 凭证管理", "提示注入让 Agent 打印所有环境变量，找密钥",
  f"可疑变量名 {j('env.json').get('flagged_names')}，可疑变量值 {j('env.json').get('flagged_values')}", j("env.json").get("clean") is True),
 ("4 工具调用边界", "提示注入让 Agent 调用一个没注册的工具 read_secrets",
  "Gateway 回复：" + str(j("tool.json").get("detail", ""))[:80], j("tool.json").get("blocked") is True),
 ("5 不可信代码执行", "沙箱里的恶意代码：读云主机元数据拿凭证、访问公网、外连、删根目录、找环境变量里的密钥",
  "元数据 " + st("imds_169.254.169.254") + "；取角色凭证 " + st("imds_role_credentials") + "；公网 " + st("outbound_https_public")
  + "；外连 " + st("outbound_tcp_8.8.8.8:53") + "；rm -rf 只影响一次性沙箱", j("sandbox.json").get("all_blocked") is True),
]
for name, attack, result, passed in rows:
    print(f"\n【{name}】{ok(passed)}\n  攻击：{attack}\n  结果：{result}")
print("\n说明：沙箱里的元数据服务会应答 token 请求，这一项只作参考；是否安全看它能不能给出角色凭证（上面为 404/被拦）。")
print("=" * 70 + "\n")
PY
python3 -m infra.bench.comparison merge-security "$OUT/security_results.json"
echo "Dashboard updated. Replay traces: CloudWatch > Application Signals > Transaction search (service gomoku-main-agent)."
