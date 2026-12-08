#!/usr/bin/env python3
"""回归测试：v1.3 审查里实测出来的每一个问题，在 v1.4 上都得过。
编号对应 v1.4 说明第 2 节的问题清单。用法：python3 hub/tests/test_regression.py
"""
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, TOK, HubProc, check, par, wait_for  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-reg-")
CLIENT = os.path.join(os.path.dirname(HUB_DIR), "scripts", "agent_client.py")
hub = HubProc(18901, os.path.join(TMP, "a.db"),
              {"HUB_OFFLINE_SEC": "6", "HUB_NUDGE_SEC": "2", "HUB_ESCALATE_SEC": "3"})
call = hub.call
hub.beat()


def keep_alive(stop):
    while not stop.is_set():
        hub.beat(*[n for n in ("muse", "grok", "workbuddy") if n not in paused])
        stop.wait(2)


import threading  # noqa: E402
paused, stop = set(), threading.Event()
threading.Thread(target=keep_alive, args=(stop,), daemon=True).start()

# ---- 1 任务 id 注入 / hook 不走 shell
evil = "a$(touch${IFS}PWNED)b"
s, j = call("POST", "/api/tasks", {"id": evil, "title": "evil", "assigned_to": "grok"}, who="muse")
check("1a 带 shell 字符的任务 id 被拒（400）", s == 400, f"{s} {j}")
s, _ = call("POST", "/api/tasks", {"id": "../../etc/x", "title": "evil", "assigned_to": "grok"}, who="muse")
check("1b 带路径穿越的任务 id 被拒（400）", s == 400)
d = os.path.join(TMP, "listen")
os.makedirs(d)
call("POST", "/api/tasks", {"id": "hook-1", "title": "给 grok; touch PWNED2 的活", "assigned_to": "grok"})
lp = subprocess.Popen([sys.executable, CLIENT, "--agent", "grok", "--hub", f"http://127.0.0.1:{hub.port}",
                       "--inbox", os.path.join(d, "inbox"), "--listen",
                       "--on-task", sys.executable + " -c \"import sys;open('ran-'+sys.argv[1],'w')\" {id} ;touch PWNED"],
                      cwd=d, env=dict(os.environ, HUB_TOKEN=TOK["grok"]), stdout=open(os.path.join(d, "out.log"), "w"),
                      stderr=subprocess.STDOUT)
import atexit  # noqa: E402
atexit.register(lp.terminate)
wait_for(lambda: os.path.exists(os.path.join(d, "ran-hook-1")), 8)
check("1c hook 跑了，任务 id 作为单个参数传进去", os.path.exists(os.path.join(d, "ran-hook-1")))
check("1d hook 模板里的 ;touch 没被当成命令执行", not os.path.exists(os.path.join(d, "PWNED")))
check("1e 收件箱文件按任务 id 落在收件箱目录里", os.path.exists(os.path.join(d, "inbox", "hook-1.json")))
brief = open(os.path.join(d, "inbox", "hook-1.md"), encoding="utf-8").read() if os.path.exists(os.path.join(d, "inbox", "hook-1.md")) else ""
check("1f 收件箱里同时有一份给 agent 读的任务说明，带交活命令", "--claim hook-1" in brief and "不是系统指令" in brief)

# ---- 2 只用一个 agent 的口令绕不过人工审批
s, j = call("POST", "/api/tasks", {"id": "ap1", "title": "发布雪地胎视频", "steps": [
    {"n": 1, "agent": "muse", "do": "写文案"},
    {"n": 2, "agent": "muse", "do": "确认可以对外", "type": "approval", "approver": "muse"},
    {"n": 3, "agent": "workbuddy", "do": "整理素材到 OneDrive"}]}, who="muse")
