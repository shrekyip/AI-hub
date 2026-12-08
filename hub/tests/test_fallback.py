#!/usr/bin/env python3
"""没接 Claude 时中枢照常运转（兜底规则），以及客户端命令行走一遍完整流程。
用法：python3 hub/tests/test_fallback.py
"""
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, TOK, HubProc, check, wait_for  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-fb-")
CLIENT = os.path.join(os.path.dirname(HUB_DIR), "scripts", "agent_client.py")
hub = HubProc(18941, os.path.join(TMP, "c.db"), {"HUB_OFFLINE_SEC": "3600"})
call = hub.call
hub.beat()


def cli(agent, *args):
    r = subprocess.run([sys.executable, CLIENT, "--agent", agent, "--hub", f"http://127.0.0.1:{hub.port}",
                        "--inbox", os.path.join(TMP, "inbox-" + agent), *args], capture_output=True, text=True,
                       env=dict(os.environ, HUB_TOKEN=TOK[agent]), cwd=TMP)
    try:
        return r.returncode, json.loads(r.stdout)
    except ValueError:
        return r.returncode, {"raw": r.stdout + r.stderr}


s, j = call("POST", "/api/projects", {"id": "site", "title": "给客户做产品官网", "brief": "一页式官网加询盘表单", "propose_minutes": 0,
                                  "proposers": ["grok", "claude"]})
prop = os.path.join(TMP, "prop.json")
json.dump({"summary": "Grok 的路径", "nodes": [
    {"key": "design", "title": "出页面设计稿", "do": "一页式", "capability": ["UI设计"], "est_hours": 2},
    {"key": "build", "title": "写前端并部署", "do": "静态站", "capability": ["前端开发"], "depends_on": ["design"], "est_hours": 3},
    {"key": "docs", "title": "整理产品资料", "do": "从本地文件夹整理", "capability": ["本地文件"], "est_hours": 1},
    {"key": "launch", "title": "上线并群发给目标客户", "do": "发开发信", "capability": ["客户开发"], "depends_on": ["build", "docs"],
     "est_hours": 1}]}, open(prop, "w"), ensure_ascii=False)
rc, j = cli("grok", "--propose", "site", "--file", prop)
check("FB1 客户端命令行能交方案", rc == 0 and j.get("ok"), str(j))
p = wait_for(lambda: (lambda x: x if x and x["status"] == "awaiting_approval" else None)(
    call("GET", "/api/projects/site")[1].get("project")), 20)
check("FB2 没接 Claude 也能出计划（规则兜底），并注明没经过 Claude", p is not None and p["plan"]["source"] == "heuristic")
by = {n["key"]: n["agent"] for n in p["plan"]["nodes"]}
check("FB3 兜底分配按能力登记挑人：设计和前端给 grok，本地文件给 workbuddy", by["design"] == "grok" and by["build"] == "grok"
      and by["docs"] == "workbuddy", str(by))
check("FB4 Claude 没启用时不会被派活", "claude" not in by.values())
check("FB5 模板方案和 grok 的方案都在，兜底选了 grok 那份", {x["by"] for x in p["proposals"]} == {"claude", "grok"}
      and p["plan"]["based_on"] == ["grok"])
call("POST", "/api/projects/site/plan/approve", {"approved": True, "plan_hash": p["plan_hash"]})
check("FB6 “群发给客户”这一步自动加了用户放行", hub.task("site-launch.ok") is not None)
rc, j = cli("grok", "--list")
check("FB7 客户端 --list 看到自己的待办", rc == 0 and [t["id"] for t in j["tasks"]] == ["site-design"], str(j)[:200])
rc, j = cli("grok", "--claim", "site-design", "--outputs", "Drive:/site/design.fig")
check("FB8 客户端认领并声明输出文件", rc == 0 and j.get("claim_id"))
call("POST", "/api/projects/site/directives", {"text": "主色改成深蓝", "task_id": "site-design"})
d = wait_for(lambda: next((x for x in call("GET", "/api/projects/site")[1]["project"]["directives"] if x["status"] == "proposed"), None), 15)
check("FB9 没接 Claude 时，点名任务的变更指令直接变成改那个任务的要求", d is not None and d["source"] == "fallback"
      and d["changes"] == [dict(d["changes"][0], op="revise", task_id="site-design")])
call("POST", f"/api/projects/site/directives/{d['id']}/apply", {"approved": True})
out = os.path.join(TMP, "result.md")
open(out, "w", encoding="utf-8").write("设计稿完成，主色深蓝。")
rc, j = cli("grok", "--complete", "site-design", "--result-file", out, "--outputs", "Drive:/site/design.fig",
            "--hash", f"{out}=Drive:/site/design-notes.md", "--cost", "0.8", "--minutes", "20")
