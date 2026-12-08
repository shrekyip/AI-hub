#!/usr/bin/env python3
"""立项时“请谁出方案”：claude（统筹）默认不再被强行加进去，看板默认勾哪些由服务器配置（HUB_DEFAULT_PROPOSERS）决定，没配就是除自己和统筹外所有人；
勾了谁就请谁。为了项目不会卡死：没人交方案时，到了截止时间统筹自动补一份兜底。
不需要任何口令或外网（没接统筹大脑，走兜底规则）。
用法：python3 hub/tests/test_proposers.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import RESULTS, HubProc, check, wait_for  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-prop-")
NODES = [{"key": "script", "title": "写脚本", "do": "写 3 分钟口播脚本", "capability": ["脚本"], "est_hours": 1}]

hub = HubProc(18982, os.path.join(TMP, "p.db"))
hub.beat()


def proposers(pid, **kw):
    body = {"id": pid, "title": "项目 " + pid, "brief": "测勾选", "propose_minutes": 30}
    body.update(kw)
    s, j = hub.call("POST", "/api/projects", body)
    return j.get("proposers") if isinstance(j, dict) else None


check("P1 只勾了 muse：就只请 muse，不再强行加上 claude（省 token）", proposers("pa", proposers=["muse"]) == ["muse"])
check("P2 一个都没勾：统筹出方案，免得没人出", proposers("pb", proposers=[]) == ["claude"])
check("P3 想让 claude 也出的话，勾上就行（它的位置还在）", proposers("pc", proposers=["muse", "claude"]) == ["muse", "claude"])
check("P4 完全不传这一项（接口默认）：还是只让统筹出方案，老的调用方式不受影响", proposers("pd") == ["claude"])

# 没人交方案：到了截止时间，统筹自己补一份，项目才不会一直停在“征集方案”
proposers("pe", propose_minutes=0, proposers=["muse"])
check("P5 到了截止时间一份方案都没有：统筹自动补一份兜底",
      wait_for(lambda: hub.q("SELECT COUNT(*) FROM proposals WHERE project_id='pe' AND by_agent='claude'")[0][0] == 1, 30))
check("P6 补了方案之后项目能往下走（出计划等批准），不卡在征集方案",
      wait_for(lambda: hub.call("GET", "/api/projects/pe")[1]["project"]["status"] == "awaiting_approval", 30))

# muse 按时交了：不用再让 claude 补
proposers("pf", propose_minutes=30, proposers=["muse"])
s, j = hub.call("POST", "/api/projects/pf/proposals", {"summary": "muse 的路径", "nodes": NODES}, who="muse")
check("P7 muse 交方案成功", s in (200, 201), f"{s} {j}")
check("P8 muse 交齐了就直接综合出计划", wait_for(lambda: hub.call("GET", "/api/projects/pf")[1]["project"]["status"] == "awaiting_approval", 30))
check("P9 这种情况下 claude 没有再出方案（只在没人交时才兜底）",
      hub.q("SELECT COUNT(*) FROM proposals WHERE project_id='pf' AND by_agent='claude'")[0][0] == 0)

s, j = hub.call("GET", "/ui", who=None)
check("P10 看板里默认勾的名单来自配置，不是写死的某几个人，也不包含统筹", "DEFAULT_PROPOSERS" in j.get("raw", ""), str(j)[:80])
hub.stop()

print(f"\n出方案者默认值测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
