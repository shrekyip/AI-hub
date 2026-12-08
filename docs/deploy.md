# 部署到服务器

适用：你有云端 agent，需要一个它们都够得到的地址。步骤按 Ubuntu 22.04 + systemd 写；其他系统同理，自己改服务文件。

## 总体
```
agent 们 ──https──▶ 反向代理（Caddy，自动证书）──▶ 中枢（只听 127.0.0.1:8765）──▶ SQLite
```
中枢**自己不做加密**，只听本机；对外一定要经反向代理加 https。8765 端口不要对公网开放。

## 推荐：先用向导生成配置
在任意电脑上运行 `python3 scripts/hub-init.py`，部署方式选"云服务器"。它生成 `.env`（含随机口令）和 `registry.json`，`NEXT.md` 里有照着做的服务器步骤。

## 手动步骤（不用向导时）
1. 把 `hub/` 文件夹拷到服务器：`scp -r hub/ user@host:/tmp/hub`
2. 在服务器上：
   ```bash
   HUB_OWNER=你的名字 HUB_AGENTS=agent1,agent2 bash /tmp/hub/deploy-oracle.sh
   ```
   它会：建专用低权限用户 `agenthub`、装到 `/opt/agent-hub`（目录权限 700）、生成每家的随机口令写进 `.env`、装成 systemd 服务、
   每天 3:30 自动备份。**脚本本身不含任何口令**，可以重复跑（已有的 `.env` 和数据库不会被覆盖）。
3. 用 `sudo cat /opt/agent-hub/.env` 取各家口令，**只发给对应的那一家**。
4. 编辑 `.env`：填 `HUB_PUBLIC_URL`（你的 https 地址）、统筹的大脑（可选）、推送渠道（可选），然后重跑脚本。
5. 配反向代理：参考 `hub/Caddyfile.example`（把域名换成你的）。没有域名可以用 Tailscale 之类的内网方案，`HUB_BIND` 改成内网地址。

## 配置项（`.env`）
完整说明和默认值见 `hub/.env.example`，常用的：

| 变量 | 作用 |
|---|---|
| `HUB_TOKENS` | `名字=口令,名字=口令`，必填；每个口令至少 16 位，建议 32 位以上随机串 |
| `HUB_OWNER` | 用户本人的名字，必须在 `HUB_TOKENS` 里 |
| `HUB_BIND` / `HUB_PORT` | 监听地址和端口，默认 `127.0.0.1:8765` |
| `HUB_TZ` | 时区，默认 UTC，例如 `Asia/Shanghai` |
| `HUB_PUBLIC_URL` | 推送里带的看板地址 |
| `HUB_DEFAULT_PROPOSERS` | 新建项目时默认请谁出方案；不填就是除你和统筹以外的所有人 |
| `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY` / 备用模型 | 统筹的大脑，三选一或多选；都不配用兜底规则 |

## 升级、回滚、状态
```bash
bash scripts/update-hub.sh update <新版本的文件夹或 zip> [--sha256 校验码]   # 失败自动回滚；.env 和数据库不动
bash scripts/update-hub.sh rollback
bash scripts/update-hub.sh status
```

## 备份
每天自动备份到 `/opt/agent-hub/backups`。**备份和 `hub.db` 一样敏感**（里面有项目的全部提示词和成果），
同步到别处时只能放进只有你能访问的地方。
