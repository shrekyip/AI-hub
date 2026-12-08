#!/bin/bash
# 在 Oracle 主机上跑：把中枢装成系统服务（专用低权限用户、只听本机、每天备份）。
# 先在自己电脑上把 hub 文件夹拷上去：scp -r hub/ ubuntu@<主机>:/tmp/hub   再 ssh 上去跑：bash /tmp/hub/deploy-oracle.sh
# 可以重复跑：已有的 .env 和数据库不会被覆盖。脚本不含任何口令。
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DST=/opt/agent-hub
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' || { echo "需要 Python 3.8 以上"; exit 1; }
id agenthub >/dev/null 2>&1 || sudo useradd --system --home "$DST" --shell /usr/sbin/nologin agenthub
sudo mkdir -p "$DST/backups"
# 用通配符拷：以后新增 .py 模块不会再被漏掉（v1.4.3 新增的 nextjob.py 就是被旧的固定清单漏了）
sudo cp "$SRC"/*.py "$SRC"/ui.html "$SRC"/registry.seed.json "$DST/"
# 已有 .env 时先留一份带时间的备份，万一被改坏能原样恢复
# 注意：$DST 是 700、属主 agenthub，普通用户进不去，判断文件在不在必须用 sudo test，否则永远当成"不存在"而把 .env 重新生成
sudo test -f "$DST/.env" && sudo cp -p "$DST/.env" "$DST/.env.bak-$(date +%Y%m%d-%H%M%S)"
sudo cp "$SRC/agent-hub.service" /etc/systemd/system/
if ! sudo test -f "$DST/.env"; then
  sudo cp "$SRC/.env.example" "$DST/.env"
  # 名字可以用环境变量改：HUB_OWNER=你的名字 HUB_AGENTS=a,b,c bash deploy-oracle.sh（默认 owner 和 agent1,agent2）
  OWNER_NAME=${HUB_OWNER:-owner}
  AGENT_NAMES=${HUB_AGENTS:-agent1,agent2}
  TOKENS=$(NAMES="$AGENT_NAMES,$OWNER_NAME" python3 -c "import os,secrets; print(','.join(f'{n.strip()}={secrets.token_urlsafe(32)}' for n in os.environ['NAMES'].split(',') if n.strip()))")
  sudo sed -i "s|^HUB_TOKENS=.*|HUB_TOKENS=$TOKENS|" "$DST/.env"
  sudo sed -i "s|^HUB_OWNER=.*|HUB_OWNER=$OWNER_NAME|" "$DST/.env"
  echo "口令已写进 $DST/.env。用 sudo cat $DST/.env 查看，每家只给它自己那一个，别整行贴出去。"
  echo "接下来编辑 $DST/.env：填 HUB_PUBLIC_URL、统筹用的大脑（订阅令牌 / API key / 备用模型，至少一个）、推送渠道，然后重跑这个脚本。"
fi
sudo chown -R agenthub:agenthub "$DST"
sudo chmod 600 "$DST/.env"
sudo chmod 700 "$DST"
# 每天 3:30 备份一次
echo "30 3 * * * agenthub /usr/bin/python3 $DST/backup.py $DST/hub.db $DST/backups >/dev/null 2>&1" | sudo tee /etc/cron.d/agent-hub-backup >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable agent-hub >/dev/null
sudo systemctl restart agent-hub
sleep 2
BIND=$(sudo grep -E '^HUB_BIND=' "$DST/.env" | tail -1 | cut -d= -f2)
BIND=${BIND:-127.0.0.1}
if curl -fsS "http://$BIND:8765/health"; then echo; echo "中枢起来了（监听 $BIND:8765）。"; else echo "没起来，看日志：sudo journalctl -u agent-hub -n 30"; exit 1; fi
echo "下一步：按 Caddyfile.example 配 https；Oracle 安全列表只放行 443 和 80，不要放行 8765。"
echo "换口令：改 $DST/.env 里对应那一段，sudo systemctl restart agent-hub，再把新口令发给那一家。"
