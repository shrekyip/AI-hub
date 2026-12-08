#!/usr/bin/env python3
"""v1.5.3：任务卡住以后，用户在看板上能补充信息、反馈、重做、取消。
1) 重试可以带“补充信息”：补充写进任务要求（版本号 +1，旧版本存历史），然后一步重新派出；
2) 要求被补充过很长以后，外部智能体拿到的说明里仍然看得到最新的补充（以前超过 4000 字会被砍掉末尾）；
3) 被拒绝的审批也能重新提交；
4) 看板任务页的操作不再靠浏览器弹窗（prompt / confirm），改成页面里直接填、直接点。
不需要口令和外网。用法：python3 hub/tests/test_v153.py
"""
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, HubProc, check  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v153-")
hub = HubProc(18971, os.path.join(TMP, "a.db"))
call = hub.call
hub.beat()


def block_one(tid, spec="写一段产品介绍", assignee="muse", how="block", **extra):
    call("POST", "/api/tasks", dict({"id": tid, "title": "任务 " + tid, "assigned_to": assignee, "spec": spec}, **extra))
    s, j = call("POST", f"/api/tasks/{tid}/claim", {}, who=assignee)
    call("POST", f"/api/tasks/{tid}/{how}", {"note": "缺产品名，做不了"}, who=assignee)
    return hub.task(tid)


# ---- A 重试可以带补充信息
t0 = block_one("sp1")
check("A1 前提：任务卡住了（blocked），版本是第 1 版", t0["status"] == "blocked" and t0["rev"] == 1, str(t0)[:200])
s, j = call("POST", "/api/tasks/sp1/retry", {"supplement": "产品叫雪地胎 X1，面向东北车主，50 字以内"})
t1 = hub.task("sp1")
check("A2 带补充信息重试成功（200），任务重新派出（pending）", s == 200 and t1["status"] == "pending", f"{s} {j}")
check("A3 补充信息写进了任务要求，原来的要求还在，版本 +1",
      "雪地胎 X1" in t1["spec"] and t1["spec"].startswith("写一段产品介绍") and "补充" in t1["spec"] and t1["rev"] == 2, t1["spec"][:300])
hs = hub.q("SELECT data, rev FROM history WHERE kind='spec' AND ref='sp1'")
check("A4 补充前的旧要求存进了历史，没有覆盖", len(hs) == 1 and "写一段产品介绍" in hs[0][0] and "雪地胎" not in hs[0][0] and hs[0][1] == 1, str(hs)[:200])
check("A5 工作笔记里记了一条补充（谁、什么时候看得到）",
      any("补充" in n["body"] and "雪地胎 X1" in n["body"] for n in call("GET", "/api/tasks/sp1")[1]["task"]["notes"]))
check("A6 重试次数 +1", t1["retry_count"] == 1)
s, nj = call("GET", "/api/agent/next?claim=1&format=json", who="muse")
check("A7 muse 重新领活时，说明里能看到补充信息和第 2 版", s == 200 and "雪地胎 X1" in nj.get("brief", "") and "第 2 版" in nj.get("brief", ""), str(nj)[:300])

# ---- B 不带补充，行为和以前一样
t0 = block_one("sp2")
s, _ = call("POST", "/api/tasks/sp2/retry", {})
t1 = hub.task("sp2")
check("B1 不带补充的重试和以前一样：要求和版本都不变", s == 200 and t1["status"] == "pending" and t1["rev"] == 1 and t1["spec"] == "写一段产品介绍", str(t1)[:200])
block_one("sp3")
s, _ = call("POST", "/api/tasks/sp3/retry", {"supplement": "   "})
check("B2 补充写的全是空格，当作没写：能重试，要求不变", s == 200 and hub.task("sp3")["rev"] == 1 and hub.task("sp3")["status"] == "pending")
block_one("sp4")
s, j = call("POST", "/api/tasks/sp4/retry", {"supplement": "长" * 5000})
check("B3 补充太长（超过 4000 字）被拒（413，和别处超长的提示一致），任务还是卡住的，什么都没改",
      s == 413 and hub.task("sp4")["status"] == "blocked" and hub.task("sp4")["rev"] == 1, f"{s} {j}")
block_one("sp5", assignee="grok")
s, _ = call("POST", "/api/tasks/sp5/retry", {"supplement": "我是 muse，想偷偷改要求"}, who="muse")
check("B4 没权限的人（既不是用户、项目经理，也不是建任务的人）带补充重试被拒（403），要求没被改",
      s == 403 and hub.task("sp5")["rev"] == 1 and "偷偷" not in hub.task("sp5")["spec"] and hub.task("sp5")["status"] == "blocked")
call("POST", "/api/tasks", {"id": "sp6", "title": "做完的", "assigned_to": "muse", "spec": "已完成的活"})
c = call("POST", "/api/tasks/sp6/claim", {}, who="muse")[1]["claim_id"]
call("POST", "/api/tasks/sp6/complete", {"result": "好了", "claim_id": c}, who="muse")
s, _ = call("POST", "/api/tasks/sp6/retry", {"supplement": "再补一句"})
check("B5 已经做完的任务不能用重试（409），要求没被改", s == 409 and hub.task("sp6")["rev"] == 1 and "再补一句" not in hub.task("sp6")["spec"])
t0 = block_one("sp7", how="fail")
s, _ = call("POST", "/api/tasks/sp7/retry", {"supplement": "换个角度写"})
check("B6 失败（failed）的任务也能带补充重试", t0["status"] == "failed" and s == 200 and "换个角度写" in hub.task("sp7")["spec"] and hub.task("sp7")["status"] == "pending")