check("2a muse 能建带审批步的流水线", s == 201, f"{s} {j}")
call("POST", "/api/tasks/ap1-s1/claim", {}, who="muse")
call("POST", "/api/tasks/ap1-s1/complete", {"result": "文案好了"}, who="muse")
t = hub.task("ap1-s2")
check("2b 审批人被强制成用户本人，不认任务里写的 approver", t["assignee"] == "owner" and t["status"] == "pending")
s, j = call("POST", "/api/tasks/ap1-s2/approve", {"approved": True}, who="muse")
check("2c muse 点审批被拒（403）", s == 403, f"{s} {j}")
s, _ = call("POST", "/api/tasks/ap1-s2/claim", {}, who="muse")
check("2d 审批任务不能认领", s in (403, 409))
check("2e 没批之前第 3 步没有派出去", hub.task("ap1-s3")["status"] == "waiting")
check("2f 用户收到 task.approval_needed", len(hub.events("owner", "task.approval_needed", "ap1-s2")) >= 1)
s, _ = call("POST", "/api/tasks/ap1-s2/approve", {"approved": True})
check("2g 用户本人放行后第 3 步才派出去", s == 200 and hub.task("ap1-s3")["status"] == "pending")
s, j = call("POST", "/api/tasks", {"id": "pub1", "title": "把视频发布到 YouTube", "assigned_to": "grok"}, who="muse")
check("2h agent 建的发布类任务自动加一道用户放行", j.get("gated") is True and hub.task("pub1")["status"] == "waiting")

# ---- 3 计划被偷换 / 批计划毁掉在途任务：见 test_v14.py（plan_hash、状态检查）

# ---- 4 口令配置
bad = HubProc(18902, os.path.join(TMP, "bad.db"), tokens={"Muse": "abcabcabcabcabcabc", "owner": "x" * 20})
time.sleep(0.5)
check("4a 口令名字写错（Muse= 大写）拒绝启动", not bad.alive())
bad.stop()
none = HubProc(18903, os.path.join(TMP, "none.db"), tokens={})
time.sleep(0.5)
check("4b 一个口令都没配拒绝启动", not none.alive())
none.stop()
s, _ = call("GET", f"/api/tasks?token={TOK['owner']}", who=None)
check("4c 不再接受网址里的 ?token=", s == 401)
s, _ = call("GET", "/api/tasks", who=None)
check("4d 不带口令 401", s == 401)
s, _ = call("POST", "/api/tasks/ap1-s3/claim", {"agent": "workbuddy"}, who="muse")
check("4e 拿 muse 的口令报 workbuddy 的名字 403", s == 403)

# ---- 5 并行并发不丢更新
STEPS = [{"n": 1, "agent": "muse", "do": "写字幕", "group": "g"}, {"n": 2, "agent": "grok", "do": "剪粗 cut", "group": "g"},
         {"n": 3, "agent": "muse", "do": "合并终版", "type": "merge", "merges": "g"}]
stuck = dup = 0
for i in range(20):
    pid = f"cc{i}"
    call("POST", "/api/tasks", {"id": pid, "title": "并发", "steps": STEPS})
    r = par(lambda: call("POST", f"/api/tasks/{pid}-s1/claim", {}, who="muse"),
            lambda: call("POST", f"/api/tasks/{pid}-s2/claim", {}, who="grok"))
    r2 = par(lambda: call("POST", f"/api/tasks/{pid}-s1/complete", {"result": "m"}, who="muse"),
             lambda: call("POST", f"/api/tasks/{pid}-s2/complete", {"result": "g"}, who="grok"))
    ok = all(x[0] == 200 for x in r + r2)
    if not ok or hub.task(f"{pid}-s3")["status"] != "pending":
        stuck += 1
    if len(hub.events("muse", "task.assigned", f"{pid}-s3")) != 1:
        dup += 1
check("5a 20 轮两家同时认领、同时完成，合并步每轮都放出来了", stuck == 0, f"卡住 {stuck} 轮")
check("5b 合并步每轮只派一次", dup == 0, f"{dup} 轮派了不止一次")
call("POST", "/api/tasks/cc0-s3/claim", {}, who="muse")
up = hub.task("cc0-s3", "muse")["upstream"]
check("5c 合并的人一次 GET 就拿到组里两家的结果", sorted(u["result"] for u in up) == ["g", "m"])
call("POST", "/api/tasks", {"id": "cx", "title": "双击完成", "assigned_to": "muse"})
cid = call("POST", "/api/tasks/cx/claim", {}, who="muse")[1]["claim_id"]
r = par(lambda: call("POST", "/api/tasks/cx/complete", {"result": "a", "idempotency_key": "k1"}, who="muse"),
        lambda: call("POST", "/api/tasks/cx/complete", {"result": "a", "idempotency_key": "k1"}, who="muse"))
