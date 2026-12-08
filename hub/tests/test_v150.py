#!/usr/bin/env python3
"""v1.5.0：Chief 可以走订阅（claude -p）。用假的 claude 程序验证：key 与 Claude Code 隔离、不开工具、
失败回退、次数上限。不需要真的 claude、令牌或外网。
用法：python3 hub/tests/test_v1419.py
"""
import json
import os
import stat
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import RESULTS, HubProc, Mock, check, wait_for  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v1419-")
BIN = os.path.join(TMP, "claude")
MODE = os.path.join(TMP, "mode")
LOG = os.path.join(TMP, "fake.log")
open(BIN, "w").write(f'''#!{sys.executable}
import json, os, sys
mode = open({MODE!r}).read().strip() if os.path.exists({MODE!r}) else "ok"
stdin = sys.stdin.read()
with open({LOG!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(), "stdin": stdin}}) + "\\n")
has_schema = "--json-schema" in sys.argv
usage = {{"input_tokens": 10, "cache_read_input_tokens": 100, "output_tokens": 20}}
if mode == "authfail":
    print(json.dumps({{"type": "result", "is_error": True, "result": "Invalid API key · Please run /login", "usage": {{}}}}))
    sys.exit(1)
if mode == "badflag" and has_schema:
    sys.stderr.write("error: unknown option '--json-schema'\\n")
    sys.exit(1)
res = {{"result": "假 claude 写的成果", "ok": True}}
if mode == "textonly" or mode == "badflag":
    print(json.dumps({{"type": "result", "is_error": False, "result": "好的：\\n" + json.dumps(res, ensure_ascii=False), "usage": usage}}))
elif mode == "garbage":
    print("not json at all")
else:
    print(json.dumps({{"type": "result", "is_error": False, "result": json.dumps(res), "structured_output": res, "usage": usage}}))
''')
os.chmod(BIN, os.stat(BIN).st_mode | stat.S_IXUSR)


def setmode(m):
    open(MODE, "w").write(m)


def calls():
    if not os.path.exists(LOG):
        return []
    return [json.loads(x) for x in open(LOG) if x.strip()]


def newtask(hub, tid):
    hub.call("POST", "/api/tasks", {"id": tid, "title": "给 Claude 的文字活 " + tid, "assigned_to": "claude", "force": True,
                                    "spec": "写一段 50 字的产品介绍"})


SECRET = "sk-ant-SHOULD-NOT-LEAK-123"
HOME_DIR = os.path.join(TMP, "claude-home")
hub = HubProc(18950, os.path.join(TMP, "a.db"), {
    "CLAUDE_CODE_OAUTH_TOKEN": "oat-test-token", "HUB_CHIEF_CLI": BIN,
    "ANTHROPIC_API_KEY": SECRET, "ANTHROPIC_AUTH_TOKEN": SECRET, "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
    "HUB_CHIEF_CLI_HOME": HOME_DIR})
call = hub.call
hub.beat()
s, o = call("GET", "/api/overview")
check("V1 只配订阅令牌（连 API key 也配了）时 Chief 显示已启用", o["chief_ready"] is True)

setmode("ok")
newtask(hub, "t1")
check("V2 派给 claude 的活经 claude -p 完成", wait_for(lambda: hub.task("t1")["status"] == "done", 20))
t = hub.task("t1")
check("V3 成果是假 claude 返回的内容", "假 claude 写的成果" in (t.get("result") or ""), str(t.get("result"))[:100])
c = calls()
check("V4 只调了一次 claude，没有去连 API（API 地址是死的，连了会失败重试）", len(c) == 1)
env = c[0]["env"]
check("V5 子进程环境里没有任何 ANTHROPIC_ 开头的变量", not [k for k in env if k.startswith("ANTHROPIC_")], str([k for k in env if k.startswith("ANTHROPIC")]))
check("V6 key 的值没有出现在子进程的环境、参数和输入里", SECRET not in json.dumps(c[0]), "泄漏")
check("V7 子进程拿到了订阅令牌", env.get("CLAUDE_CODE_OAUTH_TOKEN") == "oat-test-token")
check("V8 子进程的 HOME 和配置目录是专用目录，不是中枢自己的", env.get("HOME") == HOME_DIR and env.get("CLAUDE_CONFIG_DIR") == os.path.join(HOME_DIR, "config"))
check("V9 子进程的工作目录是空的专用目录", c[0]["cwd"] == os.path.join(HOME_DIR, "work") and os.listdir(c[0]["cwd"]) == [])
a = c[0]["argv"]
check("V10 不开任何工具、不保存会话、提示词走标准输入", "--tools" in a and a[a.index("--tools") + 1] == "" and "--no-session-persistence" in a
      and "-p" in a and "给 Claude 的文字活 t1" in c[0]["stdin"])
