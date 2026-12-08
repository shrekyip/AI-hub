#!/usr/bin/env python3
"""Agent Hub v1.4 — 核心：配置、数据库、认人、事件、任务状态机。

只用 Python 标准库。这个文件不碰网络，全部是确定性的规则：
谁能动哪个任务、任务怎么流转、事件发给谁。Claude（chief.py）和推送（notify.py）
都只能通过这里的函数改数据，所以它们出错也越不过这里的权限检查。

v1.4 相对 v1.3 的模型变化（详见说明文档第 3 节）：
  - 一个任务只有一个负责人、一种状态。并行、合并、审批不再塞进任务内部的 steps，
    而是用任务之间的依赖（depends_on）表达。v1.3 的 steps 写法仍然接受，
    建任务时自动拆成一串带依赖的任务（一条“流水线”）。
  - 所有写操作都在 BEGIN IMMEDIATE 事务 + 进程内写锁里完成，不再有读后覆盖。
  - 审批只能由用户本人（HUB_OWNER）点，agent 不能给自己或别人放行。
"""
import ipaddress
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

VERSION = "1.5.0"
HERE = os.path.dirname(os.path.abspath(__file__))


def env_int(k, d):
    try:
        return int(os.environ.get(k, d))
    except ValueError:
        raise SystemExit(f"配置错误：{k} 得是整数")


PORT = env_int("HUB_PORT", 8765)
BIND = os.environ.get("HUB_BIND", "127.0.0.1")


def _parse_proxies(raw):
    """HUB_TRUSTED_PROXIES：哪些来源地址是自己的反向代理（只信它们带来的 X-Forwarded-For）。"""
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            raise SystemExit(f"配置错误：HUB_TRUSTED_PROXIES 里的 {part!r} 不是 IP 或网段")
    return nets


TRUSTED_PROXIES = _parse_proxies(os.environ.get("HUB_TRUSTED_PROXIES", "127.0.0.1,::1"))


def is_trusted_proxy(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip.version == n.version and ip in n for n in TRUSTED_PROXIES)
DB_PATH = os.environ.get("HUB_DB", os.path.join(HERE, "hub.db"))
OWNER = os.environ.get("HUB_OWNER", "owner").strip() or "owner"
# 源码地址：AGPL 要求把修改过的版本的源码提供给通过网络使用它的人；填了这里，看板底部就会出现“源代码”链接（只认 http/https）
SOURCE_URL = (os.environ.get("HUB_SOURCE_URL", "").strip() if os.environ.get("HUB_SOURCE_URL", "").strip().lower().startswith(("http://", "https://")) else "")
DEFAULT_PROPOSERS = [x.strip() for x in os.environ.get("HUB_DEFAULT_PROPOSERS", "").split(",") if x.strip()]  # 新建项目时默认请谁出方案；不配就是除老板和统筹外的所有人
DEV = os.environ.get("HUB_DEV", "") == "1"
OFFLINE_SEC = env_int("HUB_OFFLINE_SEC", 300)
NUDGE_SEC = env_int("HUB_NUDGE_SEC", 900)
ESCALATE_SEC = env_int("HUB_ESCALATE_SEC", 1800)
LEASE_SEC = env_int("HUB_LEASE_SEC", 3600)
WATCHDOG_SEC = env_int("HUB_WATCHDOG_SEC", 60)
MAX_HANDOFFS = env_int("HUB_MAX_HANDOFFS", 10)
MAX_RETRIES = env_int("HUB_MAX_RETRIES", 2)
MAX_BODY = env_int("HUB_MAX_BODY", 1_000_000)
RESULT_MAX_CHARS = env_int("HUB_RESULT_MAX_CHARS", 150_000)
AGENT_TASKS_PER_HOUR = env_int("HUB_AGENT_TASKS_PER_HOUR", 60)
IDEM_KEEP_DAYS = env_int("HUB_IDEM_KEEP_DAYS", 30)  # 只有重放缓存会清；事件、访问记录、通知、调用记录、历史版本都永久保留
PUBLIC_URL = os.environ.get("HUB_PUBLIC_URL", "").rstrip("/")
TZ_NAME = os.environ.get("HUB_TZ", "UTC")
# 命中这些词的任务（发布、花钱、对外发消息）在开工前自动加一道用户放行
GATED_KEYWORDS = [w.strip().lower() for w in os.environ.get(
    "HUB_GATED_KEYWORDS",
    "发布,上传,上线,群发,发送邮件,发邮件,付款,支付,下单,购买,投放,转账,签约,报价,"
    "publish,upload,deploy,release,post to,send email,pay,purchase,checkout,order"
).split(",") if w.strip()]

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,23}$")
CHIEF = "claude"
TASK_STATUSES = ("waiting", "pending", "doing", "done", "blocked", "failed", "cancelled", "paused")
TERMINAL = ("done", "cancelled")

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(TZ_NAME)
except Exception:  # noqa: BLE001 - 没有时区库就退回 UTC，日程照常算
    TZ = timezone.utc


class HubError(Exception):
    def __init__(self, status, msg, **extra):
        super().__init__(msg)
        self.status, self.msg, self.extra = status, msg, extra


# ---------------------------------------------------------------- 口令
def parse_tokens():
    """HUB_TOKENS=名字=口令,名字=口令。写错直接拒绝启动，不悄悄丢掉。"""
    out = {}
    raw = os.environ.get("HUB_TOKENS", "") or ""
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "=" not in pair:
            raise SystemExit(f"配置错误：HUB_TOKENS 里有一段没有等号：{pair[:12]}…")
        k, v = pair.split("=", 1)
        k, v = k.strip(), v.strip()
        if not NAME_RE.match(k):
            raise SystemExit(f"配置错误：HUB_TOKENS 里的名字 {k!r} 不合规（小写字母开头，只能小写字母、数字、-、_）")
        if k == CHIEF:
            raise SystemExit(f"配置错误：{CHIEF} 是中枢内置的名字，不能配口令")
        if len(v) < 16 and not DEV:
            raise SystemExit(f"配置错误：{k} 的口令太短（至少 16 位）")
        if v in out.values():
            raise SystemExit("配置错误：有两家用了同一个口令")
        out[k] = v
    return out


TOKENS = parse_tokens()


def parse_workers():
    """HUB_WORKERS=deepseek,…：由中枢内部执行文字任务的 agent（用 HUB_CHIEF_MODELS 里同名的备用模型，不需要口令）。
    默认空，不设就没有这个功能。写错直接拒绝启动。"""
    out = []
    for name in (os.environ.get("HUB_WORKERS", "") or "").split(","):
        name = name.strip()
        if not name:
            continue
        if not NAME_RE.match(name):
            raise SystemExit(f"配置错误：HUB_WORKERS 里的名字 {name!r} 不合规（小写字母开头，只能小写字母、数字、-、_）")
        if name in (CHIEF, OWNER) or name in TOKENS:
            raise SystemExit(f"配置错误：HUB_WORKERS 里的 {name} 已经是别的角色（统筹、用户本人或有口令的 agent）")
        if name not in out:
            out.append(name)
    return tuple(out)


WORKERS = parse_workers()


def check_config():
    if not TOKENS:
        raise SystemExit("拒绝启动：没配 HUB_TOKENS。v1.4 没有无口令模式。")
    if OWNER not in TOKENS:
        raise SystemExit(f"拒绝启动：HUB_TOKENS 里没有用户本人 {OWNER} 的口令（HUB_OWNER={OWNER}）")


def who_is(token):
    """按口令认人，常数时间比较。认不出返回 None。"""
    if not token:
        return None
    found = None
    for name, t in TOKENS.items():
        if hmac.compare_digest(token.encode(), t.encode()):
            found = name
    return found


# ---------------------------------------------------------------- 时间 / JSON
def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def now_s():
    return iso(now())