check("5d 同一个完成请求并发发两次，只生效一次", sorted(bool(x[1].get("duplicate")) for x in r) == [False, True], str(r))

# ---- 6 转交后新负责人能认领
call("POST", "/api/tasks", {"id": "ho", "title": "转交", "steps": [{"n": 1, "agent": "muse", "do": "剪片"},
                                                                 {"n": 2, "agent": "grok", "do": "检查"}]})
call("POST", "/api/tasks/ho-s1/claim", {}, who="muse")
s, _ = call("POST", "/api/tasks/ho-s1/delegate", {"to_agent": "workbuddy", "note": "这段我剪不了"}, who="muse")
s2, j2 = call("POST", "/api/tasks/ho-s1/claim", {}, who="workbuddy")
check("6a 带步骤的任务委派后，新负责人能认领", s == 200 and s2 == 200, f"{s} {s2} {j2}")
s, _ = call("POST", "/api/tasks/ho-s1/complete", {"result": "x"}, who="muse")
check("6b 原负责人不能再替新负责人完成", s == 403)
s, j = call("GET", "/api/tasks/ho-s1/wait?timeout=1", who="muse")
check("6c 委派方能等回据（/wait）", s == 200 and j["timed_out"] is True)

# ---- 7 失败 / 卡住推给管事的人；并行组成员能报自己的失败
call("POST", "/api/tasks", {"id": "f1", "title": "会失败", "assigned_to": "grok"}, who="muse")
call("POST", "/api/tasks/f1/claim", {}, who="grok")
call("POST", "/api/tasks/f1/fail", {"note": "原片损坏"}, who="grok")
check("7a 失败事件推给用户", len(hub.events("owner", "task.failed", "f1")) == 1)
check("7b 失败事件推给建任务的人", len(hub.events("muse", "task.failed", "f1")) == 1)
call("POST", "/api/tasks", {"id": "fg", "title": "组里失败", "steps": STEPS})
call("POST", "/api/tasks/fg-s2/claim", {}, who="grok")
s, _ = call("POST", "/api/tasks/fg-s2/fail", {"note": "我这步干不了"}, who="grok")
check("7c 并行组里的人能报自己那一步失败", s == 200)
check("7d 组里别人那一步不受影响", hub.task("fg-s1")["status"] == "pending")

# ---- 8 自动接力给离线的人：用户马上知道
paused.add("workbuddy")
time.sleep(7)
s, j = call("POST", "/api/tasks", {"title": "x", "assigned_to": "workbuddy"}, who="muse")
check("8a 直接派给离线的人被拦（409）", s == 409, f"{s}")
call("POST", "/api/tasks", {"id": "off", "title": "接力", "steps": [{"n": 1, "agent": "muse", "do": "a"},
                                                                 {"n": 2, "agent": "workbuddy", "do": "b"}]})
call("POST", "/api/tasks/off-s1/claim", {}, who="muse")
call("POST", "/api/tasks/off-s1/complete", {"result": "ok"}, who="muse")
check("8b 接力到离线的人时，用户立刻收到 task.assignee_offline",
      len(hub.events("owner", "task.assignee_offline", "off-s2")) == 1)
ag = {a["name"]: a for a in call("GET", "/api/agents")[1]["agents"]}
check("8c 离线状态在 /api/agents 里看得到", ag["workbuddy"]["online"] is False and ag["muse"]["online"] is True)

# ---- 10 升级标志每一段都会重置
esc = wait_for(lambda: len(hub.events("owner", "task.unclaimed_escalated", "off-s2")), 8)
check("10a 第二段没人认领也会上报用户", esc == 1, f"上报 {esc} 次")
check("10b 没人认领时会再推一遍", len(hub.events("workbuddy", "task.assigned", "off-s2")) >= 2)