check("V11 环境变量是白名单：除了 PATH、HOME、配置目录、语言、令牌之外没有别的",
      set(env) <= {"PATH", "HOME", "CLAUDE_CONFIG_DIR", "LANG", "DISABLE_AUTOUPDATER", "CLAUDE_CODE_OAUTH_TOKEN"}, str(sorted(env)))
check("V12 用量记为订阅，花费 0，次数可查", t["actual_cost"] == 0)

setmode("textonly")
newtask(hub, "t2")
check("V13 claude 把 JSON 放在文字里（没有结构化字段）也能解析", wait_for(lambda: hub.task("t2")["status"] == "done", 20))

setmode("badflag")
n0 = len(calls())
newtask(hub, "t3")
check("V14 老版本不认 --json-schema 时自动去掉这个参数再试一次", wait_for(lambda: hub.task("t3")["status"] == "done", 20)
      and len(calls()) == n0 + 2 and "--json-schema" not in calls()[-1]["argv"])

setmode("authfail")
newtask(hub, "t4")
check("V15 令牌失效时任务卡住并说明原因", wait_for(lambda: hub.task("t4")["status"] == "blocked", 20))
h4 = HubProc(18959, os.path.join(TMP, "d.db"), {"CLAUDE_CODE_OAUTH_TOKEN": "oat", "HUB_CHIEF_CLI": BIN, "HUB_CHIEF_CLI_HOME": HOME_DIR})
h4.beat()
newtask(h4, "u1")
wait_for(lambda: h4.task("u1")["status"] == "blocked", 20)
s, o = h4.call("GET", "/api/overview")
check("V16 没有别的线路时，总览提示重新 setup-token", "setup-token" in (o.get("chief_error") or ""), str(o.get("chief_error")))
h4.stop()

setmode("garbage")
newtask(hub, "t5")
check("V17 输出不是 JSON 时不会崩，任务卡住", wait_for(lambda: hub.task("t5")["status"] == "blocked", 20))
hub.stop()

# ---------------------------------------------------------------- 次数上限
setmode("ok")
open(LOG, "w").close()
h2 = HubProc(18951, os.path.join(TMP, "b.db"), {"CLAUDE_CODE_OAUTH_TOKEN": "oat-test-token", "HUB_CHIEF_CLI": BIN,
                                                 "HUB_CHIEF_CLI_DAILY_CALLS": "1", "HUB_CHIEF_CLI_HOME": HOME_DIR})
h2.beat()
newtask(h2, "c1")
wait_for(lambda: h2.task("c1")["status"] == "done", 20)
newtask(h2, "c2")
check("V18 每天调用次数到上限后停止调用，任务卡住并说明", wait_for(lambda: h2.task("c2")["status"] == "blocked", 20)
      and len(calls()) == 1)
s, o = call_o = h2.call("GET", "/api/overview")
check("V19 总览写明是次数上限", "上限" in (o.get("chief_error") or ""))
h2.stop()

