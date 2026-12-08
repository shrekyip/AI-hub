#!/usr/bin/env python3
"""v1.4 新功能测试：立项 → 多方方案 → Claude 综合 → 用户批 → 分派执行 → 中途改需求 → 推送。
Claude 和 Telegram 用本机的假接口顶替（真实接口没法在测试里调），走的是同一套 HTTP 代码。
用法：python3 hub/tests/test_v14.py
"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import RESULTS, HubProc, Mock, check, wait_for  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v14-")
mock = Mock(18920)
hub = HubProc(18921, os.path.join(TMP, "b.db"), {
    "ANTHROPIC_API_KEY": "sk-test-key", "ANTHROPIC_BASE_URL": "http://127.0.0.1:18920",
    "TELEGRAM_BOT_TOKEN": "111:abc", "TELEGRAM_CHAT_ID": "4242", "TELEGRAM_API_BASE": "http://127.0.0.1:18920",
    "HUB_PUBLIC_URL": "https://hub.example.com", "HUB_PROPOSE_MIN": "1"})
call = hub.call
stop = threading.Event()


def keep():
    while not stop.is_set():
        hub.beat()
        stop.wait(2)


hub.beat()
threading.Thread(target=keep, daemon=True).start()
call("POST", "/api/agents/register", {"capabilities": ["剪辑", "发布"],
                                      "bots": [{"name": "剪辑Bot", "skills": ["视频剪辑"]},
                                               {"name": "平台发布Bot", "skills": ["发布"]}]}, who="grok")

# ---------------------------------------------------------------- 立项与方案
s, j = call("POST", "/api/projects", {"title": "x", "brief": "y"}, who="muse")
check("A1 只有用户本人能立项", s == 403)
s, j = call("POST", "/api/projects", {"id": "snow", "title": "雪地胎测评视频",
                                      "brief": "做一条 3 分钟的雪地胎测评短视频，发 YouTube", "budget_usd": 50,
                                      "deadline": "2026-11-30", "proposers": ["muse", "grok", "workbuddy", "claude"]})
check("A2 立项成功，向勾选的各家和 Claude 征集方案", s == 201 and set(j["proposers"]) == {"muse", "grok", "workbuddy", "claude"}, str(j))
ev = hub.events("grok", "project.proposal_requested")
check("A3 各家收到出方案的请求，带项目说明", len(ev) == 1 and "雪地胎" in ev[0][1]["brief"])
GROK_NODES = [{"key": "shoot", "title": "整理素材", "do": "从 OneDrive 挑素材", "capability": ["本地文件"], "est_hours": 1},
              {"key": "cut", "title": "剪辑", "do": "剪 3 分钟", "capability": ["视频剪辑"], "depends_on": ["shoot"],
               "est_hours": 3, "suggested_agent": "grok"}]
s, j = call("POST", "/api/projects/snow/proposals", {"summary": "Grok 的路径", "nodes": GROK_NODES}, who="grok")
check("A4 grok 交方案", s == 201, str(j))
s, j = call("POST", "/api/projects/snow/proposals", {"summary": "坏方案", "nodes": [
    {"key": "a", "title": "a", "do": "a", "depends_on": ["b"]}, {"key": "b", "title": "b", "do": "b", "depends_on": ["a"]}]},
    who="muse")
check("A5 依赖成环的方案被拒（400）", s == 400 and "环" in j["error"], str(j))
s, j = call("POST", "/api/projects/snow/proposals", {"summary": "x", "nodes": [{"key": "a b", "title": "a", "do": "a"}]}, who="muse")
check("A6 节点 key 不合规被拒", s == 400)
s, j = call("POST", "/api/projects/snow/proposals", {"summary": "Muse 的路径", "nodes": [
    {"key": "script", "title": "脚本", "do": "写脚本", "capability": ["脚本"], "est_hours": 1}]}, who="muse")
check("A7 muse 交方案", s == 201)
p = wait_for(lambda: (lambda x: x if x and any(q["by"] == "claude" for q in x["proposals"]) else None)(
    call("GET", "/api/projects/snow")[1].get("project")))
check("A8 Claude 自己的方案也进来了", p is not None and len(p["proposals"]) >= 3)
check("A9 调 Claude 用的是配置的 key，并强制走结构化输出",
      mock.claude_calls and mock.claude_calls[0]["key"] == "sk-test-key"
      and mock.claude_calls[0]["tool_choice"] == {"type": "tool", "name": "submit_proposal"})
check("A10 别家的内容在提示词里包成资料", "<data name=\"project\">" in mock.claude_calls[0]["user"])
call("POST", "/api/projects/snow/proposals", {"summary": "WorkBuddy 的路径", "nodes": [
    {"key": "files", "title": "备素材", "do": "整理 OneDrive", "capability": ["本地文件"]}]}, who="workbuddy")
p = wait_for(lambda: (lambda x: x if x and x["status"] == "awaiting_approval" else None)(
    call("GET", "/api/projects/snow")[1].get("project")))
check("B1 各家都交了之后 Claude 给出综合计划，项目进入待批", p is not None)
plan = p["plan"]
check("B2 计划带推荐理由和依据", "muse" in plan["rationale"] and plan["based_on"] == ["claude", "grok"])
check("B3 计划带成本和工时估算", plan["est_hours"] > 0 and plan["est_cost"] is not None)
check("B4 用户收到“计划等你批”的推送", wait_for(lambda: any("计划等你批" in m for m in mock.tg_sent)), str(mock.tg_sent))
check("B5 推送里带看板链接", any("https://hub.example.com/ui#/p/snow" in m for m in mock.tg_sent))
s, _ = call("POST", "/api/projects/snow/plan/approve", {"approved": True, "plan_hash": p["plan_hash"]}, who="muse")
check("B6 agent 批不了计划（403）", s == 403)
s, j = call("POST", "/api/projects/snow/plan/approve", {"approved": True, "plan_hash": "deadbeef"})
check("B7 plan_hash 对不上不能批（看的和批的必须是同一版）", s == 409)
s, _ = call("POST", "/api/projects/snow/proposals", {"summary": "后补", "nodes": GROK_NODES}, who="grok")
check("B8 进入待批后不能再偷偷换方案", s == 409)
nodes = [dict(n) for n in plan["nodes"]]
for n in nodes:
    if n["key"] == "script":
        n["est_hours"] = 1.5
s, j = call("POST", "/api/projects/snow/plan/edit", {"nodes": nodes})
check("B9 用户能在批之前手改计划，改完是新的一版", s == 200 and j["plan_hash"] != p["plan_hash"])
s, _ = call("POST", "/api/projects/snow/plan/approve", {"approved": True, "plan_hash": p["plan_hash"]})
check("B10 旧版本的 hash 批不了改过的计划", s == 409)
s, j = call("POST", "/api/projects/snow/plan/approve", {"approved": True, "plan_hash": j["plan_hash"]})
check("B11 用户批准，项目开工", s == 200 and call("GET", "/api/projects/snow")[1]["project"]["status"] == "running")
s, _ = call("POST", "/api/projects/snow/plan/approve", {"approved": True, "plan_hash": p["plan_hash"]})
check("B12 开工后不能再批计划（不会重置在途任务）", s == 409)

# ---------------------------------------------------------------- 执行
T = lambda k: hub.task(f"snow-{k}")  # noqa: E731
check("C1 没有依赖的步立刻派出去，有依赖的等着", T("script")["status"] == "pending" and T("cut")["status"] == "waiting")
check("C2 Grok 下面具体哪个 Bot 跟着任务走", T("cut")["role"] == "剪辑Bot")
gate = hub.task("snow-pub.ok")
check("C3 发布步前自动插了一道用户放行", gate and gate["type"] == "approval" and "snow-pub.ok" in T("pub")["depends_on"])
check("C4 派给 Claude 的文字步由中枢直接调 Claude 做完",
      wait_for(lambda: T("cover")["status"] == "done") and "标题一" in T("cover")["result"])
s, j = call("POST", "/api/tasks/snow-script/claim", {}, who="muse")
cid = j["claim_id"]
s, j = call("POST", "/api/tasks/snow-script/complete",
            {"result": "脚本正文……", "claim_id": cid, "output_files": ["Drive:/snow/script.md"],
             "artifacts": [{"path": "Drive:/snow/script.md", "sha256": "ab" * 32, "size": 2048}],
             "usage": {"cost_usd": 0.42, "minutes": 9, "tokens": 120000}}, who="muse")
check("C5 muse 完成脚本并报用量", s == 200)
check("C6 下游自动派给 grok", T("cut")["status"] == "pending" and len(hub.events("grok", "task.assigned", "snow-cut")) == 1)
s, j = call("POST", "/api/tasks/snow-cut/claim", {"output_files": ["Drive:/snow/cut.mp4"]}, who="grok")
cut_claim = j["claim_id"]
up = j["task"]["upstream"]
check("C7 认领时拿到上游的结果、文件和校验值", up[0]["result"] == "脚本正文……" and up[0]["artifacts"][0]["sha256"] == "ab" * 32)
s, _ = call("GET", "/api/tasks/snow-cut", who="workbuddy")
check("C8 没参与这个项目的 agent 看不到任务", s == 403)

# ---------------------------------------------------------------- 中途改需求
s, j = call("POST", "/api/projects/snow/directives", {"text": "看了样片，改成 2 分钟"}, who="grok")
check("D1 只有用户能下变更指令", s == 403)
s, j = call("POST", "/api/projects/snow/directives", {"text": "看了样片，视频只做 2 分钟"})
did = j["directive_id"]
d = wait_for(lambda: next((x for x in call("GET", "/api/projects/snow")[1]["project"]["directives"]
                           if x["id"] == did and x["status"] == "proposed"), None))
check("D2 Claude 分析出影响范围，给出变更集等用户确认", d is not None and d["changes"][0]["task_id"] == "snow-cut", str(d))
check("D3 确认之前任务要求没动", T("cut")["rev"] == 1)
check("D4 用户收到“变更等你确认”的推送", wait_for(lambda: any("变更等你确认" in m for m in mock.tg_sent)))
s, _ = call("POST", f"/api/projects/snow/directives/{did}/apply", {"approved": True}, who="grok")
check("D5 agent 不能替用户确认变更", s == 403)
s, j = call("POST", f"/api/projects/snow/directives/{did}/apply", {"approved": True})
t = T("cut")
check("D6 用户确认后任务升到第 2 版，要求和工时都改了", s == 200 and t["rev"] == 2 and "2 分钟" in t["spec"] and t["est_hours"] == 1)
ev = hub.events("grok", "task.revised", "snow-cut")
check("D7 正在干活的 grok 收到 task.revised，要求确认", len(ev) == 1 and ev[0][1]["must_ack"] is True)
s, j = call("POST", "/api/tasks/snow-cut/complete", {"result": "3 分钟成片", "claim_id": cut_claim}, who="grok")
check("D8 没确认新要求就交活被拒（409），不会按旧要求交上来", s == 409 and j.get("rev") == 2, f"{s} {j}")
s, j = call("POST", "/api/tasks/snow-cut/progress", {"percent": 40}, who="grok")
check("D9 报进度时也会被提醒有新版本", j.get("revision_pending") is True)
s, _ = call("POST", "/api/tasks/snow-cut/ack-revision", {"rev": 1}, who="grok")
check("D10 确认的版本号不对被拒", s == 409)
s, _ = call("POST", "/api/tasks/snow-cut/ack-revision", {"rev": 2, "note": "收到，改 2 分钟"}, who="grok")
check("D11 grok 确认第 2 版，用户看得到", s == 200 and len(hub.events("owner", "task.revision_acked", "snow-cut")) == 1)
s, j = call("POST", "/api/tasks/snow-cut/revise", {"reason": "片尾改用图片代替"})
check("D12 用户也能直接改某个任务的要求（不经过 Claude）", s == 200 and j["task"]["rev"] == 3 and "图片代替" in j["task"]["spec"])
s, _ = call("POST", "/api/tasks/snow-cut/revise", {"reason": "我想改成 5 分钟"}, who="grok")
check("D13 干活的 agent 不能自己改要求", s == 403)
call("POST", "/api/tasks/snow-cut/ack-revision", {"rev": 3}, who="grok")
s, j = call("POST", "/api/tasks/snow-cut/complete", {"result": "2 分钟成片，片尾用图片", "claim_id": cut_claim, "rev": 3,
                                                     "usage": {"cost_usd": 3.1}}, who="grok")
check("D14 确认后按新要求交活成功", s == 200)
s, j = call("POST", "/api/tasks/snow-script/revise", {"reason": "开头加一句口播", "reopen": True})
check("D15 已做完的步可以打回返工", s == 200 and T("script")["status"] == "pending" and T("script")["rev"] == 2)
check("D16 返工时已做完的下游负责人收到“上游变了”", len(hub.events("grok", "task.upstream_changed", "snow-cut")) == 1)
c = call("POST", "/api/tasks/snow-script/claim", {}, who="muse")[1]["claim_id"]
call("POST", "/api/tasks/snow-script/complete", {"result": "脚本 v2", "claim_id": c}, who="muse")
s, j = call("POST", "/api/tasks/snow-cut/messages", {"to_agent": "grok", "body": "片头别超过 5 秒"})
check("D17 用户能直接在任务里跟 agent 对话", s == 201 and hub.events("grok", "message", "snow-cut")[0][1]["body"] == "片头别超过 5 秒")
call("POST", "/api/tasks/snow-cut/messages", {"to_agent": "owner", "body": "收到，已改", "kind": "feedback"}, who="grok")
check("D18 agent 回的话推到用户手机上", wait_for(lambda: any("grok 留言" in m for m in mock.tg_sent)))

# ---------------------------------------------------------------- 审批、推送、Telegram 回指令
check("E1 上游都做完后，放行请求推给用户", wait_for(lambda: hub.task("snow-pub.ok")["status"] == "pending")
      and wait_for(lambda: any("等你放行" in m and "/approve snow-pub.ok" in m for m in mock.tg_sent)))
check("E2 没放行之前发布步不动", T("pub")["status"] == "waiting")
mock.tg_updates.append({"update_id": 1, "message": {"chat": {"id": 999}, "text": "/approve snow-pub.ok"}})
time.sleep(2.5)
check("E3 别的 Telegram 聊天发来的指令不理", hub.task("snow-pub.ok")["status"] == "pending")
mock.tg_updates.append({"update_id": 2, "message": {"chat": {"id": 4242}, "text": "/approve snow-pub.ok 可以发"}})
check("E4 用户在 Telegram 里回 /approve，发布步放行并派给 grok", wait_for(lambda: T("pub")["status"] == "pending"))
mock.tg_updates.append({"update_id": 3, "message": {"chat": {"id": 4242}, "text": "/status"}})
check("E5 Telegram 里 /status 能看进度", wait_for(lambda: any("雪地胎测评视频" in m and "%" in m for m in mock.tg_sent)))
mock.tg_updates.append({"update_id": 4, "message": {"chat": {"id": 4242}, "text": "/say snow 发布标题里加上 2026"}})
check("E6 Telegram 里 /say 能下变更指令", wait_for(lambda: any("变更号" in m for m in mock.tg_sent)))

# ---------------------------------------------------------------- 看板数据：日程、资源、总览
p = call("GET", "/api/projects/snow")[1]["project"]
sch = p["schedule"]
check("F1 项目视图带日程：每个未完成任务有计划起止时间", sch["projected_finish"] and all(i["start"] <= i["finish"] for i in sch["items"]))
check("F2 日程带关键路径", "snow-pub" in sch["critical_path"])
res = {r["agent"]: r for r in p["resources"]["agents"]}
check("F3 资源页按 agent 汇总实际花费", res["muse"]["actual_cost"] >= 0.42 and res["grok"]["actual_cost"] >= 3.1, str(res))
check("F4 Claude 自己的 API 花费也记在账上", res["claude"]["actual_cost"] > 0)
check("F5 需要用户准备的东西和用到的垂直模型列出来了",
      p["resources"]["requires"] == ["产品卖点清单"] and p["resources"]["tools"] == ["heygen"])
check("F6 进度按完成的任务数算", 0 < p["progress"] < 100)
s, o = call("GET", "/api/overview")
check("F7 总览：项目、待我处理、各家状态和本月花费", s == 200 and o["projects"][0]["id"] == "snow"
      and o["month_spend"] > 3 and o["chief_ready"] is True and o["push_channels"] == ["telegram"])
g = {a["name"]: a for a in o["agents"]}
check("F8 交付记录开始累计（按能力标签）", any(t["skill"] == "脚本" and t["done"] >= 1 for t in g["muse"]["track"]))
check("F9 返工次数也记下来了", any(t["skill"] == "脚本" and t["reworked"] == 1 for t in g["muse"]["track"]))
s, j = call("POST", "/api/registry/muse", {"cost": {"plan": "Power", "monthly_usd": 20, "usd_per_hour": 0.5}})
check("F10 用户能在看板上改各家的成本登记", s == 200 and j["agent"]["cost"]["monthly_usd"] == 20)
s, j = call("POST", "/api/agents/match", {"needs": ["视频剪辑"], "est_hours": 2}, who="muse")
check("F11 按能力和成本给活找人，剪辑排第一的是 grok", j["matches"][0]["name"] == "grok")
s, j = call("POST", "/api/notify/test", {})
check("F12 测试通知能发出去", s == 200 and wait_for(lambda: any("测试通知" in m for m in mock.tg_sent)))

# ---------------------------------------------------------------- 预算与收尾
call("POST", "/api/tasks/snow-pub/claim", {}, who="grok")
s, j = call("POST", "/api/tasks/snow-pub/progress", {"percent": 50, "usage": {"cost_usd": 60}}, who="grok")
p = call("GET", "/api/projects/snow")[1]["project"]
check("G1 花费超过预算，项目自动暂停并通知用户", p["status"] == "paused"
      and wait_for(lambda: any("预算用完" in m for m in mock.tg_sent)))
s, _ = call("POST", "/api/projects/snow/resume", {"budget_usd": 200})
check("G2 用户加预算后恢复", s == 200)
for d in call("GET", "/api/projects/snow")[1]["project"]["directives"]:
    if d["status"] == "proposed":
        call("POST", f"/api/projects/snow/directives/{d['id']}/apply", {"approved": False})
t = T("pub")
call("POST", "/api/tasks/snow-pub/ack-revision", {"rev": t["rev"]}, who="grok")
s, j = call("POST", "/api/tasks/snow-pub/complete", {"result": "https://youtu.be/xxxx", "rev": t["rev"]}, who="grok")
p = call("GET", "/api/projects/snow")[1]["project"]
check("G3 最后一步做完，项目收尾", s == 200 and p["status"] == "done" and p["progress"] == 100, f"{s} {j} {p['status']}")
check("G4 用户收到“项目完成”的推送", wait_for(lambda: any("项目完成" in m for m in mock.tg_sent)))

# ---------------------------------------------------------------- Claude 的输出不可信
mock.plan_agent_override = "heygen"
call("POST", "/api/projects", {"id": "p2", "title": "第二个项目", "brief": "测 Claude 把活派给垂直模型", "propose_minutes": 0,
                               "proposers": ["grok"]})
call("POST", "/api/projects/p2/proposals", {"summary": "grok", "nodes": GROK_NODES}, who="grok")
p = wait_for(lambda: (lambda x: x if x and x["status"] == "awaiting_approval" else None)(
    call("GET", "/api/projects/p2")[1].get("project")), 30)
sc = next((n for n in (p or {"plan": {"nodes": []}})["plan"]["nodes"] if n["key"] == "script"), {})
check("H1 Claude 把节点派给垂直模型（不合规）：中枢不认，按能力改派并注明",
      p is not None and all(n["agent"] != "heygen" for n in p["plan"]["nodes"]) and "heygen 不能当负责人" in sc.get("why", ""),
      str(sc))
check("H2 计划里每个节点都分好了人", p is not None and all(n["agent"] for n in p["plan"]["nodes"]))
s, j = call("POST", "/api/projects/p2/plan/approve", {"approved": False, "feedback": "太粗了，加一步验收"})
check("H3 用户驳回计划并写意见，项目回到征集方案", s == 200 and call("GET", "/api/projects/p2")[1]["project"]["status"]
      in ("proposing", "awaiting_approval"))
mock.plan_agent_override = None
p = wait_for(lambda: (lambda x: x if x and x["status"] == "awaiting_approval" and "太粗了" in mock.claude_calls[-1]["user"] else None)(
    call("GET", "/api/projects/p2")[1].get("project")), 30)
check("H4 驳回后 Claude 带着用户意见重新出计划", p is not None and "太粗了" in mock.claude_calls[-1]["user"])
call("POST", "/api/projects/p2/plan/approve", {"approved": True, "plan_hash": p["plan_hash"]})
s, j = call("POST", "/api/projects/p2/directives", {"text": "手写变更", "changes": [
    {"op": "add", "key": "qa", "title": "验收", "do": "对照脚本检查成片", "agent": "muse", "depends_on": ["p2-cut"],
     "before": ["p2-pub.ok"]}, {"op": "cancel", "task_id": "p2-cover"},
    {"op": "revise", "task_id": "nope", "reason": "x"}]})
check("H5 变更集里指了不存在的任务，整条被拒", s == 400)
s, j = call("POST", "/api/projects/p2/directives", {"text": "加一步验收，封面不要了", "changes": [
    {"op": "add", "key": "qa", "title": "验收", "do": "对照脚本检查成片", "agent": "muse", "depends_on": ["p2-cut"],
     "before": ["p2-pub.ok"]}, {"op": "cancel", "task_id": "p2-cover"}]})
s, j = call("POST", f"/api/projects/p2/directives/{j['directive_id']}/apply", {"approved": True})
qa = hub.task("p2-qa")
check("H6 用户手写的变更：新增一步并排到放行之前、取消一步", s == 200 and qa["status"] == "waiting"
      and "p2-qa" in hub.task("p2-pub.ok")["depends_on"] and hub.task("p2-cover")["status"] == "cancelled")
s, _ = call("POST", "/api/projects/p2/cancel", {})
check("H7 取消项目，没做完的任务一并取消", s == 200 and hub.task("p2-script")["status"] == "cancelled")

stop.set()
hub.stop()
print(f"\nv1.4 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