# ---- C 补充信息不会被外部智能体的说明截掉
long_spec = "背景资料。" + "这是很长的背景说明，" * 480  # 约 5000 字，超过说明里 4000 字的上限
block_one("sp8", spec=long_spec, assignee="workbuddy")
call("POST", "/api/tasks/sp8/retry", {"supplement": "最新补充：改成两分钟 SENTINEL-LATEST"})
s, nj = call("GET", "/api/agent/next?claim=1&format=json", who="workbuddy")
brief = nj.get("brief", "")
check("C1 要求本身超过 4000 字时，外部智能体拿到的说明里仍有最新的补充",
      s == 200 and "SENTINEL-LATEST" in brief and "sp8" in brief, brief[:200] + " ... " + brief[-300:])
check("C2 说明开头的原始要求也还在，中间被省略的地方有标记，整份说明没超过上限",
      "背景资料。" in brief and "省略" in brief and len(brief) <= 12000, f"{len(brief)} {brief[:120]}")

# ---- D 被拒绝的审批也能重新提交
call("POST", "/api/tasks", {"id": "ap9", "title": "发布前审批", "steps": [
    {"n": 1, "agent": "muse", "do": "写文案"},
    {"n": 2, "agent": "muse", "do": "确认可以对外", "type": "approval"}]})
c = call("POST", "/api/tasks/ap9-s1/claim", {}, who="muse")[1]["claim_id"]
call("POST", "/api/tasks/ap9-s1/complete", {"result": "文案", "claim_id": c}, who="muse")
call("POST", "/api/tasks/ap9-s2/approve", {"approved": False, "note": "再改改"})
check("D1 前提：审批被拒绝后任务是 blocked", hub.task("ap9-s2")["status"] == "blocked")
s, j = call("POST", "/api/tasks/ap9-s2/retry", {"supplement": "不该写进审批"})
check("D2 审批任务没有“要求”可补充，带补充重试被拒（400）", s == 400 and hub.task("ap9-s2")["status"] == "blocked", f"{s} {j}")
s, _ = call("POST", "/api/tasks/ap9-s2/retry", {})
t = hub.task("ap9-s2")
check("D3 不带补充重试：审批重新回到用户手里（pending，负责人是 owner）", s == 200 and t["status"] == "pending" and t["assignee"] == "owner", str(t)[:200])

# ---- E 看板页面：任务页不再靠弹窗
html = open(os.path.join(HUB_DIR, "ui.html"), encoding="utf-8").read()
m = re.search(r"function taskPanel\(.*?\n}\n", html, re.S)
body = m.group(0) if m else ""
check("E1 找得到任务页的代码", len(body) > 500)
check("E2 任务页里没有 prompt( 和 confirm( 弹窗（有些浏览器会直接屏蔽，按钮就点不动）", "prompt(" not in body and "confirm(" not in body)
check("E3 卡住的任务有“补充后重做”和“原样重试”两个按钮，重试时带上补充信息",
      "补充后重做" in body and "原样重试" in body and re.search(r'post\("retry",\s*\{\s*supplement', body) is not None)
check("E4 任务页有一个一直摆在那儿的输入框，补充 / 反馈 / 新要求 / 拒绝原因都写这里", "<textarea" in body or 'h("textarea"' in body)
check("E5 审批任务（被拒绝后卡住）也有重试和取消按钮：这两个按钮不再只给干活任务",
      re.search(r'approval[^\n]*blocked|blocked[^\n]*approval', body) is not None and "重新交给我审批" in body)
check("E6 取消要点两次（页面里的二次确认，不是弹窗）", "确定取消" in body and "先不取消" in body)
check("E7 交给中枢内部执行的 agent（claude、deepseek）时，不给留言框，提示它看不到留言，改用补充后重做",
      "看不到留言" in body)
check("E8 “等前置”的任务会指出卡在哪一个上游，点一下就跳过去", "卡在上游" in body)


def balanced(js):
    """粗查括号配对（跳过字符串、模板字符串、正则、注释）。这台服务器上没有 JS 引擎，只能防低级手误。"""
    stack, i, n, prev = [], 0, len(js), ""
    pairs = {")": "(", "]": "[", "}": "{"}
    while i < n:
        ch = js[i]
        if ch in "\"'`":
            q, i = ch, i + 1
            while i < n and js[i] != q:
                i += 2 if js[i] == "\\" else 1
        elif js.startswith("//", i):
            i = js.find("\n", i)
            i = n if i < 0 else i
        elif js.startswith("/*", i):
            i = js.find("*/", i)
            i = n if i < 0 else i + 1
        elif ch == "/" and (prev == "" or prev in "(,=:;{!&|?[") and not js.startswith(("//", "/*"), i):
            i, cls = i + 1, False  # 正则字面量：一直读到没被转义、也不在 [...] 里的那个 /
            while i < n and (cls or js[i] != "/"):
                if js[i] == "\\":
                    i += 1
                elif js[i] == "[":
                    cls = True
                elif js[i] == "]":
                    cls = False
                i += 1
        elif ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack.pop() != pairs[ch]:
                return False
        if not ch.isspace():
            prev = ch
        i += 1
    return not stack


script = html[html.index("<script>") + 8:html.rindex("</script>")]
check("E9 整页脚本括号配对没有手误", balanced(script))
check("E10 整页除了“删附件”一处，不再有 prompt( / confirm( 弹窗：待办里的拒绝、驳回计划、取消项目都改成页面内填写 / 二次确认",
      script.count("prompt(") == 0 and script.count("confirm(") == 1 and "删掉这个附件" in script)
check("E11 取消项目也是点两次（页面里确认）", "确定取消项目" in script and "先不取消" in script)
check("E12 驳回计划的意见写在页面的框里，一起交给 Claude 重新出计划", "驳回意见" in script and "fbBox.value" in script)

hub.stop()
print(f"\nv1.5.3 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