# ---------------------------------------------------------------- 开关
for name, extra, want in (
    ("V20 BACKEND=api 且只有订阅令牌：不启用", {"HUB_CHIEF_BACKEND": "api"}, False),
    ("V21 BACKEND=off：不启用", {"HUB_CHIEF_BACKEND": "off", "ANTHROPIC_API_KEY": "sk-x"}, False),
    ("V22 BACKEND=cli：启用", {"HUB_CHIEF_BACKEND": "cli"}, True),
):
    port = {"V20": 18952, "V21": 18953, "V22": 18954}[name[:3]]
    hx = HubProc(port, os.path.join(TMP, f"x{port}.db"), dict({"CLAUDE_CODE_OAUTH_TOKEN": "oat", "HUB_CHIEF_CLI": BIN,
                                                               "HUB_CHIEF_CLI_HOME": HOME_DIR}, **extra))
    hx.beat()
    s, o = hx.call("GET", "/api/overview")
    check(name, o["chief_ready"] is want)
    hx.stop()
hx = HubProc(18955, os.path.join(TMP, "x5.db"), {"HUB_CHIEF_BACKEND": "wrong"})
check("V23 开关写错时拒绝启动", wait_for(lambda: not hx.alive(), 5))
hx.stop()
hx = HubProc(18956, os.path.join(TMP, "x6.db"), {"CLAUDE_CODE_OAUTH_TOKEN": "oat", "HUB_CHIEF_CLI": os.path.join(TMP, "没有这个程序"),
                                                  "HUB_CHIEF_CLI_HOME": HOME_DIR})
hx.beat()
s, o = hx.call("GET", "/api/overview")
check("V24 找不到 claude 程序时不算启用（走兜底），不报错退出", s == 200 and o["chief_ready"] is False)
hx.stop()

# ---------------------------------------------------------------- 自动模式：订阅失败再退回 API
mock = Mock(18957)
setmode("authfail")
open(LOG, "w").close()
h3 = HubProc(18958, os.path.join(TMP, "y.db"), {"CLAUDE_CODE_OAUTH_TOKEN": "oat", "HUB_CHIEF_CLI": BIN, "HUB_CHIEF_CLI_HOME": HOME_DIR,
                                                 "ANTHROPIC_API_KEY": "sk-fallback", "ANTHROPIC_BASE_URL": "http://127.0.0.1:18957"})
h3.beat()
newtask(h3, "f1")
wait_for(lambda: h3.task("f1")["status"] in ("done", "blocked"), 25)
check("V25 auto 模式：订阅失败后退回 API 接口（配了 key 才会这样）", len(calls()) >= 1 and any(x["key"] == "sk-fallback" for x in mock.claude_calls))
h3.stop()

# ---------------------------------------------------------------- 备用模型（DeepSeek 等 OpenAI 兼容接口）与看板开关
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
import threading  # noqa: E402

SEEN = []


class OAI(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        b = json.loads(self.rfile.read(n).decode() or "{}")
        SEEN.append({"path": self.path, "auth": self.headers.get("authorization"), "body": b, "port": self.server.server_port})
        tool = b["tools"][0]["function"]["name"]
        res = {"result": "备用模型写的成果 " + str(self.server.server_port), "ok": True}
        msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function",
                                                                       "function": {"name": tool, "arguments": json.dumps(res)}}]}
        out = json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 2000, "completion_tokens": 1000}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


for port in (18960, 18961):
    srv = ThreadingHTTPServer(("127.0.0.1", port), OAI)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
MODELS = json.dumps([
    {"name": "deepseek", "base": "http://127.0.0.1:18960", "key_env": "DS_KEY", "model": "deepseek-chat", "price_in": 0.3, "price_out": 1.2},
    {"name": "other", "base": "http://127.0.0.1:18961", "key_env": "OTHER_KEY", "model": "other-1", "label": "另一家"}])
setmode("authfail")
h5 = HubProc(18962, os.path.join(TMP, "e.db"), {"CLAUDE_CODE_OAUTH_TOKEN": "oat", "HUB_CHIEF_CLI": BIN, "HUB_CHIEF_CLI_HOME": HOME_DIR,
                                                 "HUB_CHIEF_MODELS": MODELS, "DS_KEY": "ds-secret", "OTHER_KEY": "ot-secret"})
