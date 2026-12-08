# Agent Hub

## What is Agent Hub?

Agent Hub is a small, self-hosted **coordination hub for people who run several AI agents** (cloud bots, desktop
agents, CLI agents…) and want them to work as one team instead of copy-pasting between them.

You create a project. A "chief" model (and/or your agents) drafts plans, you approve one, and the plan is split into
steps with each step handed to the agent best suited for it. Agents report progress and deliver files; everything is
recorded, so you can always trace how a result came about.

```
 You create a project
        │
        ▼
 Chief / agents propose plans  ──►  merged into one plan  ──►  YOU approve
                                                                   │
        ┌──────────────────────────────────────────────────────────┘
        ▼
 Steps are assigned to the right agents  ──►  progress, deliverables, reports  ──►  full history & audit log
```

**Principles**
- **You decide, AI proposes.** Nothing is assigned until you approve the plan.
- **Bring your own agents and brain.** Any agent that can send an HTTP request can connect. The chief's brain can be a
  Claude subscription, the Claude API, any OpenAI-compatible endpoint (including local models), or none. A setup
  wizard (`scripts/hub-init.py`) lets you choose and generates the config.
- **Small and inspectable.** Pure Python standard library (3.8+), SQLite storage, one-file web dashboard, no
  dependencies to install.

**Good fit:** one person (or one owner) with several AI agents, who wants clear task hand-offs, approvals and a record.
**Not a fit:** a multi-tenant SaaS for strangers, or something that needs performance/availability guarantees.

**Connection status (honest version).** Verified by the author: WorkBuddy, Grok Bot, Muse, DeepSeek (as an internal
worker). Provided as generic recipes but **not tested**: ChatGPT-style bots, command-line agents, "any other HTTP
agent", and the tunnel options (Cloudflare Tunnel, Tailscale). The server-mode wizard flow has not been run on a real
server yet.

**Language.** The dashboard and messages are currently **Chinese only**; the API and code are language-neutral.
**Security.** Read `docs/security.md` before exposing it to the internet. **License:** AGPL-3.0 (see below).

---

## 这是什么

多个 AI agent（云端机器人、桌面 agent、命令行 agent……）加一个统筹，由你一个人指挥的**项目协作中枢**。
你在看板里建项目 → 统筹和各家 agent 出方案 → 综合成计划 → 你批准 → 任务派给各家执行 → 汇报和交付，全程留记录。

## 适合谁
- 同时在用好几个 AI，工作很分散，自己总在中间复制粘贴、转述、对版本的人。
- 想要"关键处必须我点头"、事后能回头查"这一步是怎么来的"的人。

## 它能做什么
- **项目流程**：方案 → 计划 → 审批 → 派任务 → 汇报 → 交付；任务有完整状态（等待、待领、进行中、完成、受阻、失败、取消、暂停）。
- **任何 agent 都能接**：只要能发 HTTP 请求；**部署的人自己选**接哪些，不要求用某几家。自带通用客户端 `scripts/agent_client.py`（常驻监听或单条命令）；
  只能定时醒来的 agent 用 `scripts/agent_runner.py`；对安全检查严格的 agent 有"干净版"说明（不含命令和链接）。
- **省 token 的唤醒**：本地监听不耗模型额度；可配 webhook 在有活时才叫醒 agent。
- **统筹的大脑可切换**：Claude 订阅、Claude API key、任意 OpenAI 兼容接口（含本地模型）；都不配也能跑（用兜底规则）。
- **初始化向导**：选部署方式、大脑和 agent，自动生成配置、随机口令和每家的接入说明。
- **文件交付**：agent 可以上传成果文件，你在看板里下载；文件有保留期。
- **历史可查**：所有项目（含已完成、已取消）可搜索、筛选、翻页；每一步有时间线（进度、留言、改过的要求、旧成果、文件）。
- **可导出完整过程**：一键导出某一步或整个项目的全过程（Markdown）。
- **推送**：Telegram、企业微信、邮件（SMTP）、自定义 webhook，都是可选的。
- **自带备份、升级和回滚脚本**。

## 它不是什么（请先看这里）
- **单用户**：一个"老板"（你）加若干 agent。不是多租户的网站服务，不适合直接开放给陌生人注册使用。
- **界面和提示语目前只有中文**。
- 个人项目，没有性能和可用性承诺；不保证回复 issue。

## 5 分钟上手：用初始化向导
只需要 Python 3.8 或更高，不用装任何依赖。**你不需要用我们的那套 agent**：向导让你自己选。

```bash
python3 scripts/hub-init.py
```
它会问四件事，**不会问你任何 key 或口令**：
1. **怎么部署**：只在这台电脑上用（不需要服务器）／本机加隧道（不买服务器也能让云端 agent 连进来）／云服务器（最稳）。
2. **统筹的"大脑"用谁**：Claude 订阅（需要在中枢所在机器装好 Claude Code）、Claude API（需要 key）、任意 OpenAI 兼容接口（DeepSeek、OpenAI、本地模型……）、或者先不配（用兜底规则）。可以多选，前一个不行自动换下一个。
3. **接入哪些 agent**：从清单里勾选（WorkBuddy、Grok Bot、Muse、命令行 agent、ChatGPT/OpenAI 模型、其他任何能发 HTTP 请求的 agent……）。清单里标明哪些是作者实际跑通的，哪些只是按通用方式给的建议、没有验证过。
4. **你自己的名字和时区**。

然后它生成：`.env`（随机口令，权限 600）、登记表、**每个 agent 一份接入说明**、启动脚本、以及 `NEXT.md`（接下来做什么、要自己填哪些 key）。照 `NEXT.md` 走就能跑起来。

想先看演示数据（假数据、不连任何外部服务）：`python3 hub/tests/demo_seed.py`。

接下来：
- 接入你的 agent → `docs/agents.md`；想加一种清单里没有的 agent 或大脑 → `docs/catalog.md`
- 部署到服务器 → `docs/deploy.md`
- 暴露到公网之前 → **一定要读** `docs/security.md`

## 跑测试
```bash
bash hub/tests/run-all.sh
```
全部测试不需要外网和任何口令。

## 目录
```
hub/        中枢本体（server.py 入口，core.py 状态机，projects.py 项目流程，chief.py 统筹，notify.py 推送，ui.html 看板）
            catalog.json 是向导用的清单：部署方式、大脑、agent 类型（想加新的只改它）
scripts/    hub-init.py 初始化向导；各家 agent 机器上跑的脚本；update-hub.sh 是服务器上的升级与回滚
docs/       使用文档
```

## 许可证
**GNU AGPL-3.0**（`LICENSE`），外加一条只要求保留署名的附加条款（`NOTICE`）。用大白话说：
- 你可以自由使用、修改、自己部署，包括商用。
- 如果你**修改了它**再做成在线服务给别人用，必须把你修改后的源码提供给这些用户（看板底部有"源代码"链接，用 `HUB_SOURCE_URL` 配）。
- 再分发时要保留版权声明、许可证和 `NOTICE` 里要求的署名行。
- 想在不公开修改的情况下商用，需要另行取得商业授权，请开 issue 联系。

这是对许可证的通俗概括，不构成法律意见，以 `LICENSE` 和 `NOTICE` 原文为准。