def parse_t(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def J(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def L(s, default):
    if s is None or s == "":
        return default
    try:
        v = json.loads(s)
    except (ValueError, TypeError):
        return default
    return v if isinstance(v, type(default)) else default


# ---------------------------------------------------------------- 入参校验
def s_str(v, name, maxlen, required=False, default=""):
    if v is None:
        v = default
    if not isinstance(v, str):
        raise HubError(400, f"{name} 得是字符串")
    v = v.strip()
    if required and not v:
        raise HubError(400, f"{name} 必填")
    if len(v) > maxlen:
        raise HubError(413, f"{name} 太长了（{len(v)} 字，上限 {maxlen}）")
    return v


def s_num(v, name, lo, hi, default=None):
    if v is None or v == "":
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise HubError(400, f"{name} 得是数字（不要带单位或百分号）")
    if not (lo <= v <= hi):
        raise HubError(400, f"{name} 超范围（{lo} 到 {hi}）")
    return v


def s_list(v, name, maxn, maxlen=300):
    if v is None:
        return []
    if not isinstance(v, list):
        raise HubError(400, f"{name} 得是列表")
    if len(v) > maxn:
        raise HubError(413, f"{name} 太多了（上限 {maxn} 项）")
    out = []
    for x in v:
        if not isinstance(x, str):
            raise HubError(400, f"{name} 里每一项都得是字符串")
        x = x.strip()
        if len(x) > maxlen:
            raise HubError(413, f"{name} 里有一项太长")
        if x:
            out.append(x)
    return out


def s_id(v, name="id"):
    if not isinstance(v, str) or not ID_RE.match(v):
        raise HubError(400, f"{name} 只能用字母、数字、点、横线、下划线，最长 64 位")
    return v


# ---------------------------------------------------------------- 数据库
SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
  name TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'agent', display TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT '', capabilities TEXT NOT NULL DEFAULT '[]',
  skills TEXT NOT NULL DEFAULT '{}', bots TEXT NOT NULL DEFAULT '[]',
  cost TEXT NOT NULL DEFAULT '{}', via TEXT NOT NULL DEFAULT '[]', notes TEXT NOT NULL DEFAULT '',
  max_parallel INTEGER NOT NULL DEFAULT 2,
  latency_min INTEGER NOT NULL DEFAULT 5,
  last_seen TEXT, event_cursor INTEGER NOT NULL DEFAULT 0, cursor_init INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'project', title TEXT NOT NULL,
  brief TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'proposing',
  created_by TEXT NOT NULL, manager TEXT NOT NULL DEFAULT 'claude',
  deadline TEXT, budget_usd REAL, constraints TEXT NOT NULL DEFAULT '',
  autonomy TEXT NOT NULL DEFAULT 'gated', proposers TEXT NOT NULL DEFAULT '[]',
  propose_deadline TEXT, plan TEXT NOT NULL DEFAULT '{}', plan_hash TEXT NOT NULL DEFAULT '',
  plan_status TEXT NOT NULL DEFAULT '', feedback TEXT NOT NULL DEFAULT '',
  flags TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  last_progress_at TEXT
);
CREATE TABLE IF NOT EXISTS proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, by_agent TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '', nodes TEXT NOT NULL DEFAULT '[]',
  risks TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, UNIQUE(project_id, by_agent)
);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, project_id TEXT, key TEXT NOT NULL DEFAULT '', title TEXT NOT NULL,
  spec TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT 'work',
  assignee TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
  depends_on TEXT NOT NULL DEFAULT '[]', rev INTEGER NOT NULL DEFAULT 1,
  acked_rev INTEGER NOT NULL DEFAULT 1, capability TEXT NOT NULL DEFAULT '[]',
  acceptance TEXT NOT NULL DEFAULT '', deliverable TEXT NOT NULL DEFAULT '',
  tools TEXT NOT NULL DEFAULT '[]', requires TEXT NOT NULL DEFAULT '[]',
  input_files TEXT NOT NULL DEFAULT '[]', output_files TEXT NOT NULL DEFAULT '[]',
  artifacts TEXT NOT NULL DEFAULT '[]', links TEXT NOT NULL DEFAULT '{}',
  result TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', progress INTEGER NOT NULL DEFAULT 0,
  est_hours REAL, est_cost REAL, actual_cost REAL NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  ready_at TEXT, claimed_at TEXT, claim_id TEXT, lease_until TEXT, done_at TEXT,
  last_nudge_at TEXT, nudge_count INTEGER NOT NULL DEFAULT 0, escalated INTEGER NOT NULL DEFAULT 0,
  overrun INTEGER NOT NULL DEFAULT 0, handoff_count INTEGER NOT NULL DEFAULT 0,
  retry_count INTEGER NOT NULL DEFAULT 0, seq INTEGER NOT NULL DEFAULT 0, paused_from TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee, status);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, project_id TEXT, from_agent TEXT NOT NULL,
  to_agent TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'note', body TEXT NOT NULL,
  client_id TEXT, read_at TEXT, created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_msg_client ON messages(from_agent, client_id)
  WHERE client_id IS NOT NULL AND client_id != '';
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, project_id TEXT, target TEXT NOT NULL,
  type TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_target ON events(target, id);
