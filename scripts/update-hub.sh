#!/bin/bash
# Agent Hub 服务器端升级 / 回滚 / 紧急切换大脑。在 Oracle 主机上跑，不含任何口令。
#
#   update-hub.sh update <发布包.zip 或 解压后的文件夹> [--sha256 校验码] [--force] [--test]
#       升级：核对校验码 → 语法检查 → 临时端口冒烟启动 → 有人在干活就先停下 → 备份 → 安装 → 健康检查；
#       任何一步失败自动回滚到升级前的版本。.env 和数据库不会被改。
#   update-hub.sh rollback            回到上一次升级前的版本
#   update-hub.sh snapshot            现在就给当前版本留一份备份（代码 + .env），作为回滚点
#   update-hub.sh status              版本、服务状态、大脑线路、正在干活的任务数
#   update-hub.sh chief <选项>         紧急切换统筹用的大脑，立刻生效，不用重启：
#                                     auto / cli / api / off / m:<备用模型名>（例如 m:deepseek）
#   update-hub.sh chief               查看当前选择
set -uo pipefail
DST=${HUB_DST:-/opt/agent-hub}   # 测试时可改；正式环境不用设
REL="$DST/releases"
PORT_TEST=${HUB_SMOKE_PORT:-18999}
say() { echo "[update-hub] $*"; }
die() { echo "[update-hub] 出错：$*" >&2; exit 1; }
need_sudo() { sudo -n true 2>/dev/null || sudo true || die "需要 sudo"; }
dbq() { sudo -u agenthub python3 - "$@"; }   # 数据库在 700 目录里，只有 agenthub 能读

