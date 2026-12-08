"""测试脚手架：起中枢子进程、假的 Claude 接口和假的 Telegram 接口，提供调用和断言工具。"""
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HUB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOK = {"muse": "tok-muse-0123456789", "grok": "tok-grok-0123456789",
       "workbuddy": "tok-workbuddy-012345", "owner": "tok-owner-012345678"}
RESULTS = {"pass": 0, "fail": 0}


def check(name, cond, detail=""):
    if cond:
        RESULTS["pass"] += 1
        print(f"PASS  {name}")
    else:
        RESULTS["fail"] += 1
        print(f"FAIL  {name}  {detail}")


class Mock:
    """一个端口同时装假的 Anthropic /v1/messages 和假的 Telegram Bot API。"""

    def __init__(self, port):
        self.port, self.claude_calls, self.tg_sent, self.tg_updates = port, [], [], []
        self.plan_agent_override = None
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if "/getUpdates" in self.path:
                    ups, mock.tg_updates = mock.tg_updates, []
                    if not ups:
                        time.sleep(0.5)
                    return self._json({"ok": True, "result": ups})
                self._json({})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                b = json.loads(self.rfile.read(n).decode() or "{}")
                if "/sendMessage" in self.path:
                    mock.tg_sent.append(b.get("text", ""))
                    return self._json({"ok": True})
                if self.path == "/v1/messages":
                    tool = b["tools"][0]["name"]
                    user = b["messages"][0]["content"]
                    mock.claude_calls.append({"tool": tool, "key": self.headers.get("x-api-key"), "user": user,
                                              "tool_choice": b.get("tool_choice")})
                    return self._json({"content": [{"type": "tool_use", "name": tool, "input": mock.answer(tool, user)}],
                                       "usage": {"input_tokens": 1000, "output_tokens": 500},
                                       "stop_reason": "tool_use"})
                self._json({})

        self.srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def answer(self, tool, user):
        if tool == "submit_proposal":
            return {"summary": "Claude 的路径", "risks": "素材版权", "nodes": [
                {"key": "script", "title": "写脚本", "do": "写 3 分钟口播脚本", "capability": ["脚本"], "est_hours": 1},
                {"key": "cut", "title": "剪辑成片", "do": "按脚本剪 3 分钟成片", "capability": ["视频剪辑"],
                 "depends_on": ["script"], "est_hours": 2},
                {"key": "pub", "title": "发布到 YouTube", "do": "上传并回填链接", "capability": ["发布"],
                 "depends_on": ["cut"], "est_hours": 0.5, "needs_approval": True}]}
        if tool == "submit_plan":
            a = self.plan_agent_override
            return {"rationale": "脚本给 muse（写作强）；剪辑和发布给 grok（能登录平台）；封面文案我自己做，零边际成本。",
                    "based_on": ["claude", "grok"], "nodes": [
                        {"key": "script", "title": "写脚本", "do": "写 3 分钟口播脚本", "agent": a or "muse",
                         "capability": ["脚本"], "est_hours": 1, "deliverable": "script.md", "requires": ["产品卖点清单"]},
                        {"key": "cover", "title": "封面文案", "do": "写 3 条封面标题", "agent": "claude",
                         "capability": ["文案"], "est_hours": 0.2},
                        {"key": "cut", "title": "剪辑成片", "do": "按脚本剪 3 分钟成片", "agent": "grok", "role": "剪辑Bot",
                         "capability": ["视频剪辑"], "depends_on": ["script"], "est_hours": 2, "tools": ["heygen"]},
                        {"key": "pub", "title": "发布到 YouTube", "do": "上传并回填链接", "agent": "grok",
                         "capability": ["发布"], "depends_on": ["cut", "cover"], "est_hours": 0.5,
                         "needs_approval": True}]}
        if tool == "submit_changes":
            m = re.search(r'"task_id": "([A-Za-z0-9._-]+-cut)"', user)
            return {"analysis": "只影响剪辑这一步，时长从 3 分钟改 2 分钟，工时减半；脚本不用重写。",
                    "changes": [{"op": "revise", "task_id": m.group(1) if m else "x", "spec": "按脚本剪 2 分钟成片",
                                 "est_hours": 1, "reason": "用户看了样片，改成 2 分钟"}]}
        if tool == "submit_result":
            return {"ok": True, "result": "标题一 / 标题二 / 标题三"}
        return {}


class HubProc:
    def __init__(self, port, db, extra=None, tokens=None, keep_db=False):
        self.port, self.db = port, db
        for suf in (("", "-wal", "-shm") if not keep_db else ()):
            try:
                os.remove(db + suf)
            except OSError:
                pass
        env = dict(os.environ, HUB_TOKENS=",".join(f"{k}={v}" for k, v in (TOK if tokens is None else tokens).items()),
                   HUB_PORT=str(port), HUB_DB=db, HUB_DEV="1", HUB_WATCHDOG_SEC="1", HUB_BIND="127.0.0.1",
                   PYTHONUNBUFFERED="1")
        for k in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_HOST", "WECOM_WEBHOOK",
                  "PUSH_WEBHOOK", "HUB_PUBLIC_URL", "CLAUDE_CODE_OAUTH_TOKEN", "HUB_CHIEF_BACKEND", "HUB_CHIEF_CLI",
                  "HUB_CHIEF_CLI_HOME", "HUB_CHIEF_CLI_MODEL"):
            env.pop(k, None)
        env.update(extra or {})
        import atexit
        atexit.register(self.stop)
        self.log = open(db + ".log", "w")
        self.p = subprocess.Popen([sys.executable, os.path.join(HUB_DIR, "server.py")], env=env,
                                  stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(50):
            if self.p.poll() is not None:
                break
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request("GET", "/health")
                if c.getresponse().status == 200:
                    break
            except OSError:
                time.sleep(0.1)

    def alive(self):
        return self.p.poll() is None

    def stop(self):
        self.p.terminate()
        try:
            self.p.wait(5)
        except subprocess.TimeoutExpired:
            self.p.kill()

    def call(self, method, path, body=None, who="owner", raw=None, timeout=40, token=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        h = {"Content-Type": "application/json"}
        if token is not None:
            h["X-Hub-Token"] = token
        elif who:
            h["X-Hub-Token"] = TOK[who]
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        try:
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            txt = r.read().decode()
            try:
                return r.status, json.loads(txt)
            except ValueError:
                return r.status, {"raw": txt}
        except Exception as e:  # noqa: BLE001
            return None, {"exc": type(e).__name__}
        finally:
            c.close()

    def q(self, sql, args=()):
        c = sqlite3.connect(self.db)
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def task(self, tid, who="owner"):
        return self.call("GET", f"/api/tasks/{tid}", who=who)[1].get("task")

    def events(self, target, type_=None, task=None):
        sql, args = "SELECT type, data, task_id FROM events WHERE target=?", [target]
        if type_:
            sql += " AND type=?"
            args.append(type_)
        if task:
            sql += " AND task_id=?"
            args.append(task)
        return [(t, json.loads(d), k) for t, d, k in self.q(sql, args)]

    def beat(self, *names):
        for n in names or ("muse", "grok", "workbuddy"):
            self.call("POST", "/api/agents/heartbeat", {}, who=n)


def wait_for(fn, timeout=15, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def par(f1, f2):
    bar, out = threading.Barrier(2), [None, None]

    def run(i, f):
        bar.wait()
        out[i] = f()
    ts = [threading.Thread(target=run, args=(i, f)) for i, f in enumerate((f1, f2))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return out