check("FB10 没确认新要求，客户端交活被拒并提示版本", rc == 2 and j.get("http") == 409 and j.get("rev") == 2, str(j))
rc, j = cli("grok", "--ack-revision", "site-design")
check("FB11 客户端确认新要求", rc == 0)
rc, j = cli("grok", "--complete", "site-design", "--result-file", out, "--outputs", "Drive:/site/design.fig",
            "--hash", f"{out}=Drive:/site/design-notes.md", "--cost", "0.8", "--minutes", "20")
t = hub.task("site-design")
check("FB12 客户端交活：结果、文件校验值、用量都进去了", rc == 0 and t["status"] == "done" and len(t["artifacts"][0]["sha256"]) == 64
      and abs(t["actual_cost"] - 0.8) < 1e-6, str(t.get("artifacts")))
rc, j2 = cli("grok", "--complete", "site-design", "--result-file", out)
check("FB13 客户端重复交活是幂等的", rc == 0 and j2.get("duplicate") is True)
call("POST", "/api/projects/site/directives", {"text": "整体进度往前赶"})
d = wait_for(lambda: next((x for x in call("GET", "/api/projects/site")[1]["project"]["directives"]
                           if x["status"] == "proposed" and x["text"] == "整体进度往前赶"), None), 15)
check("FB14 没点名任务又没接 Claude：只把话带给正在干活的人，并说明原因", d is not None
      and all(c["op"] == "message" for c in d["changes"]) and "没接 Claude" in d["analysis"])
call("POST", "/api/tasks", {"id": "own1", "title": "给 Claude 的文字活", "assigned_to": "claude", "force": True})
check("FB15 没接 Claude 时派给 claude 的活会卡住并说明原因，而不是静悄悄等着",
      wait_for(lambda: hub.task("own1")["status"] == "blocked", 15) and "ANTHROPIC_API_KEY" in hub.task("own1")["note"])
s, o = call("GET", "/api/overview")
check("FB16 总览如实显示 Claude 没启用、推送没配", o["chief_ready"] is False and o["push_channels"] == [])
s, body = call("GET", "/ui", who=None)
check("FB17 看板页面能打开", s == 200 and "Agent Hub" in body.get("raw", ""))

hub.stop()

# ---- 反向代理不在 127.0.0.1（例如 Caddy 在 Docker 容器里）时，认访客 IP 的规则
import http.client  # noqa: E402


def xff(h, ip, token):
    c = http.client.HTTPConnection("127.0.0.1", h.port, timeout=10)
    try:
        c.request("GET", "/api/tasks", headers={"X-Hub-Token": token, "X-Forwarded-For": ip})
        r = c.getresponse()
        r.read()
        return r.status
    finally:
        c.close()


BAD = "wrong-token-000000000"
px = HubProc(18942, os.path.join(TMP, "px.db"))          # 默认：信任本机代理带来的 X-Forwarded-For
for _ in range(20):
    xff(px, "203.0.113.9", BAD)
check("PX1 代理可信时按真实访客分别计数：错 20 次的那个来源被锁", xff(px, "203.0.113.9", BAD) == 429)
check("PX2 代理可信时别的访客不受牵连", xff(px, "198.51.100.7", BAD) == 401)
for _ in range(20):
    xff(px, "198.51.100.99, 203.0.113.50", BAD)
check("PX3 访客自己伪造的前半段不算数，只认代理写的最后一段",
      xff(px, "198.51.100.4, 203.0.113.50", BAD) == 429 and xff(px, "203.0.113.50, 198.51.100.8", BAD) == 401)
check("PX7 被锁的来源带着正确口令照样能进（锁定只拦错的）", xff(px, "203.0.113.9", TOK["muse"]) == 200)
px.stop()

px = HubProc(18943, os.path.join(TMP, "px2.db"), {"HUB_TRUSTED_PROXIES": "192.0.2.0/24"})   # 本机不在可信名单里
for _ in range(20):
    xff(px, "203.0.113.9", BAD)
check("PX4 来源不在可信名单时不理会 X-Forwarded-For（换个声称的 IP 也照样被锁）", xff(px, "198.51.100.7", BAD) == 429)
check("PX8 所有访客是同一个来源、且已被锁时，各家的正确口令都不受影响",
      all(xff(px, "198.51.100.7", TOK[n]) == 200 for n in ("muse", "grok", "workbuddy", "owner")))
check("PX9 锁定期间错的口令一直是 429，不会因为有人用对了就解锁", xff(px, "198.51.100.7", BAD) == 429)
px.stop()

px = HubProc(18944, os.path.join(TMP, "px3.db"), {"HUB_TRUSTED_PROXIES": "192.0.2.0/24, 127.0.0.1"})
for _ in range(20):
    xff(px, "203.0.113.9", BAD)
check("PX5 可信名单支持网段加单个地址", xff(px, "203.0.113.9", BAD) == 429 and xff(px, "198.51.100.7", BAD) == 401)
px.stop()

px = HubProc(18945, os.path.join(TMP, "px4.db"), {"HUB_TRUSTED_PROXIES": "not-an-ip"})
check("PX6 可信名单写错时拒绝启动", wait_for(lambda: not px.alive(), 5))
px.stop()

print(f"\n兜底与客户端测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