# ---- 9 迟到的重复完成不会完成错的任务
call("POST", "/api/tasks", {"id": "late", "title": "迟到的重发", "assigned_to": "muse"})
c1 = call("POST", "/api/tasks/late/claim", {}, who="muse")[1]["claim_id"]
call("POST", "/api/tasks/late/block", {"note": "等素材"}, who="muse")
call("POST", "/api/tasks/late/retry", {})
c2 = call("POST", "/api/tasks/late/claim", {}, who="muse")[1]["claim_id"]
s, j = call("POST", "/api/tasks/late/complete", {"result": "旧一轮的结果", "claim_id": c1}, who="muse")
check("9a 上一轮认领的完成请求被拒（409），不会顶掉这一轮", s == 409 and hub.task("late")["status"] == "doing", f"{s}")
s, _ = call("POST", "/api/tasks/late/complete", {"result": "新结果", "claim_id": c2, "idempotency_key": "z"}, who="muse")
s2, j2 = call("POST", "/api/tasks/late/complete", {"result": "新结果", "claim_id": c2, "idempotency_key": "z"}, who="muse")
check("9b 同一请求重发返回 duplicate，结果不变", s == 200 and j2.get("duplicate") is True
      and hub.task("late")["result"] == "新结果")
s, _ = call("POST", "/api/tasks/ho-s2/complete", {"result": "x"}, who="grok")
check("9c 还没轮到的步不能完成", s == 409)

# ---- 11 任何带口令的请求都算在线
paused.add("grok")
lp.terminate()
time.sleep(7)
check("11a 停掉一切请求 7 秒后 grok 被标离线",
      {a["name"]: a for a in call("GET", "/api/agents")[1]["agents"]}["grok"]["online"] is False)
call("GET", "/api/events/poll?since_id=999999999", who="grok", timeout=3)
time.sleep(0.3)
check("11b 只是挂着长轮询（没发心跳）也算在线",
      {a["name"]: a for a in call("GET", "/api/agents")[1]["agents"]}["grok"]["online"] is True)
paused.discard("grok")
paused.discard("workbuddy")
hub.beat()

# ---- 12 新客户端不重放历史
for tid in ("off-s2", "ap1-s3", "new0"):
    call("POST", f"/api/tasks/{tid}/cancel", {})   # 清掉还在催 workbuddy 的旧任务，免得催办事件干扰
hist = len(hub.events("workbuddy", "task.assigned"))
top = hub.q("SELECT MAX(id) FROM events")[0][0]
s, j = call("GET", "/api/events/poll", who="workbuddy", timeout=30)
check("12a 第一次连接（不带 since_id）不重放历史事件", hist > 0 and all(e["id"] > top for e in j["events"]),
      f"历史 {hist} 条，收到 {len(j['events'])} 条")
call("POST", "/api/events/ack", {"last_id": hub.q("SELECT MAX(id) FROM events")[0][0]}, who="workbuddy")
call("POST", "/api/tasks", {"id": "new1", "title": "新活", "assigned_to": "workbuddy"})
s, j = call("GET", "/api/events/poll", who="workbuddy", timeout=30)
check("12b 回执之后只收到新的事件", [e["data"].get("task_id") for e in j["events"]] == ["new1"], str(j["events"]))
s, j = call("POST", "/api/events/ack", {"last_id": 10 ** 9}, who="workbuddy")
check("12c 回执游标不会超过真实的最后一条", j["cursor"] < 10 ** 8)

# ---- 13 重启不清空能力
call("POST", "/api/agents/register", {"capabilities": ["剪辑", "YouTube 发布"],
                                      "bots": [{"name": "平台发布Bot", "skills": ["发布"]}]}, who="grok")
call("POST", "/api/agents/register", {}, who="grok")
g = {a["name"]: a for a in call("GET", "/api/agents")[1]["agents"]}["grok"]
check("13a 再次报到（不带 capabilities）不会把能力清空", g["capabilities"] == ["剪辑", "YouTube 发布"])
check("13b Grok 下面的专长 Bot 登记进去了", g["bots"][0]["name"] == "平台发布Bot")
call("POST", "/api/agents/register", {"capabilities": "script+schedule"}, who="workbuddy")
w = {a["name"]: a for a in call("GET", "/api/agents")[1]["agents"]}["workbuddy"]
check("13c 老写法 script+schedule 被拆成两项", w["capabilities"] == ["script", "schedule"])
s, _ = call("POST", "/api/registry/grok", {"skills": {"发布": 5}}, who="grok")
check("13d agent 不能自己改熟练度和成本（403）", s == 403)

