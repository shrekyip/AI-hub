#!/usr/bin/env python3
"""v1.5.2：全过程留痕。
1) 每次调模型都存完整提示词（系统提示 + 实际发出的内容）和原始回答，不存思考过程，不存口令；
2) 任务被改要求、被重做、计划被换掉时，旧的版本存进历史，不覆盖；
3) 状态事件和接口访问记录永久保留（以前 30 天清掉）；
4) archive.py 把超过 90 天的整月记录打成压缩包，只拷贝、不删库里的东西；
5) 项目 / 任务的“完整过程”导出，只有用户本人能看。
假的 OpenAI 兼容服务、假的 Anthropic 接口、假的 claude 命令顶替真实的，不需要 key 和外网。
用法：python3 hub/tests/test_v152.py
"""
import gzip
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, HubProc, Mock, check, wait_for  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v152-")
SEEN = []
MODE = {"m": "ok"}
THINK = "我在想：SECRET-THINKING-TEXT"


class OAI(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        b = json.loads(self.rfile.read(n).decode() or "{}")
        SEEN.append(b)
        tool = b["tools"][0]["function"]["name"]
        mode = MODE["m"]
        finish = "stop"
        if mode == "reject_thinking" and "thinking" in b:
            err = json.dumps({"error": {"message": "unknown parameter: thinking"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        if mode == "garbage":
            msg = {"role": "assistant", "content": "我不会用工具，随便说几句"}
        elif mode == "truncated":
            finish = "length"
            msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {
                "name": tool, "arguments": '{"ok": true, "result": "写到一半就被截'}}]}
        else:
            msg = {"role": "assistant", "content": None, "reasoning_content": THINK, "tool_calls": [
                {"id": "1", "type": "function", "function": {
                    "name": tool, "arguments": json.dumps({"result": "备用模型写的成果 18981", "ok": True})}}]}
        out = json.dumps({"choices": [{"message": msg, "finish_reason": finish}],
                          "usage": {"prompt_tokens": 2000, "completion_tokens": 1000}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


srv = ThreadingHTTPServer(("127.0.0.1", 18981), OAI)
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()

MODELS = json.dumps([{"name": "deepseek", "base": "http://127.0.0.1:18981", "key_env": "DS_KEY", "model": "deepseek-chat",
                      "price_in": 0.3, "price_out": 1.2}])
COST = (2000 * 0.3 + 1000 * 1.2) / 1e6
LLM_COLS = "agent, project_id, task_id, tool, kind, model, system, prompt, params, raw, error, finish, tokens_in, tokens_out, cost_usd"


def rows(h, where, args=()):
    c = sqlite3.connect(h.db)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(f"SELECT {LLM_COLS}, id FROM llm_log WHERE {where} ORDER BY id", args)]
    except sqlite3.OperationalError as e:
        return [{"_err": str(e)}]
    finally:
        c.close()


def all_text(h):
    """llm_log 里所有字段拼成一段，用来查“不该出现的东西”有没有混进去。"""
    c = sqlite3.connect(h.db)
    try:
        return "\n".join("\n".join(str(x) for x in r) for r in c.execute(f"SELECT {LLM_COLS} FROM llm_log"))
    except sqlite3.OperationalError:
        return ""
    finally:
        c.close()


def done(h, tid, secs=25):
    return wait_for(lambda: (h.task(tid) or {}).get("status") == "done", secs)


def blocked(h, tid, secs=25):
    return wait_for(lambda: (h.task(tid) or {}).get("status") == "blocked", secs)


# ================================================================ A. 备用模型（OpenAI 兼容）这条线
hubA = HubProc(18983, os.path.join(TMP, "a.db"), {"HUB_WORKERS": "deepseek", "HUB_CHIEF_MODELS": MODELS, "DS_KEY": "ds-secret"})
hubA.beat()
hubA.call("POST", "/api/tasks", {"id": "xa", "title": "文字活 xa", "assigned_to": "deepseek", "spec": "写一段 50 字的产品介绍",
                                 "acceptance": "不超过 50 字"})
check("X1 deepseek 任务做完，并且留下一条调用记录（谁、哪条线路、哪个工具、挂在哪个任务）",
      done(hubA, "xa") and len(rows(hubA, "task_id='xa'")) == 1
      and (rows(hubA, "task_id='xa'") or [{}])[0].get("agent") == "deepseek"
      and (rows(hubA, "task_id='xa'") or [{}])[0].get("kind") == "m:deepseek"
      and (rows(hubA, "task_id='xa'") or [{}])[0].get("tool") == "submit_result", str(rows(hubA, "task_id='xa'")))
r = (rows(hubA, "task_id='xa'") or [{}])[0]
req = SEEN[0] if SEEN else {"messages": [{"content": ""}, {"content": ""}]}
check("X2 存的提示词，和假服务实际收到的一字不差（系统提示、用户内容各一份）",
      r.get("system") == req["messages"][0]["content"] and r.get("prompt") == req["messages"][1]["content"]
      and "写一段 50 字的产品介绍" in r.get("prompt", "") and "不超过 50 字" in r.get("prompt", ""))
check("X3 存了模型的原始回答（函数调用的参数原文）", "备用模型写的成果 18981" in r.get("raw", "") and r.get("finish") == "stop", r.get("raw", "")[:200])
check("X4 思考过程不存：回答里带的 reasoning_content 不会进记录", "SECRET-THINKING-TEXT" not in all_text(hubA)
      and "SECRET-THINKING-TEXT" not in json.dumps(hubA.task("xa"), ensure_ascii=False))
check("X5 记了用量和费用", r.get("tokens_in") == 2000 and r.get("tokens_out") == 1000 and abs(r.get("cost_usd", 0) - COST) < 1e-9)
check("X6 口令不会进记录（key 只在请求头里）", "ds-secret" not in all_text(hubA) and "Bearer" not in all_text(hubA))
check("X7 请求里实际带的参数也存了（比如关了思考）", json.loads(r.get("params") or "{}").get("thinking") == {"type": "disabled"})

# 接口不认识 thinking：第一次 400，去掉重试。两次请求各留一条，错误原文也在
MODE["m"] = "reject_thinking"
hubA.call("POST", "/api/tasks", {"id": "xb", "title": "文字活 xb", "assigned_to": "deepseek", "spec": "写一句口号"})
done(hubA, "xb")
rb = rows(hubA, "task_id='xb'")
check("X8 被拒绝重试的两次请求各存一条：第一条有错误原文和当时的参数，第二条是去掉 thinking 后成功的",
      len(rb) == 2 and "unknown parameter: thinking" in rb[0]["error"] and "thinking" in json.loads(rb[0]["params"])
      and rb[1]["error"] == "" and "thinking" not in json.loads(rb[1]["params"]) and "备用模型写的成果" in rb[1]["raw"],
      str([(x["error"][:60], x["params"][:80], x["raw"][:60]) for x in rb]))

# 被截断、乱回：原始内容照样存，卡住的原因以后查得到
MODE["m"] = "truncated"
hubA.call("POST", "/api/tasks", {"id": "xc", "title": "文字活 xc", "assigned_to": "deepseek", "spec": "写一篇长文"})
blocked(hubA, "xc")
rc = rows(hubA, "task_id='xc'")
check("X9 输出被截断：存下半截原文，结束原因是 length", len(rc) == 1 and rc[0]["finish"] == "length" and "写到一半就被截" in rc[0]["raw"], str(rc)[:300])
MODE["m"] = "garbage"
hubA.call("POST", "/api/tasks", {"id": "xd", "title": "文字活 xd", "assigned_to": "deepseek", "spec": "写一句话"})
blocked(hubA, "xd")
rd_ = rows(hubA, "task_id='xd'")
check("X10 模型乱回（没调函数）：原话也存下来", len(rd_) == 1 and "我不会用工具" in rd_[0]["raw"], str(rd_)[:300])
MODE["m"] = "ok"

# ================================================================ B. Anthropic 接口这条线 + 项目全流程（历史、导出）
mock = Mock(18985)
hubB = HubProc(18986, os.path.join(TMP, "b.db"), {"ANTHROPIC_API_KEY": "sk-test-key", "ANTHROPIC_BASE_URL": "http://127.0.0.1:18985",
                                                  "HUB_PROPOSE_MIN": "1"})
hubB.beat()
callB = hubB.call
callB("POST", "/api/projects", {"id": "hz", "title": "留痕测试项目", "brief": "做一条测试短视频", "proposers": ["muse", "claude"]})
callB("POST", "/api/projects/hz/proposals", {"summary": "Muse 的路径", "nodes": [
    {"key": "script", "title": "脚本", "do": "写脚本", "capability": ["脚本"], "est_hours": 1}]}, who="muse")
p = wait_for(lambda: (lambda x: x if x and x["status"] == "awaiting_approval" else None)(callB("GET", "/api/projects/hz")[1].get("project")), 30)
check("X11 项目走到待批", p is not None)
plan_hash_1 = (p or {}).get("plan_hash")
lp = rows(hubB, "project_id='hz' AND tool='submit_proposal'")
ls = rows(hubB, "project_id='hz' AND tool='submit_plan'")
check("X12 统筹出方案、综合计划两次调用都留了记录，走的是 api 这条线，agent 记在 claude 名下",
      len(lp) == 1 and len(ls) == 1 and lp[0]["kind"] == "api" and ls[0]["kind"] == "api" and ls[0]["agent"] == "claude", str((lp, ls))[:300])
cp = [c for c in mock.claude_calls if c["tool"] == "submit_plan"]
check("X13 综合计划的提示词和假接口收到的一字不差，里面带着别家的方案原文，系统提示也存了",
      len(cp) == 1 and ls and ls[0]["prompt"] == cp[0]["user"] and "Muse 的路径" in ls[0]["prompt"] and len(ls[0]["system"]) > 50)
check("X14 原始回答存了（接口返回的 tool_use 输入）", ls and "rationale" in ls[0]["raw"] and "script" in ls[0]["raw"])
check("X15 接口 key 不会进记录", "sk-test-key" not in all_text(hubB))

# 计划被换掉：旧计划进历史
nodes = [dict(n) for n in p["plan"]["nodes"]]
nodes[0]["est_hours"] = 2.5
callB("POST", "/api/projects/hz/plan/edit", {"nodes": nodes})
hp = hubB.q("SELECT kind, ref, data, by_agent FROM history WHERE kind='plan' AND ref='hz'")
check("X16 用户改计划后，被换掉的那一版存进历史（带当时的 plan_hash 和节点）",
      len(hp) == 1 and json.loads(hp[0][2]).get("plan_hash") == plan_hash_1 and "script" in hp[0][2], str(hp)[:300])
p2 = callB("GET", "/api/projects/hz")[1]["project"]
callB("POST", "/api/projects/hz/plan/approve", {"approved": True, "plan_hash": p2["plan_hash"]})

# 任务：做完、要求被改、返工、再做完，旧的都留着
s, j = callB("POST", "/api/tasks/hz-script/claim", {}, who="muse")
callB("POST", "/api/tasks/hz-script/complete", {"result": "脚本 v1 正文", "claim_id": j["claim_id"]}, who="muse")
old_spec = hubB.task("hz-script")["spec"]
callB("POST", "/api/tasks/hz-script/revise", {"spec": "写脚本，要求改成 2 分钟", "reason": "用户看了样片", "reopen": True})
hs = hubB.q("SELECT data, rev, by_agent, why FROM history WHERE kind='spec' AND ref='hz-script'")
check("X17 改要求前，旧的标题、要求、验收、交付物存进历史（带版本号和谁改的）",
      len(hs) == 1 and json.loads(hs[0][0]).get("spec") == old_spec and hs[0][1] == 1 and hs[0][2] == "owner", str(hs)[:300])
s, j = callB("POST", "/api/tasks/hz-script/claim", {}, who="muse")
callB("POST", "/api/tasks/hz-script/complete", {"result": "脚本 v2 正文", "claim_id": j["claim_id"], "rev": 2}, who="muse")
t = hubB.task("hz-script")
check("X18 返工后任务上是新成果", t["status"] == "done" and t["result"] == "脚本 v2 正文", str(t)[:200])
hr = hubB.q("SELECT data, by_agent FROM history WHERE kind='result' AND ref='hz-script'")
check("X19 旧成果没被覆盖：v1 在历史里，而且只存了一份", len(hr) == 1 and "脚本 v1 正文" in hr[0][0], str(hr)[:300])

# 外部智能体拿到的那份说明也存（它们自己的提示词中枢看不到，能存的是中枢发出去的）
callB("POST", "/api/tasks", {"id": "xe", "title": "给 muse 的活", "assigned_to": "muse", "spec": "整理一份素材清单"})
s, nj = callB("GET", "/api/agent/next?claim=1&format=json", who="muse")
rb_ = rows(hubB, "task_id='xe' AND kind='brief'")
check("X20 外部智能体领活时，中枢发给它的完整说明存了一份，和接口返回的一字不差，记在 muse 名下",
      s == 200 and len(rb_) == 1 and rb_[0]["agent"] == "muse" and rb_[0]["prompt"] == nj.get("brief")
      and "整理一份素材清单" in rb_[0]["prompt"], str(rb_)[:300])
callB("GET", "/api/agent/next?format=json", who="muse")
callB("GET", "/api/agent/next?format=json", who="muse")
rb2 = rows(hubB, "task_id='xe' AND kind='brief'")
check("X21 它反复来问同一份说明，不会重复存（只多一条“继续做”，之后内容没变就不再存）", len(rb2) == 2, str([x["tool"] for x in rb2]))
check("X22 预览（负责人看某个智能体下次会拿到什么）不留记录",
      (callB("GET", "/api/agent/next?preview=1&as=muse&format=json")[0] == 200) and len(rows(hubB, "task_id='xe' AND kind='brief'")) == 2)

# 完整过程导出
s, j = callB("GET", "/api/projects/hz/trace")
md = j.get("raw", "") if isinstance(j, dict) else ""
check("X23 用户能导出项目的完整过程（Markdown）", s == 200 and "留痕测试项目" in md, f"{s} {md[:200]}")
check("X24 导出里有旧成果（脚本 v1）、旧要求、完整提示词、原始回答、流水账",
      "脚本 v1 正文" in md and old_spec in md and "Muse 的路径" in md and "rationale" in md and "task.completed" in md, md[:300])
check("X25 只有用户本人能导出：agent 看不了（403）", callB("GET", "/api/projects/hz/trace", who="muse")[0] == 403)
s, j = callB("GET", "/api/tasks/hz-script/trace")
check("X26 单个任务也能导出完整过程，里面有这个任务的旧成果", s == 200 and "脚本 v1 正文" in j.get("raw", ""), f"{s}")
check("X27 单个任务的导出同样只有用户本人能看", callB("GET", "/api/tasks/hz-script/trace", who="muse")[0] == 403)
ui = open(os.path.join(HUB_DIR, "ui.html"), encoding="utf-8").read()
check("X28 看板上有导出完整过程的按钮（项目页和任务页）", ui.count("/trace") >= 2 and "完整过程" in ui)

# ================================================================ C. 订阅（claude -p）这条线
BIN = os.path.join(TMP, "claude")
open(BIN, "w").write(f'''#!{sys.executable}
import json, sys
sys.stdin.read()
res = {{"result": "假 claude 写的成果", "ok": True}}
print(json.dumps({{"type": "result", "is_error": False, "result": json.dumps(res), "structured_output": res,
                  "usage": {{"input_tokens": 10, "cache_read_input_tokens": 100, "output_tokens": 20}}}}, ensure_ascii=False))
''')
os.chmod(BIN, os.stat(BIN).st_mode | stat.S_IXUSR)
hubC = HubProc(18987, os.path.join(TMP, "c.db"), {"CLAUDE_CODE_OAUTH_TOKEN": "oat-test-token", "HUB_CHIEF_CLI": BIN,
                                                  "HUB_CHIEF_CLI_HOME": os.path.join(TMP, "claude-home")})
hubC.beat()
hubC.call("POST", "/api/tasks", {"id": "xf", "title": "给 Claude 的文字活", "assigned_to": "claude", "force": True, "spec": "写一段 50 字的产品介绍"})
done(hubC, "xf")
rf = rows(hubC, "task_id='xf'")
check("X29 订阅这条线也留记录：提示词里有任务和输出格式要求，原始回答是 claude 命令的输出，不含订阅令牌",
      len(rf) == 1 and rf[0]["kind"] == "cli" and "写一段 50 字的产品介绍" in rf[0]["prompt"] and "【输出格式】" in rf[0]["prompt"]
      and "假 claude 写的成果" in rf[0]["raw"] and "oat-test-token" not in all_text(hubC),
      str([(x["kind"], x["prompt"][-80:], x["raw"][:80]) for x in rf]))

# ================================================================ D. 流水账永久保留
OLD = "2025-01-02T00:00:00Z"
hubD = HubProc(18988, os.path.join(TMP, "d.db"))
hubD.beat()
hubD.stop()
c = sqlite3.connect(hubD.db)
c.execute("INSERT INTO events (target, type, data, created_at) VALUES ('owner','old.event','{}',?)", (OLD,))
c.execute("INSERT INTO audit (at, agent, method, path, status, ip) VALUES (?,?,?,?,?,?)", (OLD, "muse", "GET", "/old", 200, "198.51.100.11"))
c.execute("INSERT INTO outbox (channel, subject, body, status, created_at) VALUES ('telegram','s','b','sent',?)", (OLD,))
c.execute("INSERT INTO idem (k, response, created_at) VALUES ('oldkey','{}',?)", (OLD,))
c.execute("INSERT INTO llm_log (created_at, agent, tool, kind, prompt, raw) VALUES (?,?,?,?,?,?)", (OLD, "claude", "submit_plan", "api", "旧提示词", "旧回答"))
c.execute("INSERT INTO history (kind, ref, rev, why, data, created_at) VALUES ('result','t1',1,'x','{}',?)", (OLD,))
c.execute("DELETE FROM kv WHERE k='prune_day'")
c.commit()
c.close()
hubD2 = HubProc(18988, hubD.db, keep_db=True)
ran = wait_for(lambda: hubD2.q("SELECT COUNT(*) FROM idem WHERE k='oldkey'")[0][0] == 0, 20)
check("X30 每日清理确实跑了（旧的重放缓存被清掉了）", ran)
check("X31 但流水账都还在：事件、接口访问记录、已发出的通知、调用记录、历史版本",
      hubD2.q("SELECT COUNT(*) FROM events WHERE type='old.event'")[0][0] == 1
      and hubD2.q("SELECT COUNT(*) FROM audit WHERE path='/old'")[0][0] == 1
      and hubD2.q("SELECT COUNT(*) FROM outbox WHERE created_at=?", (OLD,))[0][0] == 1
      and hubD2.q("SELECT COUNT(*) FROM llm_log WHERE created_at=?", (OLD,))[0][0] == 1
      and hubD2.q("SELECT COUNT(*) FROM history WHERE created_at=?", (OLD,))[0][0] == 1)

# ================================================================ E. archive.py：超过 90 天的整月记录打包
hubE = HubProc(18989, os.path.join(TMP, "e.db"))
hubE.beat()
hubE.stop()
c = sqlite3.connect(hubE.db)
M3, M4 = "2025-03-10T08:00:00Z", "2025-04-05T00:00:00Z"
c.execute("INSERT INTO events (target, type, data, created_at) VALUES ('owner','e.one','{\"k\": \"中文\"}',?)", (M3,))
c.execute("INSERT INTO events (target, type, data, created_at) VALUES ('muse','e.two','{}',?)", (M3,))
c.execute("INSERT INTO events (target, type, data, created_at) VALUES ('muse','e.three','{}',?)", (M4,))
c.execute("INSERT INTO audit (at, agent, method, path, status, ip) VALUES (?,?,?,?,?,?)", (M3, "muse", "GET", "/x", 200, "198.51.100.11"))
c.execute("INSERT INTO usage (agent, kind, created_at) VALUES ('muse','reported',?)", (M3,))
c.execute("INSERT INTO messages (from_agent, to_agent, body, created_at) VALUES ('muse','owner','留言',?)", (M3,))
c.execute("INSERT INTO notes (task_id, agent, body, created_at) VALUES ('t1','muse','笔记',?)", (M3,))
c.execute("INSERT INTO outbox (channel, subject, body, status, created_at) VALUES ('telegram','s','b','sent',?)", (M3,))
c.execute("INSERT INTO llm_log (created_at, agent, tool, kind, prompt, raw) VALUES (?,?,?,?,?,?)", (M3, "claude", "submit_plan", "api", "完整提示词", "原始回答"))
c.execute("INSERT INTO history (kind, ref, rev, why, data, created_at) VALUES ('result','t1',1,'x','{\"result\": \"旧成果\"}',?)", (M3,))
c.commit()
before = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("events", "audit", "llm_log", "history", "messages", "notes", "usage", "outbox")}
recent_events = [r[0] for r in c.execute("SELECT type FROM events WHERE created_at >= '2026-01-01'")]
c.close()
OUT = os.path.join(TMP, "archive-out")
ARC = os.path.join(HUB_DIR, "archive.py")


def run_archive(*extra):
    return subprocess.run([sys.executable, ARC, hubE.db, OUT, *extra], capture_output=True, text=True, timeout=60)


r1 = run_archive()
files = sorted(os.listdir(OUT)) if os.path.isdir(OUT) else []
check("X32 archive.py 跑成功，只打包整月都超过 90 天的记录：2025 年 3、4 月有包，当月和最近的没有",
      r1.returncode == 0 and "events-2025-03.jsonl.gz" in files and "events-2025-04.jsonl.gz" in files
      and not any(f.startswith("events-2026") for f in files), f"{r1.returncode} {r1.stderr[-200:]} {files}")
check("X33 各类记录都打了包：事件、访问记录、用量、留言、笔记、通知、调用记录、历史版本",
      all(f"{t}-2025-03.jsonl.gz" in files for t in ("events", "audit", "usage", "messages", "notes", "outbox", "llm_log", "history")), str(files))


def read_pack(name):
    with gzip.open(os.path.join(OUT, name), "rt", encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


ev3 = read_pack("events-2025-03.jsonl.gz") if "events-2025-03.jsonl.gz" in files else []
check("X34 包里是原样的行（字段齐、中文没乱、条数对）", len(ev3) == 2 and {e["type"] for e in ev3} == {"e.one", "e.two"}
      and any("中文" in e["data"] for e in ev3) and all("created_at" in e for e in ev3), str(ev3)[:200])
lg = read_pack("llm_log-2025-03.jsonl.gz") if "llm_log-2025-03.jsonl.gz" in files else []
check("X35 调用记录包里有完整提示词和原始回答", len(lg) == 1 and lg[0]["prompt"] == "完整提示词" and lg[0]["raw"] == "原始回答")
man = json.load(open(os.path.join(OUT, "MANIFEST.json"), encoding="utf-8")) if "MANIFEST.json" in files else {}
ents = man.get("packs", [])
ok_sha = bool(ents) and all(hashlib.sha256(open(os.path.join(OUT, e["file"]), "rb").read()).hexdigest() == e["sha256"] for e in ents)
check("X36 清单（MANIFEST.json）里每个包都有条数和 sha256，和实际文件对得上",
      ok_sha and sum(e["rows"] for e in ents if e["table"] == "events") == 3 and len(ents) == len([f for f in files if f.endswith(".gz")]), str(man)[:300])
c = sqlite3.connect(hubE.db)
after = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
c.close()
check("X37 只拷贝，不删库里的任何一行", after == before, f"{before} {after}")
man_bytes = open(os.path.join(OUT, "MANIFEST.json"), "rb").read()
shas = {f: hashlib.sha256(open(os.path.join(OUT, f), "rb").read()).hexdigest() for f in os.listdir(OUT)}
r2 = run_archive()
shas2 = {f: hashlib.sha256(open(os.path.join(OUT, f), "rb").read()).hexdigest() for f in os.listdir(OUT)}
check("X38 重复跑不变：没有新包，已有的包和清单一个字节都没动", r2.returncode == 0 and shas == shas2, f"{r2.returncode} {r2.stderr[-200:]}")
r3 = subprocess.run([sys.executable, ARC], capture_output=True, text=True, timeout=30)
check("X39 参数不对时提示用法并返回非 0", r3.returncode != 0 and "用法" in (r3.stdout + r3.stderr))
r4 = subprocess.run([sys.executable, ARC, os.path.join(TMP, "没有这个库.db"), OUT], capture_output=True, text=True, timeout=30)
check("X40 库文件不存在时报错退出，不会凭空建一个空库", r4.returncode != 0 and not os.path.exists(os.path.join(TMP, "没有这个库.db")))

print(f"\nv1.5.2 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
