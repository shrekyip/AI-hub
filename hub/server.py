#!/usr/bin/env python3
"""Agent Hub v1.4 — 入口：HTTP 接口、认人、审计、看板页面。

启动：
  set -a; . ./.env; set +a; python3 server.py
必须配 HUB_TOKENS（每家一个口令，含用户本人），否则拒绝启动。
默认只监听 127.0.0.1:8765，对外由 Caddy 加 TLS 转发（见 Caddyfile.example）。

文件分工（都只用 Python 标准库）：
  core.py      任务状态机、口令、事件、文件锁——所有权限规则都在这
  projects.py  项目、多方方案、计划、日程、变更指令、推进循环
  chief.py     Claude 统筹（没配 API key 时自动用兜底规则）
  notify.py    Telegram / 邮件 / 企业微信推送，Telegram 回指令
  ui.html      看板
"""
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import core
import projects
import chief
import notify
import nextjob
import export
import files
from core import OWNER, HubError, rd, tx

STOP = threading.Event()
_fail = {}
_fail_lock = threading.Lock()
TASK_ACTIONS = set(core.ACTIONS)


def qint(q, name, default=None, lo=0, hi=10 ** 12):
    v = q.get(name, [None])[0]
    if v in (None, ""):
        return default
    try:
        n = int(v)
    except ValueError:
        raise HubError(400, f"{name} 得是整数")
    if not lo <= n <= hi:
        raise HubError(400, f"{name} 超范围")
    return n