hub_version() { sudo grep -m1 '^VERSION' "$DST/core.py" 2>/dev/null | sed 's/.*"\(.*\)".*/\1/'; }
health() {
  local bind; bind=$(sudo grep -E '^HUB_BIND=' "$DST/.env" 2>/dev/null | tail -1 | cut -d= -f2); bind=${bind:-127.0.0.1}
  local i; for i in 1 2 3 4 5 6 7 8; do
    curl -fsS --max-time 3 "http://$bind:${HUB_HEALTH_PORT:-8765}/health" >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
busy_tasks() {
  dbq "$DST/hub.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
print(c.execute("SELECT COUNT(*) FROM tasks WHERE status='doing'").fetchone()[0])
PY
}
chief_setting() {
  dbq "$DST/hub.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
r = c.execute("SELECT v FROM kv WHERE k='chief_backend'").fetchone()
print(r[0] if r else "（看板没改过，按 .env 的 HUB_CHIEF_BACKEND，默认 auto）")
PY
}
env_names() {  # 只看有没有，不显示值
  local n; for n in CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY HUB_CHIEF_MODELS HUB_CHIEF_BACKEND; do
    if sudo grep -Eq "^$n=.+" "$DST/.env" 2>/dev/null; then echo "  $n：已配"; else echo "  $n：没配"; fi
  done
}

# 注意：$DST 是 700、属主 agenthub，普通用户连目录都列不出来。凡是带通配符（*）或要判断文件在不在的地方，
# 必须整段交给 sudo bash -c 去展开，不能写成 sudo cp "$DST"/*.py（那个 * 是当前用户展开的，会展开失败）。
list_releases() { sudo bash -c 'ls -1d "$1"/* 2>/dev/null' _ "$REL"; }

take_snapshot() {  # $1 = 快照文件夹名。拷代码和 .env（只拷，不改）。失败就返回非 0，调用方必须停下
  sudo bash -c '
    set -e
    mkdir -p "$2"
    cp "$1"/*.py "$1/ui.html" "$1/registry.seed.json" "$2/"
    if [ -f "$1/.env" ]; then cp -p "$1/.env" "$2/env.bak"; chmod 600 "$2/env.bak"; fi
    n=$(ls "$2"/*.py | wc -l)
    [ "$n" -ge 5 ]
  ' _ "$DST" "$REL/$1" || return 1
}

restore_from() {  # $1 = releases 里的某个文件夹（只恢复代码，.env 和数据库不动）
  local d="$1"
  sudo bash -c '[ -d "$1" ] && ls "$1"/*.py >/dev/null 2>&1' _ "$d" || die "没有可回滚的版本（找不到或里面没有文件）：$d"
  sudo bash -c 'cp "$1"/*.py "$1/ui.html" "$1/registry.seed.json" "$2/"' _ "$d" "$DST" || die "恢复文件失败"
  sudo chown -R agenthub:agenthub "$DST"
  sudo systemctl restart agent-hub
  if health; then say "已回到 $(basename "$d")，服务正常。"; else die "回滚后服务仍没起来：sudo journalctl -u agent-hub -n 40"; fi
}

cmd_status() {
  need_sudo
  echo "版本：$(hub_version)"
  echo "服务：$(sudo systemctl is-active agent-hub)"
  if health; then echo "健康检查：通过"; else echo "健康检查：没通过"; fi
  echo "正在干活的任务：$(busy_tasks)"
  echo "统筹大脑的选择：$(chief_setting)"
  echo "凭证（只显示有没有）："; env_names
  echo "可回滚的版本：$(list_releases | xargs -r -n1 basename | tail -3 | tr '\n' ' ')"
}

cmd_chief() {
  need_sudo
  if [ $# -eq 0 ]; then echo "当前：$(chief_setting)"; return 0; fi
  local v="$1"
  case "$v" in
    auto|cli|api|off) ;;
    m:*) [[ "$v" =~ ^m:[a-z0-9_-]+$ ]] || die "备用模型名只能是字母数字和 - _，例如 m:deepseek" ;;
    *) die "只能是 auto / cli / api / off / m:<名字>" ;;
  esac
  dbq "$DST/hub.db" "$v" <<'PY' || die "写入失败"
import sqlite3, sys
c = sqlite3.connect(sys.argv[1], timeout=15)
c.execute("INSERT INTO kv (k,v) VALUES ('chief_backend',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (sys.argv[2],))
c.commit()
PY
  say "已切换为 $v，中枢下一次调用就按这个走（不用重启）。想确认：打开看板“团队”页，或跑 status。"
  say "提醒：如果这是 m:<名字>，它必须已经在 .env 的 HUB_CHIEF_MODELS 里登记，并且对应的 key 已配；没配的话看板上会显示“没配好”，统筹退回兜底规则。"
}

cmd_snapshot() {
  need_sudo
  local stamp; stamp="$(date +%Y%m%d-%H%M%S)-v$(hub_version)-manual"
  take_snapshot "$stamp" || die "备份失败"
  say "已备份当前版本到 $REL/$stamp（代码和 .env；数据库有每天 3:30 的自动备份，也可以手动：sudo -u agenthub python3 $DST/backup.py $DST/hub.db $DST/backups）"
}

cmd_rollback() {
  need_sudo
  local last; last=$(list_releases | tail -1)
  [ -n "$last" ] || die "还没有升级过，没有可回滚的版本"
  say "回滚到 $(basename "$last")"
  restore_from "$last"
}

cmd_update() {
  need_sudo
  local src="" sha="" force=0 runtests=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --sha256) sha="${2:-}"; shift 2 ;;
      --force) force=1; shift ;;
      --test) runtests=1; shift ;;
      *) src="$1"; shift ;;
    esac
  done
  [ -n "$src" ] || die "用法：update-hub.sh update <发布包.zip 或 文件夹> [--sha256 校验码] [--force] [--test]"
  [ -e "$src" ] || die "找不到 $src"
  WORK=$(mktemp -d /tmp/hub-update.XXXXXX)
  local work="$WORK"
  trap '[ -n "${WORK:-}" ] && rm -rf "$WORK"' EXIT   # 不能写 "$work"：它是函数里的局部变量，退出时已经不存在（set -u 会报 unbound variable）

  if [ -f "$src" ]; then
    if [ -n "$sha" ]; then
      local got; got=$(sha256sum "$src" | cut -d' ' -f1)
      [ "$got" = "$sha" ] || die "校验码对不上（期望 $sha，实际 $got）。文件可能传坏了或被改过，先别装。"
      say "校验码一致。"
    else
      say "没给 --sha256，跳过校验（建议每次都核对我给的校验码）。"
    fi
    command -v unzip >/dev/null || die "需要 unzip：sudo apt-get install -y unzip"
    unzip -q "$src" -d "$work/x" || die "解压失败"
    src="$work/x"
  elif [ -n "$sha" ]; then
    say "给的是文件夹，--sha256 不适用，忽略。"
  fi
  local newhub; newhub=$(find "$src" -maxdepth 3 -type f -name server.py -path '*hub*' | head -1 | xargs -r dirname)
  [ -n "$newhub" ] && [ -f "$newhub/core.py" ] && [ -f "$newhub/deploy-oracle.sh" ] || die "没找到 hub 文件夹（里面要有 server.py、core.py、deploy-oracle.sh）"
  local newver; newver=$(grep -m1 '^VERSION' "$newhub/core.py" | sed 's/.*"\(.*\)".*/\1/')
  local oldver; oldver=$(hub_version)
  say "当前 ${oldver:-未安装} → 新版 $newver"

  say "1/6 语法检查"
  python3 -m py_compile "$newhub"/*.py || die "有 Python 文件语法错误，没动服务器上的任何东西"
  rm -rf "$newhub/__pycache__"

  say "2/6 冒烟：用临时端口和空数据库启动新版，看能不能起来"
  local sdb="$work/smoke.db"
  ( cd "$newhub" && HUB_TOKENS="smoke=smoke-token-0123456789abcdef,owner=smoke-token-fedcba9876543210" HUB_OWNER=owner \
      HUB_DB="$sdb" HUB_PORT=$PORT_TEST HUB_BIND=127.0.0.1 HUB_DEV=1 exec python3 server.py >"$work/smoke.log" 2>&1 ) &
  echo $! >"$work/smoke.pid"
  local ok=0 i; for i in 1 2 3 4 5 6 7 8 9 10; do
    curl -fsS --max-time 2 "http://127.0.0.1:$PORT_TEST/health" >/dev/null 2>&1 && { ok=1; break; }; sleep 1
  done
  kill "$(cat "$work/smoke.pid")" 2>/dev/null; wait 2>/dev/null
  [ $ok -eq 1 ] || { tail -20 "$work/smoke.log"; die "新版在临时环境里就起不来，没动服务器上的任何东西"; }
  find "$newhub" -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null

  if [ $runtests -eq 1 ]; then
    say "3/6 跑全部测试（几分钟）"
    ( cd "$(dirname "$newhub")" && bash hub/tests/run-all.sh ) || die "测试没全过，没动服务器上的任何东西"
  else
    say "3/6 跳过完整测试（想跑就加 --test）"
  fi

  say "4/6 看有没有人正在干活"
  local busy; busy=$(busy_tasks 2>/dev/null || echo "?")
  if [ "$busy" != "0" ] && [ $force -eq 0 ]; then
    die "现在有 $busy 个任务在执行，重启会打断它们。等做完再升级，或者确认可以打断就加 --force"
  fi

  say "5/6 备份当前版本、数据库和 .env"
  local stamp; stamp="$(date +%Y%m%d-%H%M%S)-v${oldver:-none}"
  take_snapshot "$stamp" || die "备份旧版本失败，没动服务器上的任何东西（没有备份就不升级）"
  sudo -u agenthub python3 "$DST/backup.py" "$DST/hub.db" "$DST/backups" || say "提醒：数据库备份没成功（继续，因为每天 3:30 也有自动备份）"
  # 只留最近 5 份旧版本
  sudo bash -c 'ls -1d "$1"/* 2>/dev/null | head -n -5 | xargs -r rm -rf' _ "$REL"

  say "6/6 安装并重启"
  if ! bash "$newhub/deploy-oracle.sh"; then
    say "安装脚本报错，自动回滚…"
    restore_from "$REL/$stamp"
    die "升级失败，已回到 ${oldver:-旧版}。"
  fi
  if ! health; then
    say "新版起来了但健康检查没过，自动回滚…"
    restore_from "$REL/$stamp"
    die "升级失败，已回到 ${oldver:-旧版}。"
  fi
  say "升级完成：$(hub_version)，健康检查通过。"
  say "统筹大脑的选择：$(chief_setting)"
  echo "凭证（只显示有没有）："; env_names
  say "出问题想退回：bash $0 rollback"
}

case "${1:-}" in
  update) shift; cmd_update "$@" ;;
  rollback) cmd_rollback ;;
  snapshot) cmd_snapshot ;;
  status) cmd_status ;;
  chief) shift; cmd_chief "$@" ;;
  *) sed -n '2,17p' "$0"; exit 1 ;;
esac