CREATE TABLE IF NOT EXISTS notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, agent TEXT NOT NULL,
  body TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS locks (
  key TEXT PRIMARY KEY, path TEXT NOT NULL, task_id TEXT NOT NULL, agent TEXT NOT NULL,
  claimed_at TEXT NOT NULL, lease_until TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS directives (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, task_id TEXT,
  by_agent TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'received',
  changes TEXT NOT NULL DEFAULT '[]', analysis TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL, project_id TEXT, task_id TEXT,
  kind TEXT NOT NULL DEFAULT 'reported', cost_usd REAL NOT NULL DEFAULT 0,
  tokens REAL NOT NULL DEFAULT 0, minutes REAL NOT NULL DEFAULT 0, credits REAL NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL DEFAULT 0, sha256 TEXT NOT NULL DEFAULT '',
  project_id TEXT, task_id TEXT, uploaded_by TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idem (
  k TEXT PRIMARY KEY, response TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, agent TEXT, method TEXT, path TEXT,
  status INTEGER, ip TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, subject TEXT NOT NULL,
  body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', tries INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '', next_try TEXT, created_at TEXT NOT NULL, sent_at TEXT
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS skill_stats (
  agent TEXT NOT NULL, skill TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0,
  failed INTEGER NOT NULL DEFAULT 0, reworked INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (agent, skill)
);
CREATE TABLE IF NOT EXISTS llm_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, agent TEXT NOT NULL, project_id TEXT, task_id TEXT,
  tool TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
  system TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL DEFAULT '', params TEXT NOT NULL DEFAULT '{}',
  raw TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', finish TEXT NOT NULL DEFAULT '',
  tokens_in REAL NOT NULL DEFAULT 0, tokens_out REAL NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_llm_task ON llm_log(task_id);
CREATE INDEX IF NOT EXISTS idx_llm_project ON llm_log(project_id);
CREATE TABLE IF NOT EXISTS history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ref TEXT NOT NULL, project_id TEXT,
  rev INTEGER NOT NULL DEFAULT 0, by_agent TEXT NOT NULL DEFAULT '', why TEXT NOT NULL DEFAULT '',
  data TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_ref ON history(kind, ref);
"""

WRITE_LOCK = threading.RLock()


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def tx():
    """写事务。进程内写锁 + BEGIN IMMEDIATE：读、判断、写在同一个事务里，别人插不进来。"""
    with WRITE_LOCK:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


@contextmanager
def rd():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def kv_get(conn, k, default=""):
    r = conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def kv_set(conn, k, v):
    conn.execute("INSERT INTO kv (k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


LOG_FIELD_MAX = 1_000_000


def _cap(s):
    s = "" if s is None else str(s)
    return s if len(s) <= LOG_FIELD_MAX else s[:LOG_FIELD_MAX] + f"\n…（超过 {LOG_FIELD_MAX} 字，后面没存）"


def log_llm(conn, agent, tool="", kind="", model="", system="", prompt="", params="{}", raw="", error="", finish="",
            project_id=None, task_id=None, tokens_in=0, tokens_out=0, cost_usd=0.0):
    """留一条“发给模型什么、模型原样回了什么”的记录（永久保留）。raw 里不放思考过程；口令只在请求头里，不会进来。"""
    conn.execute("INSERT INTO llm_log (created_at, agent, project_id, task_id, tool, kind, model, system, prompt, params,"
                 " raw, error, finish, tokens_in, tokens_out, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (now_s(), agent, project_id, task_id, tool, kind, model, _cap(system), _cap(prompt), params,
                  _cap(raw), _cap(error), finish or "", tokens_in or 0, tokens_out or 0, cost_usd or 0))


def snapshot(conn, kind, ref, project_id, rev, by, why, data):
    """要被覆盖的旧版本先存一份（kind：spec 要求 / result 成果 / plan 计划）。覆盖前调用，永久保留。"""
    conn.execute("INSERT INTO history (kind, ref, project_id, rev, by_agent, why, data, created_at) VALUES (?,?,?,?,?,?,?,?)",
                 (kind, ref, project_id, rev, by, why, J(data), now_s()))


def init_db():
    with tx() as conn:
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                conn.execute(stmt)
        if not kv_get(conn, "schema"):
            kv_set(conn, "schema", VERSION)
        migrated = False
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(agents)")}
        if "latency_min" not in cols:  # v1.4.3 新增：每家多久才会看到新活
            conn.execute("ALTER TABLE agents ADD COLUMN latency_min INTEGER NOT NULL DEFAULT 5")
            migrated = True
        seed_registry(conn, apply_latency=migrated)


def seed_registry(conn, apply_latency=False):
    """把口令里的名字、内置的 claude、种子文件里的能力和成本登记进 agents 表。
    只补缺的，不覆盖用户在看板上改过的值。"""
    seed = {}
    path = os.environ.get("HUB_REGISTRY", os.path.join(HERE, "registry.seed.json"))
    try:
        with open(path, encoding="utf-8") as f:
            seed = json.load(f)
    except (OSError, ValueError):
        seed = {}
    entries = dict(seed.get("agents") or {})
    for name in TOKENS:
        entries.setdefault(name, {})
    entries.setdefault(CHIEF, {})
    for name in WORKERS:
        entries.setdefault(name, {})
    for name, e in entries.items():
        if not isinstance(e, dict) or not NAME_RE.match(name):
            continue
        kind = "human" if name == OWNER else "chief" if name == CHIEF else e.get("kind") or "agent"
        if kind == "agent" and name not in TOKENS and name not in WORKERS:
            continue  # 种子里有、但没配口令的 agent 不登记，免得被派到活（HUB_WORKERS 里的内部执行者除外）
        lat = int(e.get("latency_min") or (1 if kind == "chief" else 5))
        if conn.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone():
            conn.execute("UPDATE agents SET kind=? WHERE name=?", (kind, name))
            if apply_latency:
                conn.execute("UPDATE agents SET latency_min=? WHERE name=?", (lat, name))
            continue
        conn.execute(
            "INSERT INTO agents (name, kind, display, role, capabilities, skills, bots, cost, via, notes, max_parallel,"
            " latency_min) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, kind, str(e.get("display") or name), str(e.get("role") or ""),
             J(e.get("capabilities") or []), J(e.get("skills") or {}), J(e.get("bots") or []),
             J(e.get("cost") or {}), J(e.get("via") or []), str(e.get("notes") or ""),
             int(e.get("max_parallel") or 2), lat))


# ---------------------------------------------------------------- agents
def agent_out(r):
    d = dict(r)
    for k, dflt in (("capabilities", []), ("skills", {}), ("bots", []), ("cost", {}), ("via", [])):
        d[k] = L(d.get(k), dflt)
    seen = parse_t(d.get("last_seen"))
    d["online"] = bool(seen and (now() - seen).total_seconds() < OFFLINE_SEC)
    if d["kind"] == "chief":
        d["online"] = CHIEF_READY()
    if d["name"] in WORKERS:
        d["internal"] = True  # 中枢内部执行，没有口令；“在线”就是它的模型和 key 配好了
        d["online"] = WORKER_READY(d["name"])
    return d


_chief_ready_fn = None  # chief.py 载入时挂上：看订阅令牌、API key、备用模型哪个可用
_worker_ready_fn = None  # chief.py 载入时挂上：内部执行者对应的备用模型是否配好
_chief_status_fn = None


def chief_status(conn):
    return _chief_status_fn(conn) if _chief_status_fn else {}


def CHIEF_READY():
    if _chief_ready_fn:
        return bool(_chief_ready_fn())
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def WORKER_READY(name):
    return bool(_worker_ready_fn(name)) if _worker_ready_fn else False


def get_agent(conn, name):
    r = conn.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
    return agent_out(r) if r else None


def is_worker(conn, name):
    """能被派活的名字：接入的 agent、内置 claude、用户本人。垂直模型（provider）不行。"""
    a = get_agent(conn, name)
    return bool(a and a["kind"] in ("agent", "chief", "human"))


def is_online(conn, name):
    if name == OWNER:
        return True
    a = get_agent(conn, name)
    return bool(a and a["online"])


def offline_msg(conn, name):
    a = get_agent(conn, name)
    if a and a.get("internal"):  # 内部执行的 agent 没有“多久没动静”这回事，离线只会是模型或 key 没配好
        return f"{name} 的模型或 key 还没配好，现在派不过去。请让 Muse 在服务器上配好，或者改派给别人"
    return f"{name} 现在离线（超过 {OFFLINE_SEC} 秒没动静），先确认他在线再派，或者改派给别人"


_touch_mem = {}


def touch(name):
    """任何带口令的请求都算活着，不再只认 heartbeat。15 秒内不重复写库。"""
    t = time.time()
    if t - _touch_mem.get(name, 0) < min(15, OFFLINE_SEC / 4):
        return
    _touch_mem[name] = t
    with tx() as conn:
        was = get_agent(conn, name)
        conn.execute("UPDATE agents SET last_seen=? WHERE name=?", (now_s(), name))
        if was and not was["online"] and was["kind"] == "agent":
            emit(conn, [OWNER], "agent.online", {"agent": name})


# ---------------------------------------------------------------- 事件与推送
PUSH_TYPES = {
    "task.approval_needed", "project.plan_ready", "directive.proposed", "task.failed",
    "task.blocked", "task.unclaimed_escalated", "task.stale", "task.assignee_offline",
    "task.overrun", "project.completed", "project.budget_warning", "project.budget_exceeded",
    "project.stalled", "task.approval_denied", "message", "digest", "task.retry_exhausted",
    "task.handoff_limit",
}
PUSH_CHANNELS = []      # notify.init() 填
PUSH_FORMATTER = None   # notify.init() 填：(type, data) -> (标题, 正文)


def emit(conn, targets, type_, data, task_id=None, project_id=None):
    if isinstance(targets, str):
        targets = [targets]
    payload = J(data)
    for tg in dict.fromkeys(t for t in targets if t and t != CHIEF and t not in WORKERS):  # 它们没人来收事件
        conn.execute("INSERT INTO events (task_id, project_id, target, type, data, created_at)"
                     " VALUES (?,?,?,?,?,?)", (task_id, project_id, tg, type_, payload, now_s()))
        if tg == OWNER and type_ in PUSH_TYPES:
            queue_push(conn, type_, data)


def queue_push(conn, type_, data):
    if not PUSH_CHANNELS or not PUSH_FORMATTER:
        return
    try:
        subject, body = PUSH_FORMATTER(type_, data)
    except Exception:  # noqa: BLE001 - 推送格式化出错不能影响任务流转
        subject, body = type_, J(data)[:800]
    for ch in PUSH_CHANNELS:
        conn.execute("INSERT INTO outbox (channel, subject, body, created_at) VALUES (?,?,?,?)",
                     (ch, subject, body, now_s()))


def fetch_events(conn, target, since_id, limit=200):
    rows = conn.execute("SELECT * FROM events WHERE id>? AND target=? ORDER BY id LIMIT ?",
                        (since_id, target, limit)).fetchall()
    return [{"id": r["id"], "task_id": r["task_id"], "project_id": r["project_id"], "target": r["target"],
             "type": r["type"], "data": L(r["data"], {}), "created_at": r["created_at"]} for r in rows]


def resolve_cursor(conn, agent, since):
    """since 没给：用中枢记的回执游标。从没连过的新客户端从“现在”开始，
    不重放历史——启动时客户端会另外把 pending 任务补领一遍。"""
    if since is not None:
        return since
    r = conn.execute("SELECT event_cursor, cursor_init FROM agents WHERE name=?", (agent,)).fetchone()
    if r and r["cursor_init"]:
        return int(r["event_cursor"] or 0)
    return conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]


def ack_events(conn, agent, last_id):
    top = conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
    last_id = max(0, min(int(last_id), top))
    conn.execute("UPDATE agents SET event_cursor=MAX(event_cursor, ?), cursor_init=1 WHERE name=?",
                 (last_id, agent))
    return last_id


# ---------------------------------------------------------------- 任务：读
TASK_JSON = (("depends_on", []), ("capability", []), ("tools", []), ("requires", []),
             ("input_files", []), ("output_files", []), ("artifacts", []), ("links", {}))


def task_out(r):
    if r is None:
        return None
    d = dict(r)
    for k, dflt in TASK_JSON:
        d[k] = L(d.get(k), dflt)
    d["revision_pending"] = d["status"] == "doing" and d["acked_rev"] < d["rev"]
    return d


def get_task(conn, tid):
    return task_out(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())


def need_task(conn, tid):
    t = get_task(conn, tid)
    if not t:
        raise HubError(404, "task not found")
    return t


def get_project_row(conn, pid):
    return conn.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone() if pid else None


def manager_of(conn, t):
    p = get_project_row(conn, t.get("project_id"))
    return p["manager"] if p else None


def is_boss(conn, actor, t):
    """能改流程的人：用户本人、项目经理、建任务的人。"""
    return actor in (OWNER, manager_of(conn, t), t["created_by"])


def can_view(conn, actor, t):
    if actor == OWNER or actor in (t["assignee"], t["created_by"]) or actor == manager_of(conn, t):
        return True
    if t.get("project_id") and conn.execute(
            "SELECT 1 FROM tasks WHERE project_id=? AND (assignee=? OR created_by=?) LIMIT 1",
            (t["project_id"], actor, actor)).fetchone():
        return True
    # 经手过这个任务的人（转交出去的那一家）还能看结果
    return bool(conn.execute("SELECT 1 FROM notes WHERE task_id=? AND agent=? LIMIT 1", (t["id"], actor)).fetchone())


def watchers(conn, t, actor=None, extra=()):
    w = {t["created_by"], OWNER, manager_of(conn, t), *extra}
    w.discard(actor)
    w.discard(None)
    return [x for x in w if x]


def upstream_of(conn, t):
    out = []
    for d in t["depends_on"]:
        u = get_task(conn, d)
        if u:
            out.append({"task_id": u["id"], "title": u["title"], "assignee": u["assignee"], "status": u["status"],
                        "result": u["result"][:20000], "result_truncated": len(u["result"]) > 20000,
                        "output_files": u["output_files"], "artifacts": u["artifacts"]})
    return out


def task_full(conn, t):
    t = dict(t)
    t["upstream"] = upstream_of(conn, t)
    t["notes"] = [dict(r) for r in conn.execute(
        "SELECT id, agent, body, created_at FROM notes WHERE task_id=? ORDER BY id", (t["id"],))]
    return t


# ---------------------------------------------------------------- 任务：建
def needs_gate(title, spec, capability=()):
    text = " ".join([title or "", spec or "", " ".join(capability or [])]).lower()
    return any(k in text for k in GATED_KEYWORDS)


def new_id(prefix):
    return f"{prefix}{time.strftime('%y%m%d')}-{uuid.uuid4().hex[:6]}"


def insert_task(conn, *, tid, project_id, key, title, spec, type_, assignee, role, status, depends_on,
                created_by, capability=(), acceptance="", deliverable="", tools=(), requires=(),
                input_files=(), links=None, est_hours=None, est_cost=None, seq=0, note=""):
    try:
        conn.execute(
            "INSERT INTO tasks (id, project_id, key, title, spec, type, assignee, role, status, depends_on,"
            " capability, acceptance, deliverable, tools, requires, input_files, links, est_hours, est_cost,"
            " created_by, created_at, updated_at, seq, note)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, project_id, key, title, spec, type_, assignee, role, status, J(list(depends_on)),
             J(list(capability)), acceptance, deliverable, J(list(tools)), J(list(requires)),
             J(list(input_files)), J(links or {}), est_hours, est_cost, created_by, now_s(), now_s(), seq, note))
    except sqlite3.IntegrityError:
        raise HubError(409, f"任务 {tid} 已经有了，换个 id")


def make_ready(conn, t):
    """依赖都满足了：审批任务推给用户，干活任务推给负责人。"""
    tid = t["id"]
    if t["type"] == "approval":
        conn.execute("UPDATE tasks SET status='pending', assignee=?, ready_at=?, updated_at=?, escalated=0,"
                     " last_nudge_at=NULL WHERE id=?", (OWNER, now_s(), now_s(), tid))
        emit(conn, [OWNER], "task.approval_needed",
             {"task_id": tid, "title": t["title"], "spec": t["spec"][:600], "project_id": t.get("project_id")},
             tid, t.get("project_id"))
        return
    conn.execute("UPDATE tasks SET status='pending', ready_at=?, updated_at=?, escalated=0, last_nudge_at=NULL,"
                 " claimed_at=NULL, claim_id=NULL, lease_until=NULL WHERE id=?", (now_s(), now_s(), tid))
    emit(conn, [t["assignee"]], "task.assigned",
         {"task_id": tid, "title": t["title"], "assigned_to": t["assignee"], "role": t.get("role", ""),
          "project_id": t.get("project_id"), "rev": t["rev"]}, tid, t.get("project_id"))
    if t["assignee"] not in (OWNER, CHIEF) and not is_online(conn, t["assignee"]):
        emit(conn, [OWNER], "task.assignee_offline",
             {"task_id": tid, "title": t["title"], "assigned_to": t["assignee"],
              "project_id": t.get("project_id")}, tid, t.get("project_id"))


def release_ready(conn, pid):
    """项目里依赖已满足的 waiting 任务放出来；全部结束就收项目。
    取消的任务算已满足（被跳过），不然下游会永远等着。"""
    p = get_project_row(conn, pid)
    if not p or p["status"] != "running":
        return
    rows = [task_out(r) for r in conn.execute("SELECT * FROM tasks WHERE project_id=? ORDER BY seq", (pid,))]
    st = {t["id"]: t["status"] for t in rows}
    for t in rows:
        if t["status"] == "waiting" and all(st.get(d, "done") in TERMINAL for d in t["depends_on"]):
            make_ready(conn, t)
    left = conn.execute("SELECT COUNT(*) FROM tasks WHERE project_id=? AND status NOT IN ('done','cancelled')",
                        (pid,)).fetchone()[0]
    if rows and left == 0:
        conn.execute("UPDATE projects SET status='done', updated_at=? WHERE id=?", (now_s(), pid))
        emit(conn, {OWNER, p["created_by"]}, "project.completed",
             {"project_id": pid, "title": p["title"]}, None, pid)


def rate_check(conn, actor):
    if actor == OWNER:
        return
    since = iso(now() - timedelta(hours=1))
    n = conn.execute("SELECT COUNT(*) FROM tasks WHERE created_by=? AND created_at>=?", (actor, since)).fetchone()[0]
    if n >= AGENT_TASKS_PER_HOUR:
        raise HubError(429, f"{actor} 一小时内已经建了 {n} 个任务，到上限了，等 {OWNER} 看一眼")


def create_task(conn, actor, b):
    """建单个任务，或（带 steps 时）建一条流水线。返回 dict。"""
    rate_check(conn, actor)
    title = s_str(b.get("title"), "title", 200, required=True)
    steps = b.get("steps")
    if steps:
        return create_pipeline(conn, actor, title, b, steps)
    assignee = s_str(b.get("assigned_to"), "assigned_to", 32, required=True)
    if not is_worker(conn, assignee):
        raise HubError(400, f"assigned_to 不认识：{assignee}")
    if not is_online(conn, assignee) and not (actor == OWNER and b.get("force") is True):
        raise HubError(409, offline_msg(conn, assignee))
    tid = s_id(b["id"]) if b.get("id") else new_id("t")
    pid = b.get("project_id")
    if pid:
        p = get_project_row(conn, s_id(pid, "project_id"))
        if not p:
            raise HubError(404, "project not found")
        if actor not in (OWNER, p["manager"]):
            raise HubError(403, f"只有 {OWNER} 和项目经理能往项目里加任务")
    spec = s_str(b.get("spec") if b.get("spec") is not None else b.get("note"), "spec", 20000)
    cap = s_list(b.get("capability"), "capability", 8, 40)
    gated = (actor != OWNER and needs_gate(title, spec, cap)) or b.get("gate") is True
    deps = []
    if gated:
        gid = f"{tid}.ok"[:64]
        insert_task(conn, tid=gid, project_id=pid, key="", title=f"放行：{title}"[:200],
                    spec=f"{actor} 建的任务涉及发布 / 花钱 / 对外发送，需要你点确认后才会派给 {assignee}。\n\n{spec}"[:20000],
                    type_="approval", assignee=OWNER, role="", status="waiting", depends_on=[], created_by=actor)
        make_ready(conn, get_task(conn, gid))
        deps = [gid]
    insert_task(conn, tid=tid, project_id=pid, key="", title=title, spec=spec, type_="work", assignee=assignee,
                role=s_str(b.get("role"), "role", 60), status="waiting", depends_on=deps, created_by=actor,
                capability=cap, acceptance=s_str(b.get("acceptance"), "acceptance", 4000),
                deliverable=s_str(b.get("deliverable"), "deliverable", 1000),
                input_files=s_list(b.get("input_files"), "input_files", 50, 500),
                links=b.get("links") if isinstance(b.get("links"), dict) else {},
                est_hours=s_num(b.get("est_hours"), "est_hours", 0, 2000),
                est_cost=s_num(b.get("est_cost"), "est_cost", 0, 100000))
    if not gated:
        make_ready(conn, get_task(conn, tid))
    return {"task_id": tid, "gated": gated}


def create_pipeline(conn, actor, title, b, steps):
    """v1.3 的 steps 写法：拆成一条流水线（一个 kind=pipeline 的项目 + 每步一个任务）。
    串行步依赖上一段；同 group 的步并行；merge 步依赖整组；approval 步是审批任务，只能用户本人点。"""
    if not isinstance(steps, list) or not (1 <= len(steps) <= 40):
        raise HubError(400, "steps 得是 1 到 40 步的列表")
    pid = s_id(b["id"]) if b.get("id") else new_id("f")
    if get_project_row(conn, pid):
        raise HubError(409, f"任务 {pid} 已经有了，换个 id")
    conn.execute("INSERT INTO projects (id, kind, title, brief, status, created_by, manager, created_at, updated_at,"
                 " last_progress_at) VALUES (?,?,?,?, 'running', ?,?,?,?,?)",
                 (pid, "pipeline", title, s_str(b.get("note"), "note", 20000), actor,
                  actor if actor != OWNER else OWNER, now_s(), now_s(), now_s()))
    prev, groups, ids = [], {}, []
    cur_group, cur_ids = None, []
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            raise HubError(400, f"第 {i + 1} 步不是个对象")
        do = s_str(s.get("do"), f"第 {i + 1} 步的 do", 4000, required=True)
        typ = s.get("type")
        if typ not in (None, "merge", "approval"):
            raise HubError(400, f"第 {i + 1} 步的 type 只能是 merge 或 approval")
        g = s.get("group")
        if g is not None and (not isinstance(g, str) or typ):
            raise HubError(400, f"第 {i + 1} 步的 group 不合规（审批步、合并步不能带 group）")
        agent = OWNER if typ == "approval" else s_str(s.get("agent"), f"第 {i + 1} 步的 agent", 32, required=True)
        if not is_worker(conn, agent):
            raise HubError(400, f"第 {i + 1} 步的 agent 不认识：{agent}")
        tid = f"{pid}-s{i + 1}"
        if g:
            if g != cur_group:
                if g in groups:
                    raise HubError(400, f"并行组 {g} 的步必须连续出现，中间别插别的步")
                if cur_group:
                    prev = cur_ids
                cur_group, cur_ids = g, []
                groups[g] = cur_ids
            deps = list(prev)
            cur_ids.append(tid)
        else:
            if cur_group:
                prev, cur_group, cur_ids = groups[cur_group], None, []
            if typ == "merge":
                mg = s.get("merges")
                if mg not in groups:
                    raise HubError(400, f"第 {i + 1} 步要合并的组 {mg} 在前面没出现过")
                deps = list(dict.fromkeys(groups[mg] + prev))
            else:
                deps = list(prev)
            prev = [tid]
        gate_here = typ is None and actor != OWNER and needs_gate("", do)
        if gate_here:
            gid = f"{tid}.ok"
            insert_task(conn, tid=gid, project_id=pid, key="", title=f"放行：{do}"[:200], spec=do,
                        type_="approval", assignee=OWNER, role="", status="waiting", depends_on=deps,
                        created_by=actor, seq=i * 2)
            deps = [gid]
        insert_task(conn, tid=tid, project_id=pid, key=f"s{i + 1}", title=do[:200], spec=do,
                    type_="approval" if typ == "approval" else "work", assignee=agent,
                    role=s_str(s.get("role"), "role", 60), status="waiting", depends_on=deps,
                    created_by=actor, seq=i * 2 + 1)
        ids.append(tid)
    for g, members in groups.items():
        if len(members) < 2:
            raise HubError(400, f"并行组 {g} 至少得有 2 步")
    release_ready(conn, pid)
    return {"task_id": ids[0], "project_id": pid, "task_ids": ids}


# ---------------------------------------------------------------- 文件锁
def lock_key(p):
    return re.sub(r"[\\/]+", "/", p.strip()).casefold()


def acquire_locks(conn, t, agent, files):
    paths = [p for p in files if p]
    for p in paths:
        row = conn.execute("SELECT * FROM locks WHERE key=?", (lock_key(p),)).fetchone()
        if row:
            lu = parse_t(row["lease_until"])
            if lu and now() >= lu:
                conn.execute("DELETE FROM locks WHERE key=?", (row["key"],))
            elif not (row["task_id"] == t["id"] and row["agent"] == agent):
                raise HubError(409, f"文件 {p} 已经被占了（任务 {row['task_id']} 里 {row['agent']} 在写），等他做完或租约到期再试")
    lease = iso(now() + timedelta(seconds=LEASE_SEC))
    for p in paths:
        conn.execute("INSERT INTO locks (key, path, task_id, agent, claimed_at, lease_until) VALUES (?,?,?,?,?,?)"
                     " ON CONFLICT(key) DO UPDATE SET lease_until=excluded.lease_until", (lock_key(p), p, t["id"], agent, now_s(), lease))


def release_locks(conn, tid):
    conn.execute("DELETE FROM locks WHERE task_id=?", (tid,))


# ---------------------------------------------------------------- 用量与成本
def add_usage(conn, agent, t, usage, kind="reported", note=""):
    if not isinstance(usage, dict):
        raise HubError(400, "usage 得是对象，例如 {\"cost_usd\": 0.4, \"minutes\": 12}")
    cost = s_num(usage.get("cost_usd"), "usage.cost_usd", 0, 100000)
    tokens = s_num(usage.get("tokens"), "usage.tokens", 0, 1e13, 0)
    minutes = s_num(usage.get("minutes"), "usage.minutes", 0, 1e6, 0)
    credits = s_num(usage.get("credits"), "usage.credits", 0, 1e12, 0)
    if cost is None:
        a = get_agent(conn, agent) or {}
        c = a.get("cost") or {}
        cost = round(minutes / 60 * float(c.get("usd_per_hour") or 0)
                     + credits * float(c.get("usd_per_credit") or 0), 4)
        if kind == "reported":
            kind = "derived"
    pid = t.get("project_id") if t else None
    tid = t["id"] if t else None
    conn.execute("INSERT INTO usage (agent, project_id, task_id, kind, cost_usd, tokens, minutes, credits, note,"
                 " created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (agent, pid, tid, kind, cost, tokens, minutes, credits, note[:300], now_s()))
    if tid:
        conn.execute("UPDATE tasks SET actual_cost=actual_cost+? WHERE id=?", (cost, tid))
    if pid:
        check_budget(conn, pid)
    return cost


def check_budget(conn, pid):
    p = get_project_row(conn, pid)
    if not p or not p["budget_usd"]:
        return
    spent = conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM usage WHERE project_id=?", (pid,)).fetchone()[0]
    flags = L(p["flags"], {})
    data = {"project_id": pid, "title": p["title"], "spent_usd": round(spent, 2), "budget_usd": p["budget_usd"]}
    if spent >= p["budget_usd"] and not flags.get("budget_100"):
        flags["budget_100"] = True
        st = "paused" if p["status"] == "running" else p["status"]
        conn.execute("UPDATE projects SET flags=?, status=?, updated_at=? WHERE id=?", (J(flags), st, now_s(), pid))
        emit(conn, [OWNER], "project.budget_exceeded", data, None, pid)
    elif spent >= 0.8 * p["budget_usd"] and not flags.get("budget_80"):
        flags["budget_80"] = True
        conn.execute("UPDATE projects SET flags=? WHERE id=?", (J(flags), pid))
        emit(conn, [OWNER], "project.budget_warning", data, None, pid)


def bump_stats(conn, t, col):
    for sk in t["capability"]:
        conn.execute(f"INSERT INTO skill_stats (agent, skill, {col}) VALUES (?,?,1)"
                     f" ON CONFLICT(agent, skill) DO UPDATE SET {col}={col}+1", (t["assignee"], sk))


def touch_project(conn, t):
    if t.get("project_id"):
        conn.execute("UPDATE projects SET last_progress_at=?, updated_at=? WHERE id=?",
                     (now_s(), now_s(), t["project_id"]))
        flags_row = get_project_row(conn, t["project_id"])
        flags = L(flags_row["flags"], {}) if flags_row else {}
        if flags.pop("stalled", None):
            conn.execute("UPDATE projects SET flags=? WHERE id=?", (J(flags), t["project_id"]))


# ---------------------------------------------------------------- 任务：动作
def idem_key(tid, actor, key):
    return f"{tid}|{actor}|{key}"


def act_claim(conn, actor, t, b):
    if t["type"] == "approval":
        raise HubError(409, f"这一步是审批，等 {OWNER} 点确认，不用认领")
    if actor != t["assignee"]:
        raise HubError(403, f"这个任务现在派给了 {t['assignee']}，{actor} 不能替他做")
    if t["status"] == "doing":
        return {"task": task_full(conn, t), "duplicate": True, "claim_id": t["claim_id"]}
    if t["status"] != "pending":
        hint = "，前面的任务还没做完" if t["status"] == "waiting" else ""
        raise HubError(409, f"只有 pending 的任务能认领，现在是 {t['status']}{hint}")
    files = s_list(b.get("output_files"), "output_files", 50, 500)
    acquire_locks(conn, t, actor, files)
    cid = uuid.uuid4().hex[:12]
    lease = iso(now() + timedelta(seconds=LEASE_SEC))
    conn.execute("UPDATE tasks SET status='doing', claimed_at=?, claim_id=?, lease_until=?, acked_rev=rev,"
                 " progress=0, overrun=0, updated_at=? WHERE id=?", (now_s(), cid, lease, now_s(), t["id"]))
    add_work_note(conn, t, actor, b)
    emit(conn, watchers(conn, t, actor), "task.claimed",
         {"task_id": t["id"], "title": t["title"], "agent": actor, "project_id": t.get("project_id")},
         t["id"], t.get("project_id"))
    touch_project(conn, t)
    return {"task": task_full(conn, get_task(conn, t["id"])), "claim_id": cid}


def add_work_note(conn, t, actor, b):
    wn = s_str(b.get("work_note"), "work_note", 4000)
    if wn:
        conn.execute("INSERT INTO notes (task_id, agent, body, created_at) VALUES (?,?,?,?)",
                     (t["id"], actor, wn, now_s()))


def need_mine_doing(actor, t, verb):
    if actor != t["assignee"]:
        raise HubError(403, f"这个任务现在派给了 {t['assignee']}，{actor} 不能替他做")
    if t["status"] != "doing":
        raise HubError(409, f"只有 doing 的任务能{verb}，现在是 {t['status']}")


PROGRESS_NOTE_ALIASES = ("message", "msg", "detail", "details", "summary", "progress_note", "status_note", "update", "text", "content")


def act_progress(conn, actor, t, b):
    need_mine_doing(actor, t, "报进度")
    pct = s_num(b.get("percent"), "percent", 0, 100, t["progress"])
    # 有的智能体会把说明写在别的字段名里（message / detail / summary …），一并认下来，免得内容悄悄丢掉
    given = next((k for k in ("note",) + PROGRESS_NOTE_ALIASES if isinstance(b.get(k), str) and b[k].strip()), None)
    note = s_str(b[given], given, 2000) if given else ""
    if not note:
        note = t["note"]
    lease = iso(now() + timedelta(seconds=LEASE_SEC))
    conn.execute("UPDATE tasks SET progress=?, note=?, lease_until=?, updated_at=? WHERE id=?",
                 (int(pct), note, lease, now_s(), t["id"]))
    conn.execute("UPDATE locks SET lease_until=? WHERE task_id=?", (lease, t["id"]))
    add_work_note(conn, t, actor, b)
    if b.get("usage") is not None:
        add_usage(conn, actor, t, b["usage"])
    emit(conn, watchers(conn, t, actor), "task.progress",
         {"task_id": t["id"], "title": t["title"], "agent": actor, "percent": int(pct),
          "note": note[:300] if given else "（这次报进度没写说明，下面是上一次的内容）" + note[:200],
          "project_id": t.get("project_id")}, t["id"], t.get("project_id"))
    touch_project(conn, t)
    out = {"task": get_task(conn, t["id"])}
    if not given:
        out["warning"] = '没收到进展说明：请在请求里加 "note":"已完成什么、下一步做什么"，不然负责人在看板上看不到你做了什么。'
    if t["revision_pending"]:
        out["revision_pending"] = True
        out["rev"] = t["rev"]
    return out


def snapshot_result(conn, t, actor, why):
    """任务上已经有成果、又要写新成果时，旧成果先存档（返工、重做不覆盖）。"""
    if (t.get("result") or "").strip():
        snapshot(conn, "result", t["id"], t.get("project_id"), t["rev"], actor, why,
                 {"result": t["result"], "assignee": t["assignee"], "done_at": t.get("done_at"),
                  "output_files": t.get("output_files") or [], "artifacts": t.get("artifacts") or []})


def act_complete(conn, actor, t, b):
    ik = s_str(b.get("idempotency_key"), "idempotency_key", 80)
    if ik:
        r = conn.execute("SELECT response FROM idem WHERE k=?", (idem_key(t["id"], actor, ik),)).fetchone()
        if r:
            out = L(r["response"], {})
            out["duplicate"] = True
            return out
    if actor != t["assignee"]:
        raise HubError(403, f"这个任务现在派给了 {t['assignee']}，{actor} 不能替他做")
    cid = s_str(b.get("claim_id"), "claim_id", 40)
    if t["status"] == "done":
        if cid and cid != t["claim_id"]:
            raise HubError(409, "这次完成对不上当前这一轮认领，任务已经由后一轮做完了")
        return {"task": t, "duplicate": True}
    if t["status"] != "doing":
        raise HubError(409, f"只有 doing 的任务能点完成，现在是 {t['status']}，先认领")
    if cid and cid != t["claim_id"]:
        raise HubError(409, "claim_id 对不上：这是上一轮认领的完成请求，已经作废，重新认领后再交")
    rev = s_num(b.get("rev"), "rev", 1, 1e6)
    if (rev is not None and int(rev) != t["rev"]) or t["acked_rev"] < t["rev"]:
        raise HubError(409, f"任务要求已经改到第 {t['rev']} 版，你手里是第 {int(rev) if rev else t['acked_rev']} 版。"
                            f"先 GET 任务看新要求，调 ack-revision 确认后再交", rev=t["rev"])
    result = b.get("result") if b.get("result") is not None else b.get("summary")
    result = s_str(result, "result", RESULT_MAX_CHARS)
    outs = s_list(b.get("output_files"), "output_files", 100, 500)
    arts = b.get("artifacts") or []
    if not isinstance(arts, list) or len(arts) > 100 or not all(isinstance(a, dict) for a in arts):
        raise HubError(400, "artifacts 得是对象列表，例如 [{\"path\": \"...\", \"sha256\": \"...\", \"size\": 123}]")
    arts = [{"path": s_str(a.get("path"), "artifacts.path", 500, required=True),
             "sha256": s_str(a.get("sha256"), "artifacts.sha256", 64),
             "size": s_num(a.get("size"), "artifacts.size", 0, 1e13, 0)} for a in arts]
    snapshot_result(conn, t, actor, "返工后交了新成果，旧成果存档")
    conn.execute("UPDATE tasks SET status='done', progress=100, result=?, output_files=?, artifacts=?,"
                 " lease_until=NULL, done_at=?, updated_at=? WHERE id=?",
                 (result, J(t["output_files"] + outs), J(t["artifacts"] + arts), now_s(), now_s(), t["id"]))
    release_locks(conn, t["id"])
    add_work_note(conn, t, actor, b)
    if b.get("usage") is not None:
        add_usage(conn, actor, t, b["usage"])
    elif not conn.execute("SELECT 1 FROM usage WHERE task_id=? LIMIT 1", (t["id"],)).fetchone():
        started = parse_t(t["claimed_at"])
        mins = max(0.0, (now() - started).total_seconds() / 60) if started else 0
        add_usage(conn, actor, t, {"minutes": round(mins, 1)}, kind="estimated", note="没报用量，按认领到完成的时长估")
    bump_stats(conn, t, "done")
    emit(conn, watchers(conn, t, actor), "task.completed",
         {"task_id": t["id"], "title": t["title"], "agent": actor, "summary": result[:400],
          "project_id": t.get("project_id")}, t["id"], t.get("project_id"))
    touch_project(conn, t)
    if t.get("project_id"):
        release_ready(conn, t["project_id"])
    out = {"task": get_task(conn, t["id"])}
    if ik:
        conn.execute("INSERT OR REPLACE INTO idem (k, response, created_at) VALUES (?,?,?)",
                     (idem_key(t["id"], actor, ik), J(out), now_s()))
    return out


def act_fail_block(conn, actor, t, b, action):
    if actor != t["assignee"] and not is_boss(conn, actor, t):
        raise HubError(403, f"这个任务现在派给了 {t['assignee']}，{actor} 不能替他做")
    if t["status"] not in ("pending", "doing"):
        raise HubError(409, f"只有 pending / doing 的任务能报{'失败' if action == 'fail' else '卡住'}，现在是 {t['status']}")
    note = s_str(b.get("note") if b.get("note") is not None else b.get("reason"), "note", 4000, required=True)
    status = "failed" if action == "fail" else "blocked"
    conn.execute("UPDATE tasks SET status=?, note=?, lease_until=NULL, updated_at=? WHERE id=?",
                 (status, note, now_s(), t["id"]))
    release_locks(conn, t["id"])
    add_work_note(conn, t, actor, b)
    if action == "fail":
        bump_stats(conn, t, "failed")
    emit(conn, watchers(conn, t, actor), f"task.{status}",
         {"task_id": t["id"], "title": t["title"], "agent": actor, "note": note[:600],
          "project_id": t.get("project_id")}, t["id"], t.get("project_id"))
    return {"task": get_task(conn, t["id"])}


def act_reassign(conn, actor, t, b, action):
    """handoff / delegate（负责人自己转）和 reassign（管事的人改派）是同一件事：换负责人。"""
    boss = actor in (OWNER, manager_of(conn, t))
    if action in ("handoff", "delegate"):
        if actor != t["assignee"] and not boss:
            raise HubError(403, f"只有现在负责的人、项目经理和 {OWNER} 能转交")
    elif not boss and actor != t["created_by"]:
        raise HubError(403, f"只有建任务的人、项目经理和 {OWNER} 能改派")
    if t["type"] == "approval":
        raise HubError(409, "审批任务不能转给别人")
    if t["status"] in TERMINAL:
        raise HubError(409, f"任务已经 {t['status']}，不能再转")
    to = s_str(b.get("to_agent"), "to_agent", 32, required=True)
    a = get_agent(conn, to)
    if not a or a["kind"] not in ("agent", "chief"):
        raise HubError(400, f"to_agent 不认识或不能接活：{to}")
    if to == t["assignee"]:
        raise HubError(409, f"任务本来就在 {to} 手里")
    if not a["online"] and not (actor == OWNER and b.get("force") is True):
        raise HubError(409, offline_msg(conn, to))
    if t["handoff_count"] >= MAX_HANDOFFS and actor != OWNER:
        emit(conn, [OWNER], "task.handoff_limit", {"task_id": t["id"], "title": t["title"],
                                                   "handoffs": t["handoff_count"]}, t["id"], t.get("project_id"))
        raise HubError(409, f"转交已到上限（{MAX_HANDOFFS} 次），停住等 {OWNER} 定")
    note = s_str(b.get("note"), "note", 4000)
    release_locks(conn, t["id"])
    was = t["status"]
    conn.execute("UPDATE tasks SET assignee=?, role=?, handoff_count=handoff_count+1, lease_until=NULL,"
                 " claimed_at=NULL, claim_id=NULL, updated_at=? WHERE id=?",
                 (to, s_str(b.get("role"), "role", 60), now_s(), t["id"]))
    conn.execute("INSERT INTO notes (task_id, agent, body, created_at) VALUES (?,?,?,?)",
                 (t["id"], actor, f"转交给 {to}：{note or '（没写说明）'}", now_s()))
    if t["assignee"] != actor:
        emit(conn, [t["assignee"]], "task.unassigned",
             {"task_id": t["id"], "title": t["title"], "by": actor, "to": to}, t["id"], t.get("project_id"))
    emit(conn, watchers(conn, t, actor), "task.handoff",
         {"task_id": t["id"], "title": t["title"], "from": t["assignee"], "to": to, "by": actor, "note": note[:300],
          "project_id": t.get("project_id")}, t["id"], t.get("project_id"))
    nt = get_task(conn, t["id"])
    if was in ("pending", "doing", "blocked", "failed"):
        make_ready(conn, nt)
    return {"task": get_task(conn, t["id"])}


def deps_done(conn, t):
    for d in t["depends_on"]:
        u = get_task(conn, d)
        if u and u["status"] not in TERMINAL:
            return False
    return True


def snapshot_spec(conn, t, actor, why):
    """任务要求（含验收、交付物、工时、负责人）被改之前，把当时的版本存进历史，不覆盖。"""
    snapshot(conn, "spec", t["id"], t.get("project_id"), t["rev"], actor, why,
             {"title": t["title"], "spec": t["spec"], "acceptance": t["acceptance"], "deliverable": t["deliverable"],
              "est_hours": t["est_hours"], "assignee": t["assignee"]})


SUPPLEMENT_MAX = 4000
SPEC_MAX = 20000


def act_retry(conn, actor, t, b):
    if not is_boss(conn, actor, t):
        raise HubError(403, f"只有建任务的人、项目经理和 {OWNER} 能重试")
    if t["status"] not in ("failed", "blocked"):
        raise HubError(409, f"只有 failed / blocked 的任务能重试，现在是 {t['status']}")
    supplement = s_str(b.get("supplement"), "supplement", SUPPLEMENT_MAX)  # 补充信息 / 反馈：写进要求，再重新派出
    if supplement and t["type"] == "approval":
        raise HubError(400, "审批任务没有要求可补充，直接重试就行")
    if t["retry_count"] >= MAX_RETRIES and actor != OWNER:
        emit(conn, [OWNER], "task.retry_exhausted", {"task_id": t["id"], "title": t["title"],
                                                     "retries": t["retry_count"]}, t["id"], t.get("project_id"))
        raise HubError(409, f"已经重试 {t['retry_count']} 次，到上限了（{MAX_RETRIES} 次），停住等 {OWNER} 定")
    if supplement:
        rev = t["rev"] + 1
        add = f"\n\n【第 {rev} 版补充 · {actor}】{supplement}"
        head = t["spec"]
        if len(head) + len(add) > SPEC_MAX:  # 补充必须完整留着；放不下就缩前文（旧版本在历史里）
            head = head[:max(0, SPEC_MAX - len(add) - 30)] + "\n…（前文太长已省略，完整旧版见历史）"
        snapshot_spec(conn, t, actor, f"补充信息前的第 {t['rev']} 版")
        conn.execute("UPDATE tasks SET spec=?, rev=rev+1 WHERE id=?", ((head + add)[:SPEC_MAX], t["id"]))
        conn.execute("INSERT INTO notes (task_id, agent, body, created_at) VALUES (?,?,?,?)",
                     (t["id"], actor, f"第 {rev} 版补充：{supplement}", now_s()))
    release_locks(conn, t["id"])
    conn.execute("UPDATE tasks SET status='waiting', retry_count=retry_count+1, lease_until=NULL, claimed_at=NULL,"
                 " claim_id=NULL, updated_at=? WHERE id=?", (now_s(), t["id"]))
    nt = get_task(conn, t["id"])
    if deps_done(conn, nt):
        make_ready(conn, nt)
    return {"task": get_task(conn, t["id"])}


def act_cancel(conn, actor, t, b):
    if not is_boss(conn, actor, t):
        raise HubError(403, f"只有建任务的人、项目经理和 {OWNER} 能取消")
    if t["status"] in TERMINAL:
        return {"task": t, "duplicate": True}
    release_locks(conn, t["id"])
    conn.execute("UPDATE tasks SET status='cancelled', lease_until=NULL, note=?, updated_at=? WHERE id=?",
                 (s_str(b.get("note"), "note", 2000, default=t["note"]), now_s(), t["id"]))
    emit(conn, {t["assignee"], *watchers(conn, t, actor)}, "task.cancelled",
         {"task_id": t["id"], "title": t["title"], "by": actor, "project_id": t.get("project_id")},
         t["id"], t.get("project_id"))
    if t.get("project_id"):
        release_ready(conn, t["project_id"])
    return {"task": get_task(conn, t["id"])}


def act_pause(conn, actor, t, b, resume):
    if actor not in (OWNER, manager_of(conn, t)):
        raise HubError(403, f"只有 {OWNER} 和项目经理能暂停 / 恢复任务")
    if resume:
        if t["status"] != "paused":
            raise HubError(409, f"任务没在暂停，现在是 {t['status']}")
        conn.execute("UPDATE tasks SET status='waiting', paused_from=NULL, updated_at=? WHERE id=?",
                     (now_s(), t["id"]))
        nt = get_task(conn, t["id"])
        if deps_done(conn, nt):
            make_ready(conn, nt)
    else:
        if t["status"] not in ("waiting", "pending", "doing"):
            raise HubError(409, f"现在是 {t['status']}，没法暂停")
        release_locks(conn, t["id"])
        conn.execute("UPDATE tasks SET status='paused', paused_from=?, lease_until=NULL, claim_id=NULL,"
                     " updated_at=? WHERE id=?", (t["status"], now_s(), t["id"]))
        emit(conn, [t["assignee"]], "task.paused",
             {"task_id": t["id"], "title": t["title"], "by": actor, "note": s_str(b.get("note"), "note", 2000)},
             t["id"], t.get("project_id"))
    return {"task": get_task(conn, t["id"])}


def revise_task(conn, actor, t, b):
    """改任务要求（“3 分钟改成 2 分钟”）。版本号 +1；正在做的人必须确认新版本才能交活。
    已做完的任务 reopen=true 时重新打开，没开工的下游退回等待，已开工的下游收到通知。"""
    if actor not in (OWNER, manager_of(conn, t)):
        raise HubError(403, f"只有 {OWNER} 和项目经理能改任务要求")
    if t["type"] == "approval":
        raise HubError(409, "审批任务没有要求可改")
    if t["status"] == "cancelled":
        raise HubError(409, "任务已经取消了")
    reopen = b.get("reopen") is True
    if t["status"] == "done" and not reopen:
        raise HubError(409, "任务已经做完了。要返工就带 reopen=true")
    fields, changed = {}, []
    for k, mx in (("title", 200), ("spec", 20000), ("acceptance", 4000), ("deliverable", 1000)):
        if b.get(k) is not None:
            fields[k] = s_str(b[k], k, mx, required=(k == "title"))
            changed.append(k)
    if b.get("est_hours") is not None:
        fields["est_hours"] = s_num(b["est_hours"], "est_hours", 0, 2000)
        changed.append("est_hours")
    reason = s_str(b.get("reason") if b.get("reason") is not None else b.get("note"), "reason", 4000)
    if not changed and not reason:
        raise HubError(400, "没说要改什么：至少给 spec / title / acceptance / est_hours / reason 里的一个")
    if "spec" not in fields and reason:
        fields["spec"] = (t["spec"] + f"\n\n【第 {t['rev'] + 1} 版变更 · {actor}】{reason}")[:20000]
    snapshot_spec(conn, t, actor, f"改要求前的第 {t['rev']} 版")
    sets = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE tasks SET {sets}, rev=rev+1, updated_at=? WHERE id=?",
                 (*fields.values(), now_s(), t["id"]))
    conn.execute("INSERT INTO notes (task_id, agent, body, created_at) VALUES (?,?,?,?)",
                 (t["id"], actor, f"第 {t['rev'] + 1} 版变更：{reason or '改了 ' + '、'.join(changed)}", now_s()))
    data = {"task_id": t["id"], "title": fields.get("title", t["title"]), "rev": t["rev"] + 1, "by": actor,
            "reason": reason[:1000], "changed": changed or ["spec"], "project_id": t.get("project_id")}
    if t["status"] == "doing":
        emit(conn, [t["assignee"]], "task.revised", dict(data, must_ack=True), t["id"], t.get("project_id"))
    elif t["status"] == "done":
        bump_stats(conn, t, "reworked")
        conn.execute("UPDATE tasks SET status='waiting', progress=0, done_at=NULL, claim_id=NULL WHERE id=?",
                     (t["id"],))
        for r in conn.execute("SELECT * FROM tasks WHERE project_id=? AND id!=?", (t.get("project_id"), t["id"])).fetchall():
            d = task_out(r)
            if t["id"] not in d["depends_on"]:
                continue
            if d["status"] == "pending" and d["type"] == "work":
                conn.execute("UPDATE tasks SET status='waiting', updated_at=? WHERE id=?", (now_s(), d["id"]))
                emit(conn, [d["assignee"]], "task.unassigned",
                     {"task_id": d["id"], "title": d["title"], "by": actor, "reason": "上游返工，先等着"},
                     d["id"], d.get("project_id"))
            elif d["status"] in ("doing", "done"):
                emit(conn, {d["assignee"], OWNER} - {actor}, "task.upstream_changed",
                     {"task_id": d["id"], "title": d["title"], "upstream": t["id"], "reason": reason[:600],
                      "project_id": d.get("project_id")}, d["id"], d.get("project_id"))
        nt = get_task(conn, t["id"])
        if deps_done(conn, nt):
            make_ready(conn, nt)
    else:
        emit(conn, [t["assignee"]], "task.revised", dict(data, must_ack=False), t["id"], t.get("project_id"))
    return {"task": get_task(conn, t["id"])}


def act_ack_revision(conn, actor, t, b):
    if actor != t["assignee"]:
        raise HubError(403, "只有现在负责的人能确认新要求")
    rev = s_num(b.get("rev"), "rev", 1, 1e6)
    if rev is None or int(rev) != t["rev"]:
        raise HubError(409, f"要确认的是第 {t['rev']} 版，rev 没给对", rev=t["rev"])
    conn.execute("UPDATE tasks SET acked_rev=rev, updated_at=? WHERE id=?", (now_s(), t["id"]))
    emit(conn, watchers(conn, t, actor), "task.revision_acked",
         {"task_id": t["id"], "title": t["title"], "agent": actor, "rev": t["rev"],
          "note": s_str(b.get("note"), "note", 1000), "project_id": t.get("project_id")}, t["id"], t.get("project_id"))
    return {"task": get_task(conn, t["id"])}


def act_approve(conn, actor, t, b):
    """审批只认用户本人。agent 的口令点不动，不管任务里怎么写。"""
    if actor != OWNER:
        raise HubError(403, f"审批只能 {OWNER} 本人点")
    if t["type"] != "approval" or t["status"] != "pending":
        raise HubError(409, "这个任务现在不是在等审批")
    if not isinstance(b.get("approved"), bool):
        raise HubError(400, "approved 必填（true / false）")
    note = s_str(b.get("note"), "note", 4000)
    if b["approved"]:
        snapshot_result(conn, t, actor, "放行时覆盖旧成果，旧成果存档")
        conn.execute("UPDATE tasks SET status='done', progress=100, result=?, done_at=?, updated_at=? WHERE id=?",
                     (note or "已放行", now_s(), now_s(), t["id"]))
        touch_project(conn, t)
        if t.get("project_id"):
            release_ready(conn, t["project_id"])
        else:
            for r in conn.execute("SELECT * FROM tasks WHERE status='waiting' AND project_id IS NULL").fetchall():
                d = task_out(r)
                if t["id"] in d["depends_on"] and deps_done(conn, d):
                    make_ready(conn, d)
    else:
        conn.execute("UPDATE tasks SET status='blocked', note=?, updated_at=? WHERE id=?",
                     (f"审批被拒绝：{note}", now_s(), t["id"]))
        emit(conn, {t["created_by"], manager_of(conn, t), OWNER}, "task.approval_denied",
             {"task_id": t["id"], "title": t["title"], "note": note[:600], "project_id": t.get("project_id")},
             t["id"], t.get("project_id"))
    return {"task": get_task(conn, t["id"])}


ACTIONS = {
    "claim": act_claim, "progress": act_progress, "complete": act_complete,
    "fail": lambda c, a, t, b: act_fail_block(c, a, t, b, "fail"),
    "block": lambda c, a, t, b: act_fail_block(c, a, t, b, "block"),
    "handoff": lambda c, a, t, b: act_reassign(c, a, t, b, "handoff"),
    "delegate": lambda c, a, t, b: act_reassign(c, a, t, b, "delegate"),
    "reassign": lambda c, a, t, b: act_reassign(c, a, t, b, "reassign"),
    "retry": act_retry, "cancel": act_cancel,
    "pause": lambda c, a, t, b: act_pause(c, a, t, b, False),
    "resume": lambda c, a, t, b: act_pause(c, a, t, b, True),
    "revise": revise_task, "ack-revision": act_ack_revision, "approve": act_approve,
}


def task_action(actor, tid, action, b):
    with tx() as conn:
        t = need_task(conn, tid)
        if not can_view(conn, actor, t):
            raise HubError(403, "这个任务跟你没关系")
        return ACTIONS[action](conn, actor, t, b)


# ---------------------------------------------------------------- 留言 / 笔记
def send_message(conn, actor, b, task_id=None, project_id=None):
    to = s_str(b.get("to_agent"), "to_agent", 32, required=True)
    if not is_worker(conn, to):
        raise HubError(400, f"to_agent 不认识：{to}")
    body = s_str(b.get("body"), "body", 20000, required=True)
    kind = s_str(b.get("kind"), "kind", 20, default="note") or "note"
    if kind not in ("note", "handoff", "feedback", "question", "directive"):
        raise HubError(400, "kind 只能是 note / handoff / feedback / question / directive")
    t = None
    if task_id:
        t = need_task(conn, task_id)
        if not can_view(conn, actor, t):
            raise HubError(403, "这个任务跟你没关系")
        project_id = t.get("project_id")
    cid = s_str(b.get("client_id"), "client_id", 80)
    if cid:
        r = conn.execute("SELECT id FROM messages WHERE from_agent=? AND client_id=?", (actor, cid)).fetchone()
        if r:
            return {"message_id": r["id"], "duplicate": True}
    cur = conn.execute("INSERT INTO messages (task_id, project_id, from_agent, to_agent, kind, body, client_id,"
                       " created_at) VALUES (?,?,?,?,?,?,?,?)",
                       (task_id, project_id, actor, to, kind, body, cid or None, now_s()))
    emit(conn, [to], "message", {"task_id": task_id, "project_id": project_id, "from": actor, "to": to,
                                 "kind": kind, "body": body[:4000], "message_id": cur.lastrowid,
                                 "title": t["title"] if t else ""}, task_id, project_id)
    return {"message_id": cur.lastrowid}


def list_messages(conn, actor, task_id=None, project_id=None):
    if task_id:
        t = need_task(conn, task_id)
        if not can_view(conn, actor, t):
            raise HubError(403, "这个任务跟你没关系")
        rows = conn.execute("SELECT * FROM messages WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        boss = actor in (OWNER, manager_of(conn, t))
    else:
        p = get_project_row(conn, project_id)
        if not p:
            raise HubError(404, "project not found")
        rows = conn.execute("SELECT * FROM messages WHERE project_id=? ORDER BY id DESC LIMIT 300",
                            (project_id,)).fetchall()[::-1]
        boss = actor in (OWNER, p["manager"])
    return [dict(r) for r in rows if boss or actor in (r["from_agent"], r["to_agent"])]


def read_message(conn, actor, mid):
    r = conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
    if not r:
        raise HubError(404, "message not found")
    if r["to_agent"] != actor:
        raise HubError(403, "只有收件人能标已读")
    if not r["read_at"]:
        conn.execute("UPDATE messages SET read_at=? WHERE id=?", (now_s(), mid))
        emit(conn, [r["from_agent"]], "message.read", {"task_id": r["task_id"], "message_id": int(mid), "by": actor},
             r["task_id"], r["project_id"])
    return {"message_id": int(mid)}


def add_note(conn, actor, tid, b):
    t = need_task(conn, tid)
    if actor not in (t["assignee"], OWNER, manager_of(conn, t), t["created_by"]):
        raise HubError(403, f"只有现在负责的人、建任务的人、项目经理和 {OWNER} 能写笔记")
    if t["status"] in TERMINAL:
        raise HubError(409, "任务已经结束了，不能再写笔记")
    body = s_str(b.get("body"), "body", 4000, required=True)
    cur = conn.execute("INSERT INTO notes (task_id, agent, body, created_at) VALUES (?,?,?,?)",
                       (tid, actor, body, now_s()))
    return {"note_id": cur.lastrowid}