h5.beat()
s, o = h5.call("GET", "/api/overview")
ids = [c["id"] for c in o["chief"]["choices"]]
check("V26 看板的选项里有登记的备用模型", ids == ["auto", "cli", "api", "m:deepseek", "m:other", "off"] and o["chief"]["setting"] == "auto", str(ids))
newtask(h5, "m1")
check("V27 auto：订阅失败 → 自动换备用模型接手完成任务", wait_for(lambda: h5.task("m1")["status"] == "done", 25)
      and "备用模型写的成果 18960" in (h5.task("m1").get("result") or ""))
check("V28 请求带了 Bearer key、走 /chat/completions、用函数调用", SEEN and SEEN[0]["path"] == "/chat/completions"
      and SEEN[0]["auth"] == "Bearer ds-secret" and SEEN[0]["body"]["tool_choice"]["function"]["name"] == "submit_result")
check("V29 备用模型的 key 没有传给 claude 子进程", "ds-secret" not in json.dumps(calls()) and "ot-secret" not in json.dumps(calls()))
c0 = h5.q("SELECT kind, cost_usd FROM usage WHERE task_id='m1' AND kind LIKE 'm:%' ORDER BY id DESC LIMIT 1") if hasattr(h5, "q") else None
check("V30a 有用量记录", bool(c0))
if c0:
    check("V30 备用模型的花费按登记的单价记账", c0[0][0] == "m:deepseek" and abs(c0[0][1] - (2000 * 0.3 + 1000 * 1.2) / 1e6) < 1e-9, str(c0))
s, j = h5.call("POST", "/api/chief/backend", {"backend": "m:other"}, who="muse")
check("V31 只有负责人能切换（别的 agent 403）", s == 403)
s, j = h5.call("POST", "/api/chief/backend", {"backend": "gpt-x"})
check("V32 不认识的选项被拒", s == 400)
s, j = h5.call("POST", "/api/chief/backend", {"backend": "m:other"})
check("V33 负责人在看板上切到另一家，立刻生效", s == 200 and j["setting"] == "m:other" and j["active"] == ["m:other"], str(j))
n_cli = len(calls())
newtask(h5, "m2")
check("V34 切换后任务只走选定的模型，不再碰 claude", wait_for(lambda: h5.task("m2")["status"] == "done", 25)
      and "18961" in (h5.task("m2").get("result") or "") and len(calls()) == n_cli)
s, j = h5.call("POST", "/api/chief/backend", {"backend": "off"})
newtask(h5, "m3")
check("V35 切到 off：任务卡住，不调用任何模型", wait_for(lambda: h5.task("m3")["status"] == "blocked", 20) and len(calls()) == n_cli)
h5.stop()
h6 = HubProc(18962, os.path.join(TMP, "e.db"), {"CLAUDE_CODE_OAUTH_TOKEN": "oat", "HUB_CHIEF_CLI": BIN, "HUB_CHIEF_CLI_HOME": HOME_DIR,
                                                 "HUB_CHIEF_MODELS": MODELS, "DS_KEY": "ds-secret", "OTHER_KEY": "ot-secret"}, keep_db=True)
h6.beat()
s, o = h6.call("GET", "/api/overview")
check("V36 重启后切换的选择还在（存在库里，优先于环境变量）", o["chief"]["setting"] == "off")
h6.stop()
hx = HubProc(18963, os.path.join(TMP, "z.db"), {"HUB_CHIEF_MODELS": "不是json"})
check("V37 模型清单写错时拒绝启动", wait_for(lambda: not hx.alive(), 5))
hx.stop()
hx = HubProc(18964, os.path.join(TMP, "z2.db"), {"HUB_CHIEF_MODELS": json.dumps([{"name": "auto", "base": "https://x"}])})
check("V38 模型名字不能和内置选项重名", wait_for(lambda: not hx.alive(), 5))
hx.stop()
hx = HubProc(18965, os.path.join(TMP, "z3.db"), {"HUB_CHIEF_MODELS": MODELS})  # 没给 key 的环境变量
hx.beat()
s, o = hx.call("GET", "/api/overview")
check("V39 清单里的模型没给 key 时算没配好，不启用", o["chief_ready"] is False and not any(c["ready"] for c in o["chief"]["choices"] if c["id"].startswith("m:")))
hx.stop()

print(f"\nv1.5.0 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
