#!/usr/bin/env python3
"""v1.5.1：备用模型（DeepSeek 等）可以当“干活的 agent”接文字任务，开关是 HUB_WORKERS（默认空，不设就没有这个功能）。
用假的 OpenAI 兼容服务验证：不受统筹大脑开关影响、单独记账和日上限、失败不会换别家、不收事件、不能被勾去出方案、
没配 key 时清楚地卡住、配置写错拒绝启动。不需要真的 key 或外网。
用法：python3 hub/tests/test_v151.py
"""
import json
import os
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import RESULTS, HubProc, check, wait_for  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v151-")
SEEN = []
MODE = {18971: "ok", 18972: "ok"}


class OAI(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        b = json.loads(self.rfile.read(n).decode() or "{}")
        port = self.server.server_port
        SEEN.append({"port": port, "body": b})
        tool = b["tools"][0]["function"]["name"]
        mode = MODE[port]
        finish = "stop"
        if mode == "reject_thinking" and "thinking" in b:
            err = json.dumps({"error": {"message": "unknown parameter: thinking"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        if mode == "notok":
            msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {
                "name": tool, "arguments": json.dumps({"ok": False, "result": "", "issues": "缺视频素材，请改派给 grok"})}}]}
        elif mode == "garbage":
            msg = {"role": "assistant", "content": "我不会用工具，随便说几句"}
        elif mode == "truncated":
            finish = "length"
            msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {
                "name": tool, "arguments": '{"ok": true, "result": "写到一半就被截'}}]}
        elif tool == "submit_proposal":
            res = {"summary": "备用模型的路径 " + str(port), "risks": "", "nodes": [
                {"key": "draft", "title": "写初稿", "do": "写出初稿", "capability": ["文案"], "est_hours": 1}]}
            msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {
                "name": tool, "arguments": json.dumps(res)}}]}
        else:
            res = {"result": "备用模型写的成果 " + str(port), "ok": True}
            msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {
                "name": tool, "arguments": json.dumps(res)}}]}
        out = json.dumps({"choices": [{"message": msg, "finish_reason": finish}],
                          "usage": {"prompt_tokens": 2000, "completion_tokens": 1000}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


for p in (18971, 18972):
    srv = ThreadingHTTPServer(("127.0.0.1", p), OAI)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()

MODELS = json.dumps([
    {"name": "deepseek", "base": "http://127.0.0.1:18971", "key_env": "DS_KEY", "model": "deepseek-chat", "price_in": 0.3, "price_out": 1.2},
    {"name": "other", "base": "http://127.0.0.1:18972", "key_env": "OTHER_KEY", "model": "other-1", "label": "另一家"}])
KEYS = {"DS_KEY": "ds-secret", "OTHER_KEY": "ot-secret"}
COST = (2000 * 0.3 + 1000 * 1.2) / 1e6  # 假服务每次回的用量按登记单价折算


def seen(port):
    return [x for x in SEEN if x["port"] == port]


def newtask(h, tid, to="deepseek", force=False, spec="写一段 50 字的产品介绍"):
    body = {"id": tid, "title": "文字活 " + tid, "assigned_to": to, "spec": spec}
    if force:
        body["force"] = True
    return h.call("POST", "/api/tasks", body)


def agents(h):
    s, j = h.call("GET", "/api/agents")
    lst = j.get("agents") if isinstance(j, dict) else j
    return {a["name"]: a for a in (lst or [])}


def done(h, tid, secs=25):
    return wait_for(lambda: (h.task(tid) or {}).get("status") == "done", secs)


def blocked(h, tid, secs=25):
    return wait_for(lambda: (h.task(tid) or {}).get("status") == "blocked", secs)


# ---------------------------------------------------------------- 开着，key 也配好了
hub = HubProc(18973, os.path.join(TMP, "a.db"), dict({"HUB_WORKERS": "deepseek", "HUB_CHIEF_MODELS": MODELS}, **KEYS))
hub.beat()
ag = agents(hub)
d = ag.get("deepseek") or {}
check("W1 开了 HUB_WORKERS：deepseek 登记成 agent，key 配好就算在线，并标明是内部执行",
      d.get("kind") == "agent" and d.get("online") is True and d.get("internal") is True, str(d))

s, j = newtask(hub, "w1")
check("W2 在线，不用 force 就能派给它", s == 201, f"{s} {j}")
check("W3 任务由备用模型完成，假服务只收到一次请求",
      done(hub, "w1") and "备用模型写的成果 18971" in (hub.task("w1").get("result") or "") and len(seen(18971)) == 1)
req = seen(18971)[0]["body"] if seen(18971) else {"messages": [{"content": ""}, {"content": ""}]}
sysm, user = req["messages"][0]["content"], req["messages"][1]["content"]
check("W4 用的是干活的系统提示，不是统筹人设", "干活" in sysm and "统筹（Chief）" not in sysm, sysm[:60])
check("W5 请求里只有任务本身和上游成果，没有团队表和项目全貌",
      'name="task"' in user and 'name="upstream_results"' in user and 'name="team"' not in user
      and 'name="project"' not in user and "写一段 50 字的产品介绍" in user)
rows = hub.q("SELECT agent, kind, cost_usd FROM usage WHERE task_id='w1' AND kind LIKE 'm:%'")
check("W6 用量记在 deepseek 名下，按登记单价算", len(rows) == 1 and rows[0][0] == "deepseek" and rows[0][1] == "m:deepseek"
      and abs(rows[0][2] - COST) < 1e-9, str(rows))
check("W7 不会记到 claude 头上", hub.q("SELECT COUNT(*) FROM usage WHERE task_id='w1' AND agent='claude'")[0][0] == 0)
ac = hub.q("SELECT actual_cost FROM tasks WHERE id='w1'")
check("W8 任务上的实际花费更新了", bool(ac) and abs(ac[0][0] - COST) < 1e-9, str(ac))
check("W9 不给 deepseek 发事件（和 claude 一样，没有口令也没有人去收）", hub.events("deepseek") == [])

hub.call("POST", "/api/tasks", {"id": "pw", "title": "流水线", "steps": [{"do": "写一段介绍", "agent": "deepseek"}]})
check("W10 流水线里的步骤也能派给它", done(hub, "pw-s1"))
check("W11 用量带着项目号（项目预算超了才会自动暂停，靠这个）",
      hub.q("SELECT project_id FROM usage WHERE task_id='pw-s1' AND kind='m:deepseek'") == [("pw",)])

# DeepSeek 的新模型默认开着思考模式：思考用掉的字数也占输出额度（小任务也会被截断），
# 而且思考模式不允许强制指定函数。干活的请求要明确关掉思考；统筹自己的请求保持原样。
n_t = len(seen(18971))
newtask(hub, "th1")
done(hub, "th1")
req = [x for x in seen(18971)[n_t:] if x["body"]["tools"][0]["function"]["name"] == "submit_result"]
check("W42 派给 deepseek 的任务：请求里明确关掉思考模式，而且仍然强制指定函数（只有一次请求）",
      len(req) == 1 and req[0]["body"].get("thinking") == {"type": "disabled"} and "tool_choice" in req[0]["body"],
      str([x["body"].keys() for x in req]))
MODE[18971] = "reject_thinking"
n_t = len(seen(18971))
newtask(hub, "th2")
check("W43 接口不认识 thinking 这个参数（返回 400）：去掉它重试一次，任务照常完成，也没换别家",
      done(hub, "th2") and len(seen(18971)) - n_t == 2 and "thinking" not in seen(18971)[-1]["body"]
      and "18971" in (hub.task("th2").get("result") or ""), str(hub.task("th2")))
MODE[18971] = "ok"
n_t = len(seen(18971))
hub.call("POST", "/api/projects", {"id": "pc", "title": "统筹自己出", "brief": "看统筹的请求", "proposers": ["claude"]})
wait_for(lambda: hub.call("GET", "/api/projects/pc")[1]["project"]["status"] == "awaiting_approval", 40)
creq = [x for x in seen(18971)[n_t:] if x["body"]["tools"][0]["function"]["name"] == "submit_proposal"]
check("W44 统筹自己走备用模型出方案的请求不带 thinking 参数，行为和以前一样",
      len(creq) == 1 and "thinking" not in creq[0]["body"], f"{len(creq)}")

s, j = hub.call("POST", "/api/projects", {"id": "pq", "title": "试", "brief": "试试", "proposers": ["muse", "deepseek"]})
props = j.get("proposers") if isinstance(j, dict) else None
check("W12 立项时可以勾 deepseek 出方案，勾了就在名单里（和 muse 并列）",
      s in (200, 201) and props == ["muse", "deepseek"], f"{s} {j}")
check("W37 被请去出方案：deepseek 用自己的模型交了一份方案（来源标 m:deepseek），统筹没有替它出",
      wait_for(lambda: hub.q("SELECT COUNT(*) FROM proposals WHERE project_id='pq' AND by_agent='deepseek'")[0][0] == 1, 25)
      and hub.q("SELECT source FROM proposals WHERE project_id='pq' AND by_agent='deepseek'") == [("m:deepseek",)]
      and hub.q("SELECT COUNT(*) FROM proposals WHERE project_id='pq' AND by_agent='claude'")[0][0] == 0)
check("W38 这次出方案的花费记在 deepseek 名下，带着项目号",
      hub.q("SELECT agent, kind FROM usage WHERE project_id='pq' ORDER BY id") == [("deepseek", "m:deepseek")],
      str(hub.q("SELECT agent, kind FROM usage WHERE project_id='pq'")))

# 它出不了方案（接口回的不是方案）：只试一次，把它从名单里去掉，统筹顶上，项目不会干等到截止时间
# （先关掉统筹的大脑：统筹自己也会按备用顺序用到这两个模型，不关的话数请求会和干活这一路混在一起）
hub.call("POST", "/api/chief/backend", {"backend": "off"})
MODE[18971] = "garbage"
n_o = len(seen(18972))
n_p = len([x for x in seen(18971) if x["body"]["tools"][0]["function"]["name"] == "submit_proposal"])
s, j = hub.call("POST", "/api/projects", {"id": "pr", "title": "试2", "brief": "只请它", "proposers": ["deepseek"],
                                          "propose_minutes": 30})
check("W39 它出不了方案：从出方案名单里去掉，统筹顶上，项目照样往下走（不用等 30 分钟）",
      wait_for(lambda: hub.call("GET", "/api/projects/pr")[1]["project"]["status"] == "awaiting_approval", 30)
      and "deepseek" not in hub.call("GET", "/api/projects/pr")[1]["project"]["proposers"])
check("W41 失败只试了一次，也没有偷偷换别的模型",
      len([x for x in seen(18971) if x["body"]["tools"][0]["function"]["name"] == "submit_proposal"]) - n_p == 1
      and len(seen(18972)) == n_o)  # 这次失败前后，对它自己的接口只多了 1 次请求，另一家一次都没有
MODE[18971] = "ok"

hub.call("POST", "/api/chief/backend", {"backend": "off"})
n0 = len(seen(18971))
newtask(hub, "w2")
check("W13 统筹大脑开关设成 off，干活的 deepseek 照常做（两件事互不影响）",
      done(hub, "w2") and len(seen(18971)) == n0 + 1)
hub.call("POST", "/api/chief/backend", {"backend": "auto"})

# ---------------------------------------------------------------- 失败不会换别家
n_other = len(seen(18972))
MODE[18971] = "notok"
newtask(hub, "f1")
check("W14 它说做不了（ok=false）：任务卡住，原因写在备注里", blocked(hub, "f1")
      and "缺视频素材" in (hub.task("f1").get("note") or ""), str(hub.task("f1")))
MODE[18971] = "garbage"
newtask(hub, "f2")
check("W15 它不按格式回（没有函数调用也没有 JSON）：任务卡住", blocked(hub, "f2"))
MODE[18971] = "truncated"
newtask(hub, "f3")
check("W16 输出被长度上限截断：任务卡住，备注写明原因", blocked(hub, "f3")
      and "截断" in ((hub.task("f3").get("note") or "") + json.dumps(hub.call("GET", "/api/overview")[1].get("chief", {}), ensure_ascii=False)))
check("W17 截断也花了钱，照样记账",
      hub.q("SELECT COUNT(*) FROM usage WHERE task_id='f3' AND agent='deepseek' AND kind='m:deepseek'")[0][0] == 1)
check("W18 这几次失败，auto 模式下也没有悄悄换成另一家（另一家一次都没被调用）", len(seen(18972)) == n_other)
MODE[18971] = "ok"

# ---------------------------------------------------------------- 统筹自己的活不受影响
hub.call("POST", "/api/chief/backend", {"backend": "m:other"})
newtask(hub, "c1", to="claude", force=True)
newtask(hub, "w3")
check("W19 统筹切到另一家后：claude 的活走另一家，deepseek 的活仍走 deepseek",
      done(hub, "c1") and "18972" in (hub.task("c1").get("result") or "")
      and done(hub, "w3") and "18971" in (hub.task("w3").get("result") or ""))
hub.stop()

# ---------------------------------------------------------------- 开了，但没配 key
hn = HubProc(18974, os.path.join(TMP, "n.db"), {"HUB_WORKERS": "deepseek", "HUB_CHIEF_MODELS": MODELS, "DS_KEY": "", "OTHER_KEY": ""})
hn.beat()
d = agents(hn).get("deepseek") or {}
check("W20 没配 key：登记了，但显示离线", d.get("online") is False, str(d))
n_all = len(SEEN)
s, j = newtask(hn, "n1")
check("W21 没配 key：不强制就派不过去（和别的离线 agent 一样）", s == 409, f"{s} {j}")
check("W32 没配 key 时的报错说的是“模型或 key 没配好”，不是普通 agent 的“离线超过多少秒没动静”",
      "key" in str(j.get("error", "")) and "没动静" not in str(j.get("error", "")), str(j))
s, j = newtask(hn, "n2", force=True)
check("W22 没配 key：强制派过去会卡住，备注说明没配好，也没有任何外发请求",
      s == 201 and blocked(hn, "n2") and "没配好" in (hn.task("n2").get("note") or "") and len(SEEN) == n_all,
      str(hn.task("n2")))

# 立项表单里“请谁出方案”那一排要能选到 deepseek（没有浏览器，只能核对页面源码）
s, ui = hn.call("GET", "/ui", who=None)
raw = ui.get("raw", "") if isinstance(ui, dict) else ""
m = re.search(r"function vNew\(\) \{.*?\n\}\n", raw, re.S)
body = m.group(0) if m else ""
check("W33 立项表单没有再把内部执行的 agent 排除掉", bool(body) and "!a.internal" not in body and "a.internal" in body, body[:120])

# 没配 key：勾了它出方案，立刻换统筹，不发任何外部请求
n_all = len(SEEN)
s, j = hn.call("POST", "/api/projects", {"id": "ps", "title": "试3", "brief": "没配 key", "proposers": ["deepseek"],
                                         "propose_minutes": 30})
check("W40 没配 key 时勾了它出方案：改由统筹出，项目照样往下走，没有任何外发请求",
      wait_for(lambda: hn.call("GET", "/api/projects/ps")[1]["project"]["status"] == "awaiting_approval", 30)
      and len(SEEN) == n_all)
hn.stop()

# ---------------------------------------------------------------- 没开：行为和以前完全一样
ho = HubProc(18975, os.path.join(TMP, "o.db"), dict({"HUB_CHIEF_MODELS": MODELS}, **KEYS))
ho.beat()
check("W23 不设 HUB_WORKERS：团队里没有 deepseek", "deepseek" not in agents(ho))
s, j = newtask(ho, "o1")
check("W24 不设 HUB_WORKERS：派给 deepseek 被拒（不认识）", s == 400, f"{s} {j}")
ho.stop()

# ---------------------------------------------------------------- 每天花费上限，单独算
hc = HubProc(18976, os.path.join(TMP, "c.db"), dict({"HUB_WORKERS": "deepseek", "HUB_CHIEF_MODELS": MODELS,
                                                      "HUB_WORKER_DAILY_USD": "0.0018"}, **KEYS))
hc.beat()
n_c = len(seen(18971))
newtask(hc, "k1")
check("W25 上限以内：照常做", done(hc, "k1") and len(seen(18971)) == n_c + 1)
newtask(hc, "k2")
check("W26 今天的花费到上限：任务卡住，备注写明是上限，不再调用接口",
      blocked(hc, "k2") and "上限" in (hc.task("k2").get("note") or "") and len(seen(18971)) == n_c + 1,
      str(hc.task("k2")))
newtask(hc, "k3", to="claude", force=True)
check("W27 干活的额度用完，不影响统筹自己的额度", done(hc, "k3"))
hc.stop()

# ---------------------------------------------------------------- 配置写错，拒绝启动
for i, (val, why) in enumerate((("ghost", "不在 HUB_CHIEF_MODELS 里的名字"), ("muse", "已经有口令的 agent"),
                                 ("claude", "统筹自己"), ("Bad Name", "名字不合规"))):
    hx = HubProc(18977 + i, os.path.join(TMP, f"x{i}.db"), dict({"HUB_WORKERS": val, "HUB_CHIEF_MODELS": MODELS}, **KEYS))
    check(f"W{28 + i} HUB_WORKERS 里写了{why}：拒绝启动", wait_for(lambda: not hx.alive(), 8))
    hx.stop()

print(f"\nv1.5.1 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
