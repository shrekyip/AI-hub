#!/usr/bin/env python3
"""v1.5.4：看板上两个看不到/点不动的问题。
1) 总览“等你处理”里卡住的【独立任务】（不属于任何项目）以前一个按钮都没有：现在有“去处理”，打开单独的任务页 #/t/任务号；
2) agent 交活只写摘要、原文留在自己电脑上（比如 某个云端 agent 的 hidden_files），用户看不到也下载不了：
   - 领活说明（/api/agent/next 和 agent_client 的说明）明确要“全文”，并给出把文件传到任务上的命令；
   - agent_client --complete 新增 --attach，--outputs 里的本地文件也会自动上传；
   - 干活的人传到自己任务上的文件按成果保留 30 天（不是临时资料的 7 天）；
   - 下一步的说明里带上上游交上来的文件；
   - 成果页列出交上来的文件可下载；只有摘要、写着本地路径时提示，并能一键让它交全文。
不需要口令和外网。用法：python3 hub/tests/test_v154.py
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, TOK, HubProc, check  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v154-")
CLIENT = os.path.join(os.path.dirname(HUB_DIR), "scripts", "agent_client.py")
hub = HubProc(18981, os.path.join(TMP, "a.db"))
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


def upload(tid, name, data, who):
    return call("POST", f"/api/files?task={tid}&name={name}", raw=data, who=who)


def days_left(iso_s):
    return (datetime.fromisoformat(iso_s.replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds() / 86400


html = open(os.path.join(HUB_DIR, "ui.html"), encoding="utf-8").read()
script = html[html.index("<script>") + 8:html.rindex("</script>")]

# ---- A 卡住的独立任务在“等你处理”里，并且看板能处理它
call("POST", "/api/tasks", {"id": "nas1", "title": "NAS 工作盘已上线，请开始用它", "assigned_to": "muse", "spec": "读 /nas 里的说明"})
call("POST", "/api/tasks/nas1/claim", {}, who="muse")
call("POST", "/api/tasks/nas1/block", {"note": "没有网盘账号，401"}, who="muse")
todo = call("GET", "/api/overview")[1]["todo"]
row = [x for x in todo if x.get("task_id") == "nas1"]
check("A1 前提：卡住的独立任务出现在“等你处理”，没有项目号", len(row) == 1 and row[0]["kind"] == "blocked" and not row[0]["project_id"], str(row))
check("A2 等你处理里没有项目的任务也有按钮：去单独的任务页 #/t/任务号",
      '"#/t/" + encodeURIComponent(t.task_id)' in script and '"去处理"' in script)
check("A3 任务页复用项目看板的任务详情（补充后重做、原样重试、改派、取消都在）",
      "function vTask()" in script and "taskPanel({tasks: [t]}, t)" in script and 'r.page === "t" ? vTask()' in script)
check("A4 任务页会读取任务；正在填字时不被自动刷新冲掉",
      '(r.page === "r" || r.page === "t") && r.id' in script and '["r", "t", "h"].includes(route().page)' in script)
s, _ = call("POST", "/api/tasks/nas1/retry", {"supplement": "账号已放进 Muse 的密码库，名字叫 nas"})
check("A5 在任务页上能做的“补充后重做”对独立任务有效", s == 200 and hub.task("nas1")["status"] == "pending")
call("POST", "/api/tasks/nas1/claim", {}, who="muse")
call("POST", "/api/tasks/nas1/block", {"note": "还是 401"}, who="muse")
s, _ = call("POST", "/api/tasks/nas1/cancel", {})
check("A6 独立任务也能取消，取消后不再出现在等你处理",
      s == 200 and not [x for x in call("GET", "/api/overview")[1]["todo"] if x.get("task_id") == "nas1"])

# ---- B 领活说明要求全文，并教怎么上传文件
call("POST", "/api/tasks", {"id": "vp", "title": "视频", "steps": [{"n": 1, "agent": "muse", "do": "写 20 镜分镜"},
                                                           {"n": 2, "agent": "grok", "do": "照分镜剪"}]})
s, nj = call("GET", "/api/agent/next?claim=1&format=json", who="muse")
b = nj.get("brief", "")
check("B1 /api/agent/next 的交付说明要全文，不要只写摘要或路径", "全文" in b and "不要只写摘要" in b, b[-800:])
check("B2 说明里有把文件传到这个任务的命令（不含口令，用环境变量）",
      "/api/files?task=vp-s1" in b and "--data-binary @" in b and "$HUB_TOKEN" in b and TOK["muse"] not in b, b[-600:])

# ---- C 干活的人传到自己任务上的文件：按成果多留些日子；别人传的仍是 7 天
s, j = upload("vp-s1", "final.md", "# 分镜定稿\n第 1 镜……".encode(), "muse")
check("C1 干活的人能把文件传到自己的任务上", s == 201 and j["file"]["task_id"] == "vp-s1", f"{s} {j}")
check("C2 成果文件保留约 30 天", 29 < days_left(j["file"]["expires_at"]) <= 30.1, j["file"]["expires_at"])
s, j2 = upload("vp-s1", "ref.png", b"\x89PNG....", "owner")
check("C3 用户给任务传的资料还是 7 天", s == 201 and 6 < days_left(j2["file"]["expires_at"]) <= 7.1, j2["file"]["expires_at"])

# ---- D 下游说明里能拿到上游交上来的文件
call("POST", "/api/tasks/vp-s1/complete", {"result": "分镜全文见附件 final.md"}, who="muse")
s, gj = call("GET", "/api/agent/next?claim=1&format=json", who="grok")
gb = gj.get("brief", "")
check("D1 下一步（grok）的说明里有上游交上来的 final.md 下载命令", "final.md" in gb and "/api/files/f" in gb, gb[-700:])

# ---- E agent_client --attach 和 --outputs 里的本地文件自动上传
call("POST", "/api/tasks", {"id": "wb1", "title": "写口播稿", "assigned_to": "workbuddy", "spec": "写口播稿"})
cli("workbuddy", "--claim", "wb1")
os.makedirs(os.path.join(TMP, "out"), exist_ok=True)
fa, fb = os.path.join(TMP, "out", "口播稿.md"), os.path.join(TMP, "out", "cover.txt")
open(fa, "w", encoding="utf-8").write("# 口播稿全文\n大家好……")
open(fb, "w", encoding="utf-8").write("封面文案")
res = os.path.join(TMP, "out", "result.md")
open(res, "w", encoding="utf-8").write("# 口播稿全文\n大家好……")
rc, j = cli("workbuddy", "--complete", "wb1", "--result-file", res, "--attach", fa, "--outputs", fb + ",https://example.com/x")
t = hub.task("wb1")
names = sorted(f["name"] for f in call("GET", "/api/files?task=wb1")[1]["files"] if f["task_id"] == "wb1")
check("E1 --attach 的文件和 --outputs 里存在的本地文件都传到了任务上，然后交付成功",
      rc == 0 and t["status"] == "done" and names == ["cover.txt", "口播稿.md"], f"{rc} {j} {names}")
check("E2 产出列表里记着“中枢附件：文件名”，链接原样保留",
      "中枢附件：口播稿.md" in t["output_files"] and "https://example.com/x" in t["output_files"], str(t["output_files"]))
call("POST", "/api/tasks", {"id": "wb2", "title": "再写一份", "assigned_to": "workbuddy", "spec": "x"})
cli("workbuddy", "--claim", "wb2")
rc, j = cli("workbuddy", "--complete", "wb2", "--result", "好了", "--attach", os.path.join(TMP, "nope.md"))
check("E3 --attach 的文件不存在：不交付，报错说清楚", rc != 0 and hub.task("wb2")["status"] == "doing" and "不存在" in json.dumps(j, ensure_ascii=False), str(j))
check("E4 agent_client 写给 agent 的说明里也要全文、教 --attach",
      "--attach" in open(CLIENT, encoding="utf-8").read() and "【全文】" in open(CLIENT, encoding="utf-8").read())

# ---- F 成果页：附件可下载；只有摘要 + 本地路径时提示并能一键要全文
check("F1 成果页列出交上来的文件，带下载", "function resFiles(t)" in script and "交上来的文件" in script and "resFiles(t)," in script)
check("F2 成果页读取这个任务的附件", '"/api/files?task=" + encodeURIComponent(r.id)' in script)
check("F3 识别本地路径（~/、/home/、hidden_files、C:\\）并提示原文没交上来",
      "const LOCAL_PATH" in script and "hidden_files" in script and "原文没交上来" in script)
check("F4 一键让它交全文：打回返工（reopen）并写清要求", "把全文交上来" in script and "reopen: true" in script)
call("POST", "/api/tasks", {"id": "mb1", "title": "定稿整套视频方案", "assigned_to": "muse", "spec": "定稿"})
call("POST", "/api/tasks/mb1/claim", {}, who="muse")
call("POST", "/api/tasks/mb1/complete", {"result": "第3版定稿已更新。定稿文件：~/workspace/goals/agent-hub-demo/hidden_files/x.md"}, who="muse")
s, _ = call("POST", "/api/tasks/mb1/revise", {"reason": "请把这一步的成果原文交上来：把全文放进成果正文里", "reopen": True})
t = hub.task("mb1")
check("F5 这个“一键要全文”的接口调用有效：任务重新打开、版本 +1，要求里写着要全文",
      s == 200 and t["status"] in ("pending", "doing") and t["rev"] == 2 and "原文交上来" in t["spec"], f"{s} {str(t)[:300]}")

hub.stop()
print(f"\nv1.5.4 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
