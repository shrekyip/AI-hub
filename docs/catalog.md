# 往清单里加一种 agent、大脑或部署方式

向导读的是 `hub/catalog.json`，**只改这个文件，不用碰代码**。里面有四块：

| 块 | 含义 |
|---|---|
| `deployments` | 部署方式：本机 / 隧道 / 云服务器。`reaches_cloud` 表示云端 agent 能不能连到它 |
| `brains` | 统筹的大脑：Claude 订阅 / Claude API / OpenAI 兼容接口 / 不配。`presets` 是 OpenAI 兼容接口的预设（DeepSeek、OpenAI、自定义） |
| `modes` | 接入方式：定时任务 + 简单 HTTP、定时任务 + 脚本、常驻监听 + webhook 叫醒、常驻监听 + 你的命令、中枢直接调用模型接口 |
| `agents` | 具体的 agent 类型：选哪种接入方式、是否实际验证过、登记表模板 |

## 加一种新的 agent
在 `agents` 里加一项，例如：

```json
"my-bot": {
  "display": "我的机器人",
  "where": "cloud",
  "mode": "poll-curl",
  "alt_modes": ["listener"],
  "verified": false,
  "verified_note": "没有实测，按通用方式接入。",
  "registry": {"display": "我的机器人", "role": "做什么的", "capabilities": ["写作"], "skills": {}, "latency_min": 10, "max_parallel": 1}
}
```
- `where`：`cloud`（只能访问公网）、`desktop`、`server`、`internal`（由中枢直接调用模型接口）、`any`。选了本机方式却勾了 `cloud` 的 agent，向导会提醒它连不上。
- `mode`：默认的接入方式，必须是 `modes` 里有的；`alt_modes` 是可换的备选。
- `verified`：**只有你亲自跑通过才写 true**。写 false 时必须写 `verified_note`，向导会在接入说明和提醒里明确标出"未验证"。
- `registry`：这个 agent 在中枢里的初始登记（显示名、能力、成本）；也可以用 `seed` 引用 `registry.seed.json` 里已有的一项。
- 由中枢直接调用模型的（`mode` 是 `internal-worker`），还要写 `worker_preset`，指向 `brains.openai-compatible.presets` 里的一项。

## 加一个大脑预设
在 `brains.openai-compatible.presets` 里加一项：`base`（https 接口地址，中枢会在后面拼上 `/chat/completions`）、`model`、`key_env`（放 key 的环境变量名）、`price_in` / `price_out`（美元 / 百万 token）。模型名和价格请以服务商官方文档为准。

## 加一种新的接入方式
接入方式本身需要一份说明模板，写在 `scripts/hub-init.py` 的 `guide()` 里。如果你的 agent 能用现有的五种之一接入，不需要改代码。
