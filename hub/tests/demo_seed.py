#!/usr/bin/env python3
"""起一个带假 Claude 的中枢并灌一点演示数据，用来看看板长什么样。
用法：python3 hub/tests/demo_seed.py   然后浏览器开 http://127.0.0.1:18931/ui ，口令 tok-owner-012345678
"""
import os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HubProc, Mock, wait_for

mock = Mock(18930)
hub = HubProc(18931, os.path.join(tempfile.mkdtemp(prefix="hub-demo-"), "demo.db"),
              {"ANTHROPIC_API_KEY": "sk-demo", "ANTHROPIC_BASE_URL": "http://127.0.0.1:18930", "HUB_PROPOSE_MIN": "1",
               "HUB_OFFLINE_SEC": "3600"})
c = hub.call
hub.beat("muse", "grok")
c("POST", "/api/agents/register", {"bots": [{"name": "剪辑Bot", "skills": ["视频剪辑"]}, {"name": "平台发布Bot", "skills": ["发布"]},
                                             {"name": "UI设计Bot", "skills": ["UI设计"]}]}, who="grok")
G = [{"key": "shoot", "title": "整理素材", "do": "从网盘挑可用镜头", "capability": ["本地文件"], "est_hours": 1, "suggested_agent": "workbuddy"},
     {"key": "cut", "title": "剪辑成片", "do": "剪 3 分钟", "capability": ["视频剪辑"], "depends_on": ["shoot"], "est_hours": 3, "suggested_agent": "grok"},
     {"key": "pub", "title": "发布到 YouTube", "do": "上传", "capability": ["发布"], "depends_on": ["cut"], "est_hours": 0.5, "suggested_agent": "grok"}]
M = [{"key": "research", "title": "竞品调研", "do": "看 5 条同类视频", "capability": ["调研"], "est_hours": 1, "suggested_agent": "muse"},
     {"key": "script", "title": "写脚本", "do": "3 分钟口播", "capability": ["脚本"], "depends_on": ["research"], "est_hours": 1, "suggested_agent": "muse"},
     {"key": "cut", "title": "剪辑", "do": "按脚本剪", "capability": ["视频剪辑"], "depends_on": ["script"], "est_hours": 2},
     {"key": "check", "title": "验收", "do": "核对时长字幕", "capability": ["审核"], "depends_on": ["cut"], "est_hours": 0.5, "suggested_agent": "muse"}]
for pid, title in (("snow", "雪地胎测评短视频"), ("song", "线上歌手首支单曲")):
    c("POST", "/api/projects", {"id": pid, "title": title, "brief": "做一条 3 分钟的测评短视频，发 YouTube 和小红书。", "budget_usd": 60,
                                "deadline": "2026-11-28", "proposers": ["muse", "grok"]})
    c("POST", f"/api/projects/{pid}/proposals", {"summary": "先备素材再剪，发布交给平台发布 Bot。", "nodes": G}, who="grok")
    c("POST", f"/api/projects/{pid}/proposals", {"summary": "先调研再写脚本，最后加一步验收。", "risks": "素材不够要补拍", "nodes": M}, who="muse")
    wait_for(lambda: c("GET", f"/api/projects/{pid}")[1]["project"]["status"] == "awaiting_approval", 30)
p = c("GET", "/api/projects/snow")[1]["project"]
c("POST", "/api/projects/snow/plan/approve", {"approved": True, "plan_hash": p["plan_hash"]})
wait_for(lambda: hub.task("snow-cover")["status"] == "done", 20)
cid = c("POST", "/api/tasks/snow-script/claim", {}, who="muse")[1]["claim_id"]
c("POST", "/api/tasks/snow-script/complete", {"result": "脚本 v1：开场 5 秒钩子，三个卖点，结尾引导。", "claim_id": cid,
                                             "output_files": ["Drive:/snow/script.md"], "usage": {"cost_usd": 0.6, "minutes": 14}}, who="muse")
c("POST", "/api/tasks/snow-cut/claim", {}, who="grok")
c("POST", "/api/tasks/snow-cut/progress", {"percent": 40, "note": "粗剪完成", "usage": {"cost_usd": 1.8, "minutes": 35}}, who="grok")
c("POST", "/api/tasks/snow-cut/messages", {"to_agent": "owner", "body": "样片在 Drive:/snow/rough.mp4，3 分 05 秒，要不要压到 3 分钟内？"}, who="grok")
c("POST", "/api/projects/snow/directives", {"text": "看了样片，只做 2 分钟，片尾用图片代替"})
wait_for(lambda: any(d["status"] == "proposed" for d in c("GET", "/api/projects/snow")[1]["project"]["directives"]), 20)
print("ready", flush=True)
if "--once" not in sys.argv:
    try:
        while True:
            hub.beat("muse", "grok"); time.sleep(5)
    except KeyboardInterrupt:
        pass