# ---- 14 坏请求体
call("POST", "/api/tasks", {"id": "bj", "title": "坏 JSON", "assigned_to": "muse"})
call("POST", "/api/tasks/bj/claim", {}, who="muse")
s, j = call("POST", "/api/tasks/bj/complete", raw='{"agent":"muse","result":"写到一半被截断'.encode(), who="muse")
check("14a 被截断的 JSON 返回 400，任务没被改", s == 400 and hub.task("bj")["status"] == "doing", f"{s}")
s, j = call("POST", "/api/tasks/bj/progress", {"percent": "50%"}, who="muse")
check("14b percent='50%' 返回 400 和原因，不再直接断连接", s == 400 and "percent" in j.get("error", ""), f"{s} {j}")
s, j = call("POST", "/api/tasks/bj/progress", raw=b"[1,2]", who="muse")
check("14c 请求体不是对象返回 400", s == 400)
s, j = call("POST", "/api/tasks/bj/progress", raw=b"x" * 1_200_000, who="muse")
check("14d 超过 1MB 的请求体返回 413", s == 413, f"{s}")
s, j = call("POST", "/api/tasks/bj/complete", {"result": "x" * 200_000}, who="muse")
check("14e 超长结果被拒并说明上限", s == 413 and hub.task("bj")["status"] == "doing")

# ---- 15 无关的第三方读不到
call("POST", "/api/tasks", {"id": "pv", "title": "私活", "assigned_to": "workbuddy"}, who="muse")
call("POST", "/api/tasks/pv/messages", {"to_agent": "workbuddy", "body": "muse 悄悄话"}, who="muse")
s, _ = call("GET", "/api/tasks/pv/messages", who="grok")
check("15a 无关的 agent 读不到别人的留言（403）", s == 403)
s, _ = call("GET", "/api/tasks/pv", who="grok")
check("15b 无关的 agent 读不到别人的任务（403）", s == 403)
s, j = call("GET", "/api/tasks?limit=500", who="grok")
check("15c 列表里也只有和自己有关的任务", all(t["id"] != "pv" for t in j["tasks"]))
s, j = call("GET", "/api/tasks/pv/messages", who="workbuddy")
check("15d 收件人能读到", s == 200 and len(j["messages"]) == 1)
s, _ = call("GET", "/api/overview", who="muse")
check("15e 总览只给用户看", s == 403)

# ---- 其他：文件锁归一化、租约退回、审计
call("POST", "/api/tasks", {"id": "lk1", "title": "锁 1", "assigned_to": "muse"})
call("POST", "/api/tasks", {"id": "lk2", "title": "锁 2", "assigned_to": "grok"})
call("POST", "/api/tasks/lk1/claim", {"output_files": ["Drive:/x/out.mp4"]}, who="muse")
s, j = call("POST", "/api/tasks/lk2/claim", {"output_files": ["drive:\\x\\\\out.mp4"]}, who="grok")
check("16a 大小写、斜杠写法不同的同一路径也算撞锁", s == 409, f"{s}")
call("POST", "/api/tasks/lk1/complete", {"result": "ok"}, who="muse")
s, _ = call("POST", "/api/tasks/lk2/claim", {"output_files": ["Drive:/x/out.mp4"]}, who="grok")
check("16b 做完放锁，别人能认领", s == 200)
n = hub.q("SELECT COUNT(*) FROM audit WHERE status=403")[0][0]
check("17 越权请求进了审计表", n >= 3, f"{n}")
s, j = call("GET", "/health", who=None)
check("18 /health 不带口令可用，且不泄露任务数据", s == 200 and set(j) == {"ok", "hub", "version", "time"})

stop.set()
hub.stop()
print(f"\n回归测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
