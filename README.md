# Amazon Bedrock AgentCore 异步多 Agent Demo（中国区宁夏）

一个可运行的 AI Agent 应用示例，用来回答一个问题：

> 把会写代码、会调工具的 AI Agent 放到生产里，怎样才能**安全**、**省钱**、**少运维**？

用户在聊天里说"写一个五子棋小游戏"：

1. 主 Agent 在约 1 秒内回复"已开始制作"。
2. 任务异步交给子 Agent，在隔离沙箱里生成、自测、发现错误自动修复（最多 3 轮）。
3. 完成后，主 Agent 主动推送通知：游戏链接、验收截图、耗时、成本、修复轮次。

同一套代码另外部署一份到 Amazon EKS，作为对照组，对比安全、成本和运维投入。

所有数据来自 2026 年 12 月在中国区宁夏（cn-northwest-1）的真实部署。

## 从这里开始

| 想了解 | 看这份 |
| --- | --- |
| 为什么适合、值不值得（安全、成本、运维） | [docs/00 价值总览](docs/00-材料索引与使用指南.md) |
| 架构与实现 | [docs/01 项目讲解](docs/01-项目讲解-架构与实现.md) |
| 与 K8s 自建的安全差异 | [docs/02 安全差异](docs/02-安全差异-AgentCore对比K8s.md) |
| 自己部署一套 | [docs/03 部署手册](docs/03-部署手册.md) |
| 现场演示步骤 | [docs/04 演示脚本](docs/04-演示脚本.md) |
| 选型问题与已知限制 | [docs/05 常见问题](docs/05-常见问题与已知限制.md) |
| 实测数据 | [docs/06 实测数据](docs/06-实测数据与验收结果.md) |
| 5 类安全攻击演示讲解 | [docs/07 安全演示详解](docs/07-安全演示详解.md) |

## 一眼看结果

| 维度 | AgentCore | EKS 自建 |
| --- | --- | --- |
| 安全演示（5 类攻击） | 全部拦截，可在 trace 回放 | 需自建 8 类沙箱组件 |
| 部署配置文件 | 6 个 | 18 个 |
| 首次部署耗时 | 约 9–13 分钟 | 约 23 分钟 |
| 示例月费用（每天 200 个任务，不含模型费） | 约 ¥198–518（按实际消耗计费） | 约 ¥1,716 起（常驻节点） |
| 节点运维 | 无 | 3 个节点，需持续打补丁 |

成本是按中国区公开单价和资源用量测算的示例，不是账单值。详见 [docs/00](docs/00-材料索引与使用指南.md) 的 2.2。

## 用到的 AgentCore 组件

| 组件 | 在 Demo 中的作用 |
| --- | --- |
| Runtime | 主 Agent 与子 Agent，每个会话一个独立 microVM |
| Code Interpreter | 在沙箱里执行模型生成的代码，网络隔离、无 AWS 角色 |
| Browser | 打开生成的页面，模拟落子并截图验收 |
| Gateway | 只暴露注册过的 4 个工具，入站 IAM 认证 |
| Identity | 托管模型 API Key，运行时才取，不落地 |
| Observability | 全链路 trace：Agent、工具、沙箱、浏览器、模型调用 |

## 目录

```
agents/common    配置（区域锁定）、Identity 取 Key、模型客户端、Gateway MCP 客户端（SigV4）、任务状态、推送、遥测
agents/main      主 Agent（AgentScope ReAct + 快速通道）与 Runtime 入口
agents/sub       子 Agent 流水线：生成 → 沙箱校验 → 修复 → 上传 → Browser 验收
agents/lambdas   Gateway 工具 Lambda、完成回调、WebSocket、超时巡检
agents/eks       EKS 对照组适配：SQS 派发与 worker、K8s Job + gVisor 沙箱
frontend         聊天页 index.html、对比面板 dashboard.html
infra/agentcore  基础栈模板、AgentCore 资源脚本、Dockerfile、一键部署与销毁、安全演示
infra/eks        EKS 对照组：集群配置、K8s 清单、IRSA 策略、一键部署与销毁
infra/deployer   部署角色：权限策略、创建、使用、删除脚本（只有 IAM 用户时使用）
infra/bench      压测、资产统计、对比数据生成
docs             价值总览、架构、安全对比、部署手册、演示脚本、FAQ、实测数据
tests            单元测试（全 mock）与集成测试（需真实模型端点）
```

## 快速开始

前提：AWS CLI v2 凭证、Docker buildx、Python 3.12，以及中国区宁夏账号。凭证推荐 SSO 或部署角色；只有 IAM 用户时，可用 `infra/deployer/create-deployer-role.sh` 创建部署角色，或加 `ALLOW_IAM_USER_KEYS=1` 直接部署，见 [docs/03](docs/03-部署手册.md) 第 1.2 节。

```bash
# 1. 安装依赖并跑单元测试（全 mock，不连云）
uv venv -p 3.12 .venv && uv pip install -p .venv/bin/python -r requirements-dev.txt
.venv/bin/pytest tests/ -q

# 2. 在 AgentCore Identity 创建 API Key 凭证提供方 overseas-bedrock-proxy，存入模型服务的密钥
#    （控制台创建即可，详见 docs/03 第 2.1 节）

# 3. 在 infra/agentcore/config.env（部署 EKS 时还有 infra/eks/config.env）填写模型地址与模型 ID
#    LLM_BASE_URL="https://<your-openai-compatible-endpoint>/v1"
#    LLM_MODEL=<模型 ID>

# 4. 部署 AgentCore 一侧（约 9–13 分钟）
#    只有 IAM 用户时：infra/deployer/with-deployer-role.sh agentcore-demo-deployer infra/agentcore/deploy.sh
infra/agentcore/deploy.sh

# 5. 可选：部署 EKS 对照组（首次约 23 分钟，会产生常驻费用）
infra/eks/deploy.sh
```

模型服务可以是任何 OpenAI Chat Completions 兼容的 HTTPS 端点，包括贵司自己的服务，不需要改代码。

## 销毁

破坏性操作，脚本会要求输入 `yes` 确认，不会删除 Identity 凭证提供方。

```bash
infra/eks/destroy.sh
infra/agentcore/destroy.sh
```

EKS 对照组的节点和 NAT 网关会持续计费，演示结束后请及时销毁。

## 说明

- 本项目是用于技术验证与演示的 PoC，不是生产方案。从 PoC 到生产需要补充的内容见 [docs/05](docs/05-常见问题与已知限制.md)。
- 中国区可用 6 个 AgentCore 组件：Runtime、Code Interpreter、Browser、Gateway、Identity、Observability。
- 使用海外模型服务时，Prompt 与生成内容会跨境传输；使用境内模型服务则不会。
- 代码与文档中不包含任何密钥。模型密钥只存放在 AgentCore Identity 中。