class Hub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 75
    server_version = "AgentHub/" + core.VERSION
    sys_version = ""

    def log_message(self, *a):
        pass

    # ------------------------------------------------------------ 基础
    def ip(self):
        # 只信自己的反向代理带来的 X-Forwarded-For，而且取最后一段（代理自己写的那段，访客伪造不了）
        fwd = self.headers.get("X-Forwarded-For", "")
        if fwd and core.is_trusted_proxy(self.client_address[0]):
            return fwd.split(",")[-1].strip()[:60]
        return self.client_address[0]

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._status = code

    def send_text(self, code, text, ctype="text/plain; charset=utf-8", disposition=None):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._status = code

    def body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise HubError(400, "Content-Length 不对")
        if n > core.MAX_BODY:
            self.close_connection = True
            raise HubError(413, f"请求体太大（上限 {core.MAX_BODY} 字节）")
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        if len(raw) != n:
            raise HubError(400, "请求体没传完整")
        try:
            b = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HubError(400, "请求体不是合法的 JSON（是不是被截断了？）什么都没改")
        if not isinstance(b, dict):
            raise HubError(400, "请求体得是一个 JSON 对象")
        return b

    def auth(self):
        """按请求头里的口令认人。不再接受网址里的 ?token=，也没有共用口令。"""
        who = core.who_is(self.headers.get("X-Hub-Token", ""))
        if who:
            # 口令对就放行。锁定只拦继续猜的人，不连累带着正确口令的人：
            # 前面的代理如果传不过来真实 IP（所有访客看起来是同一个来源），按 IP 整体封锁等于谁都能让中枢停摆。
            # 口令是长随机串，靠猜撞不出来；锁定的作用是让猜的人拿不到有用的回应、并留下记录。
            return who
        ip = self.ip()
        with _fail_lock:
            hits = [t for t in _fail.get(ip, []) if time.time() - t < 300]
            locked = len(hits) >= 20
            if not locked:
                hits.append(time.time())
            _fail[ip] = hits
        if locked:
            raise HubError(429, "口令错太多次，过 5 分钟再试")
        raise HubError(401, "unauthorized: 口令不对或没带（请求头 X-Hub-Token）")

    def actor(self, b):
        """口令说了算。body 里如果也报了名字，必须和口令对得上，否则当冒充处理。"""
        who = self.auth()
        claimed = b.get("agent") or b.get("from_agent") or b.get("name") or ""
        if claimed and claimed != who:
            raise HubError(403, "口令和报的名字对不上，不能替别家干活")
        core.touch(who)
        return who

    def audit(self, who):
        try:
            with tx() as conn:
                conn.execute("INSERT INTO audit (at, agent, method, path, status, ip) VALUES (?,?,?,?,?,?)",
                             (core.now_s(), who, self.command, self.path.split("?")[0][:200],
                              getattr(self, "_status", 0), self.ip()))
        except Exception:  # noqa: BLE001 - 审计写不进去不影响请求本身
            pass

    def handle_one(self, fn):
        self._status, self._who = 0, None
        try:
            fn()
        except HubError as e:
            try:
                self.send_json(e.status, dict({"ok": False, "error": e.msg}, **e.extra))
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception as e:  # noqa: BLE001 - 任何没料到的错都回 500，不让连接直接断掉
            print(f"[hub] {self.command} {self.path} 出错：{type(e).__name__}: {e}", flush=True)
            try:
                self.send_json(500, {"ok": False, "error": "中枢内部出错了，这次请求什么都没改"})
            except OSError:
                pass
        if self.command == "POST" or self._status in (401, 403, 429):
            self.audit(self._who)

    def do_GET(self):
        self.handle_one(self.route_get)

    def do_HEAD(self):
        # 只给探活用：页面和 /health。其余接口（尤其是长连接）不接受 HEAD
        def go():
            if urlparse(self.path).path in ("/", "/ui", "/ui/", "/health"):
                return self.route_get()
            raise HubError(405, "HEAD 只支持 / 和 /health")
        self.handle_one(go)

    def do_POST(self):
        self.handle_one(self.route_post)

    def ok(self, obj=None, code=200):
        self.send_json(code, dict({"ok": True}, **(obj or {})))

    # ------------------------------------------------------------ GET
    def route_get(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        parts = [p for p in u.path.split("/") if p]
        if u.path in ("/", "/ui", "/ui/"):
            return self.page()
        if u.path == "/health":
            with rd() as conn:
                conn.execute("SELECT 1").fetchone()
            return self.ok({"hub": "agent-hub", "version": core.VERSION, "time": core.now_s()})
        if parts[:1] != ["api"]:
            raise HubError(404, "not found")
        who = self._who = self.auth()
        core.touch(who)
        if parts == ["api", "me"]:
            return self.ok({"agent": who, "owner": who == OWNER, "version": core.VERSION,
                            "default_proposers": core.DEFAULT_PROPOSERS, "source_url": core.SOURCE_URL})
        if parts == ["api", "agent", "next"]:
            if q.get("preview", [""])[0] and who == OWNER:
                with rd() as conn:
                    tgt = q.get("as", [""])[0]
                    if not core.get_agent(conn, tgt):
                        raise HubError(404, "没有这个智能体")
                r = nextjob.agent_next(tgt, preview=True, plain=q.get("style", [""])[0] == "plain")
                return self.ok(r) if q.get("format", [""])[0] == "json" else self.send_text(200, r["brief"] + "\n")
            r = nextjob.agent_next(who, claim=q.get("claim", ["0"])[0] in ("1", "true", "yes"),
                                   plain=q.get("style", [""])[0] == "plain")
            if q.get("format", [""])[0] == "json":
                return self.ok(r)
            return self.send_text(200, r["brief"] + "\n")
        if parts == ["api", "agents"]:
            with rd() as conn:
                last = conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
                rows = []
                for r in conn.execute("SELECT * FROM agents ORDER BY name"):
                    a = core.agent_out(r)
                    a["lag_events"] = max(0, last - a["event_cursor"]) if a["cursor_init"] else None
                    if who != OWNER:
                        a.pop("cost", None)
                    rows.append(a)
            return self.ok({"agents": rows, "offline_after_sec": core.OFFLINE_SEC})
        if parts == ["api", "events", "poll"]:
            return self.poll(who, q)
        if parts == ["api", "events"]:
            return self.sse(who, q)
        if parts == ["api", "overview"]:
            with rd() as conn:
                return self.ok(projects.overview(conn, who))
        if parts == ["api", "locks"]:
            with rd() as conn:
                return self.ok({"locks": [dict(r) for r in conn.execute("SELECT * FROM locks ORDER BY path")]})
        if parts == ["api", "tasks"]:
            return self.list_tasks(who, q)
        if len(parts) >= 3 and parts[1] == "tasks":
            tid = parts[2]
            with rd() as conn:
                t = core.need_task(conn, tid)
                if not core.can_view(conn, who, t):
                    raise HubError(403, "这个任务跟你没关系")
                if len(parts) == 3:
                    return self.ok({"task": core.task_full(conn, t)})
                if parts[3] == "trace" and len(parts) == 4:
                    return self.send_text(200, export.build_task_trace_markdown(conn, who, tid), "text/markdown; charset=utf-8",
                                          f'attachment; filename="{tid}-trace.md"')
                if parts[3] == "timeline" and len(parts) == 4:
                    return self.ok(projects.task_timeline(conn, who, tid))
                if parts[3] == "messages":
                    return self.ok({"messages": core.list_messages(conn, who, task_id=tid)})
                if parts[3] == "notes":
                    return self.ok({"notes": core.task_full(conn, t)["notes"]})
            if parts[3] == "wait":
                return self.wait_task(tid, q)
        if parts[:2] == ["api", "files"]:
            return self.files_get(who, parts, q)
        if parts == ["api", "projects"]:
            with rd() as conn:
                rows = [projects.project_brief(conn, p) for p in conn.execute(
                    "SELECT * FROM projects ORDER BY updated_at DESC LIMIT 200")
                    if projects.can_see_project(conn, who, p)]
            return self.ok({"projects": rows})
        if parts == ["api", "projects", "history"]:
            def one(k, d=""):
                return (q.get(k) or [d])[0]
            try:
                off, lim = int(one("offset", "0")), int(one("limit", "30"))
            except ValueError:
                raise HubError(400, "offset 和 limit 要是整数")
            with rd() as conn:
                return self.ok(projects.history(conn, who, one("q"), one("status", "all"), one("kind", "all"), off, lim))
        if len(parts) >= 3 and parts[1] == "projects":
            with rd() as conn:
                if len(parts) == 3:
                    return self.ok({"project": projects.project_view(conn, who, parts[2])})
                if parts[3] == "messages":
                    return self.ok({"messages": core.list_messages(conn, who, project_id=parts[2])})
                if parts[3] == "trace" and len(parts) == 4:
                    md = export.build_trace_markdown(conn, who, parts[2])
                    return self.send_text(200, md, "text/markdown; charset=utf-8",
                                          f'attachment; filename="{export.filename(conn, parts[2])[:-3]}-trace.md"')
                if parts[3] == "export" and len(parts) == 4:
                    md = export.build_markdown(conn, who, parts[2])
                    return self.send_text(200, md, "text/markdown; charset=utf-8",
                                          f'attachment; filename="{export.filename(conn, parts[2])}"')
        raise HubError(404, "not found")

    def files_get(self, who, parts, q):
        if len(parts) == 2:
            with rd() as conn:
                return self.ok({"files": files.listing(conn, who, q.get("project", [""])[0] or None, q.get("task", [""])[0] or None)})
        if len(parts) != 3:
            raise HubError(404, "not found")
        with rd() as conn:
            r, path = files.open_for_download(conn, who, parts[2])
        size = os.path.getsize(path)
        from urllib.parse import quote
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(r["name"]))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self._status = 200
        if self.command != "HEAD":
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

    def list_tasks(self, who, q):
        conds, args = [], []
        for col, key in (("assignee", "assigned_to"), ("status", "status"), ("project_id", "project")):
            v = q.get(key, [""])[0]
            if v:
                conds.append(f"{col}=?")
                args.append(v)
        sql = "SELECT * FROM tasks" + (" WHERE " + " AND ".join(conds) if conds else "") \
              + " ORDER BY updated_at DESC LIMIT ?"
        limit = qint(q, "limit", 100, 1, 500)
        with rd() as conn:
            rows = [core.task_out(r) for r in conn.execute(sql, (*args, limit))]
            rows = [t for t in rows if core.can_view(conn, who, t)]
        self.ok({"tasks": rows})

    def wait_task(self, tid, q):
        """等一个任务出结果（原来的“委派回据”）：到 done / failed / blocked / cancelled 就回，最多 25 秒。"""
        deadline = time.time() + min(25, qint(q, "timeout", 25, 0, 25))
        while True:
            with rd() as conn:
                t = core.need_task(conn, tid)
            if t["status"] in ("done", "failed", "blocked", "cancelled") or time.time() >= deadline:
                return self.ok({"task": t, "timed_out": t["status"] not in ("done", "failed", "blocked", "cancelled")})
            time.sleep(0.5)

    def poll(self, who, q):
        since = qint(q, "since_id")
        with rd() as conn:
            since = core.resolve_cursor(conn, who, since)
        deadline = time.time() + 25
        while True:
            with rd() as conn:
                evs = core.fetch_events(conn, who, since)
            if evs or time.time() >= deadline or STOP.is_set():
                return self.ok({"events": evs, "last_id": evs[-1]["id"] if evs else since})
            time.sleep(1)

    def sse(self, who, q):
        since = qint(q, "since_id")
        with rd() as conn:
            since = core.resolve_cursor(conn, who, since)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self._status = 200
        self.wfile.write(f": hub 已接通，{who} 挂着就行\n\n".encode())
        n = 0
        while not STOP.is_set():
            with rd() as conn:
                evs = core.fetch_events(conn, who, since)
            for ev in evs:
                since = ev["id"]
                self.wfile.write(f"id: {ev['id']}\nevent: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
            n += 1
            if evs or n % 10 == 0:
                self.wfile.write(b": ping\n\n")
                core.touch(who)
            self.wfile.flush()
            time.sleep(2)

    def page(self):
        try:
            with open(os.path.join(core.HERE, "ui.html"), "rb") as f:
                body = f.read()
        except OSError:
            raise HubError(404, "ui.html 没和 server.py 放在一起")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline';"
                         " img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._status = 200

    # ------------------------------------------------------------ POST
    def route_post(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        self._who = core.who_is(self.headers.get("X-Hub-Token", ""))
        if parts == ["api", "files"]:
            if not self._who:
                raise HubError(401, "unauthorized: 口令不对或没带（请求头 X-Hub-Token）")
            return self.ok({"file": files.receive(self, self._who, parse_qs(u.query))}, 201)
        b = self.body()
        if parts[:1] != ["api"]:
            raise HubError(404, "not found")
        who = self.actor(b)
        if parts == ["api", "agents", "heartbeat"]:
            return self.ok({"agent": who})
        if parts == ["api", "notify", "test"]:
            return self.ok(notify.send_test(who))
        if len(parts) == 4 and parts[1] == "tasks" and parts[3] in TASK_ACTIONS:
            return self.ok(core.task_action(who, parts[2], parts[3], b))
        # 其余写操作：先在一个事务里做完并提交，再回包。回了 ok 就一定已经落库。
        with tx() as conn:
            res, code = self.write(conn, who, parts, b)
        self.ok(res, code)

    def write(self, conn, who, parts, b):
        if len(parts) == 4 and parts[1] == "files" and parts[3] in ("delete", "keep"):
            if parts[3] == "delete":
                return files.delete(conn, who, parts[2]), 200
            return {"file": files.keep(conn, who, parts[2], b.get("days"))}, 200
        if parts == ["api", "agents", "register"]:
            return projects.register_agent(conn, who, b), 200
        if parts == ["api", "agents", "match"]:
            needs = core.s_list(b.get("needs"), "needs", 8, 40)
            return {"matches": projects.rank_agents(conn, needs, core.s_num(b.get("est_hours"), "est_hours",
                                                                            0, 2000, 1))}, 200
        if parts == ["api", "events", "ack"]:
            last = core.s_num(b.get("last_id"), "last_id", 0, 10 ** 12)
            if last is None:
                raise HubError(400, "last_id 必填")
            return {"agent": who, "cursor": core.ack_events(conn, who, last)}, 200
        if len(parts) == 3 and parts[1] == "registry":
            return projects.set_registry(conn, who, parts[2], b), 200
        if parts == ["api", "tasks"]:
            return core.create_task(conn, who, b), 201
        if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "messages":
            return core.send_message(conn, who, b, task_id=parts[2]), 201
        if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "notes":
            return core.add_note(conn, who, parts[2], b), 201
        if len(parts) == 6 and parts[1] == "tasks" and parts[3] == "messages" and parts[5] == "read":
            return core.read_message(conn, who, parts[4]), 200
        if parts == ["api", "chief", "backend"]:
            return chief.set_backend(conn, who, b.get("backend")), 200
        if parts == ["api", "projects"]:
            return projects.create_project(conn, who, b), 201
        if len(parts) >= 4 and parts[1] == "projects":
            pid, rest = parts[2], parts[3:]
            if rest == ["proposals"]:
                return projects.add_proposal(conn, who, pid, b, "agent"), 201
            if rest == ["synthesize"]:
                if who != OWNER:
                    raise HubError(403, f"只有 {OWNER} 能催综合")
                p = projects.need_project(conn, pid)
                if p["status"] not in ("proposing", "awaiting_approval"):
                    raise HubError(409, f"项目现在是 {p['status']}，不能重新综合")
                conn.execute("UPDATE projects SET status='proposing', plan_status='', propose_deadline=?,"
                             " feedback=?, updated_at=? WHERE id=?",
                             (core.now_s(), core.s_str(b.get("feedback"), "feedback", 4000), core.now_s(), pid))
                core.kv_set(conn, f"synth_wait:{pid}", "0")
                return {"project_id": pid, "status": "proposing"}, 200
            if rest == ["plan", "choose"]:
                return projects.choose_proposal(conn, who, pid, b), 200
            if rest == ["plan", "edit"]:
                return projects.edit_plan(conn, who, pid, b), 200
            if rest == ["plan", "approve"]:
                return projects.approve_plan(conn, who, pid, b), 200
            if rest in (["pause"], ["resume"], ["cancel"], ["requires"]):
                return projects.project_control(conn, who, pid, rest[0], b), 200
            if rest == ["messages"]:
                if not projects.can_see_project(conn, who, projects.need_project(conn, pid)):
                    raise HubError(403, "这个项目跟你没关系")
                return core.send_message(conn, who, b, project_id=pid), 201
            if rest == ["directives"]:
                return projects.create_directive(conn, who, pid, b), 201
            if len(rest) == 3 and rest[0] == "directives" and rest[2] == "apply":
                try:
                    did = int(rest[1])
                except ValueError:
                    raise HubError(400, "变更号得是整数")
                return projects.apply_directive(conn, who, pid, did, b), 200
        raise HubError(404, "not found")


def driver_loop():
    last_clean = 0
    while not STOP.is_set():
        STOP.wait(core.WATCHDOG_SEC)
        try:
            with tx() as conn:
                projects.driver_tick(conn)
                if time.time() - last_clean > 600:
                    last_clean = time.time()
                    files.cleanup(conn)
        except Exception as e:  # noqa: BLE001 - 推进循环自己不能死
            print(f"[driver] 出错 {type(e).__name__}: {e}，下一轮继续", flush=True)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def main():
    core.check_config()
    core.init_db()
    notify.start(STOP)
    chief.start(STOP)
    threading.Thread(target=driver_loop, daemon=True, name="driver").start()
    srv = Server((core.BIND, core.PORT), Hub)
    names = ", ".join(sorted(core.TOKENS))
    print(f"Agent Hub v{core.VERSION} 跑起来了：http://{core.BIND}:{core.PORT}/ui  数据库 {core.DB_PATH}", flush=True)
    print(f"  已配口令：{names}（用户本人：{OWNER}）", flush=True)
    weak = sorted(k for k, v in core.TOKENS.items() if len(v) < 32)
    if weak and not core.DEV:
        print(f"  提醒：{', '.join(weak)} 的口令不到 32 位。口令请用随机生成的长串"
              "（python3 -c \"import secrets;print(secrets.token_urlsafe(32))\"），不要自己起。", flush=True)
    print(f"  Claude 统筹：{chief.describe()}", flush=True)
    print(f"  推送渠道：{', '.join(core.PUSH_CHANNELS) or '一个都没配'}", flush=True)
    if core.BIND not in ("127.0.0.1", "::1", "localhost"):
        print(f"  提醒：监听的不是本机回环地址（{core.BIND}）。中枢自己不加密：只能绑内网或 Docker 网桥地址，"
              "前面挂 Caddy 上 https，8765 不要对公网放行。", flush=True)
        print("  可信代理（只信它们带来的访客 IP）：" + ", ".join(str(n) for n in core.TRUSTED_PROXIES), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STOP.set()


if __name__ == "__main__":
    sys.exit(main())
