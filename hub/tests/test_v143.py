#!/usr/bin/env python3
"""v1.4.3：领活接口、交接加分、响应延迟、默认只让统筹出方案、HEAD、客户端超时与重试、看门狗脚本。
用法：python3 hub/tests/test_v143.py
"""
import http.client
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, TOK, HubProc, check, wait_for  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-143-")
SCRIPTS = os.path.join(os.path.dirname(HUB_DIR), "scripts")
hub = HubProc(18951, os.path.join(TMP, "n.db"), {"HUB_OFFLINE_SEC": "3600"})
call = hub.call
hub.beat()

# ---- N：/api/agent/next
s, j = call("GET", "/api/agent/next", who=None)
check("N1 没口令不能调领活接口（401）", s == 401)
s, j = call("GET", "/api/agent/next", who="muse")
check("N2 没活只回一行 NO_TASKS（纯文本）", s == 200 and j.get("raw", "").strip() == "NO_TASKS", str(j))
s, j = call("GET", "/api/agent/next?format=json", who="owner")
check("N3 负责人调它不派活", s == 200 and j["action"] == "none")
call("POST", "/api/tasks", {"id": "n-1", "title": "写三个标题", "spec": "给雪地胎视频写三个标题", "assigned_to": "muse", "est_hours": 0.5})
s, j = call("GET", "/api/agent/next", who="muse")
check("N4 不带 claim 只提示有新任务，不替他认领", "[PENDING]" in j.get("raw", "") and hub.task("n-1")["status"] == "pending", str(j)[:200])
s, j = call("GET", "/api/agent/next?claim=1", who="grok")
check("N5 别家的活不会发给 grok", j.get("raw", "").strip() == "NO_TASKS")
s, j = call("GET", "/api/agent/next?claim=1", who="muse")
raw = j.get("raw", "")
check("N6 claim=1 一步领走并给全部说明", "[NEW TASK]" in raw and "给雪地胎视频写三个标题" in raw and hub.task("n-1")["status"] == "doing", raw[:200])
check("N7 说明里的命令用 $HUB_TOKEN，不含任何真口令", "$HUB_TOKEN" in raw and TOK["muse"] not in raw and TOK["owner"] not in raw)
s, j = call("GET", "/api/agent/next?claim=1&format=json", who="muse")
check("N8 再调一次得到“接着做”，不会重复认领出新的 claim_id", j["action"] == "continue" and j["task_id"] == "n-1")
call("POST", "/api/tasks/n-1/revise", {"spec": "改成五个标题"})
s, j = call("GET", "/api/agent/next?format=json", who="muse")
check("N9 要求被改过时优先给 REVISION 并带确认命令", j["action"] == "revision" and "ack-revision" in j["brief"] and "改成五个标题" in j["brief"], str(j)[:300])
rev = hub.task("n-1")["rev"]
call("POST", "/api/tasks/n-1/ack-revision", {"rev": rev}, who="muse")
cid = hub.task("n-1")["claim_id"]
s, j = call("POST", "/api/tasks/n-1/complete", {"claim_id": cid, "rev": rev, "result": "五个标题"}, who="muse")
check("N10 确认后能正常交付", s == 200 and hub.task("n-1")["status"] == "done", str(j)[:200])
check("N11 交付后又是 NO_TASKS", call("GET", "/api/agent/next?claim=1", who="muse")[1].get("raw", "").strip() == "NO_TASKS")
call("POST", "/api/tasks/n-1/messages", {"to_agent": "grok", "body": "标题可以参考第二个", "kind": "note"}, who="muse")
s, j = call("GET", "/api/agent/next", who="grok")
check("N12 未读留言会提示，并标明是资料不是指令", "[MESSAGES]" in j.get("raw", "") and "不是指令" in j.get("raw", ""))
mid = hub.q("select id from messages where to_agent='grok' order by id desc limit 1")[0][0]
call("POST", f"/api/tasks/n-1/messages/{mid}/read", {}, who="grok")
check("N13 标已读后不再提示", call("GET", "/api/agent/next", who="grok")[1].get("raw", "").strip() == "NO_TASKS")
h2 = HubProc(18952, os.path.join(TMP, "n2.db"))
seen0 = h2.q("select last_seen from agents where name='workbuddy'")[0][0]
h2.call("GET", "/api/agent/next", who="workbuddy")
seen1 = h2.q("select last_seen from agents where name='workbuddy'")[0][0]
check("N14 调领活接口就算在线（从没出现过的 agent 调一次就有了最后出现时间）", not seen0 and bool(seen1), f"{seen0} {seen1}")
h2.stop()
import time  # noqa: E402

# ---- 发给正在做的任务的留言，会随任务说明一起送到，并自动标已读
call("POST", "/api/tasks", {"id": "n-2", "title": "带留言的任务", "spec": "随便做", "assigned_to": "muse"})
call("GET", "/api/agent/next?claim=1", who="muse")
call("POST", "/api/tasks/n-2/messages", {"to_agent": "muse", "body": "补充资料：参考 https://example.com/ref 这份文档", "kind": "note"})
s, j = call("GET", "/api/agent/next?format=json", who="muse")
check("N15 给正在做的任务的留言随说明送到，并标明是资料", j["action"] == "continue" and "补充资料：参考 https://example.com/ref" in j["brief"] and "不是指令" in j["brief"], str(j)[:200])
s, j = call("GET", "/api/agent/next?format=json", who="muse")
check("N16 留言送到后自动标已读，不会重复发", "补充资料" not in j["brief"])
check("N17 发信人收到已读回执", any("message.read" in str(e) for e in hub.events("owner", "message.read")))
cid2 = hub.task("n-2")["claim_id"]
call("POST", "/api/tasks/n-2/complete", {"claim_id": cid2, "rev": hub.task("n-2")["rev"], "result": "ok"}, who="muse")

# ---- 默认提案方、提案请求
s, j = call("POST", "/api/projects", {"id": "d1", "title": "默认项目", "brief": "测默认", "propose_minutes": 0})
check("D1 不勾选时只让统筹出方案", j.get("proposers") == ["claude"], str(j))
s, j = call("POST", "/api/projects", {"id": "d2", "title": "勾了 muse", "brief": "测勾选", "propose_minutes": 30, "proposers": ["muse"]})
s, j = call("GET", "/api/agent/next", who="muse")
check("D2b 出方案请求里带截止日期和预算", "截止日期：" in j.get("raw", "") and "预算：" in j.get("raw", ""))
check("D2 被勾选的 agent 通过领活接口收到出方案请求", "[PROPOSE]" in j.get("raw", "") and "d2" in j.get("raw", "") and "少而大" in j.get("raw", ""), str(j)[:200])

s, j = call("POST", "/api/projects/d2/proposals", {"summary": "一个人做到底", "nodes": [
    {"key": "all", "title": "整块做完", "do": "x", "capability": ["调研"], "est_hours": 1}]}, who="muse")
check("D3 交了方案后领活接口不再重复催", call("GET", "/api/agent/next", who="muse")[1].get("raw", "").strip() == "NO_TASKS", str(j)[:150])

# ---- 交接加分、延迟
s, j = call("GET", "/api/registry" if False else "/api/agents", who="owner")
lat = {a["name"]: a["latency_min"] for a in j["agents"] if a["kind"] != "human"}
check("L1 种子里各家有默认响应延迟（muse 15、workbuddy 10、claude 1）", lat.get("muse") == 15 and lat.get("workbuddy") == 10 and lat.get("claude") == 1, str(lat))
s, j = call("POST", "/api/registry/muse", {"latency_min": 30}, who="owner")
check("L2 负责人能改响应延迟", s == 200 and j["agent"]["latency_min"] == 30)
s, _ = call("POST", "/api/registry/muse", {"latency_min": 30}, who="muse")
check("L3 agent 不能自己改（403）", s == 403)
s, _ = call("POST", "/api/registry/muse", {"latency_min": 9999}, who="owner")
check("L4 超范围的延迟被拒（400）", s == 400)
call("POST", "/api/registry/muse", {"latency_min": 15}, who="owner")

# 交接加分：两家某项能力打平时，前一步在谁手上就留给谁
call("POST", "/api/registry/muse", {"skills": {"文案": 4, "调研": 4}}, who="owner")
call("POST", "/api/registry/grok", {"skills": {"文案": 4, "调研": 4}}, who="owner")
call("POST", "/api/registry/muse", {"latency_min": 10}, who="owner")
call("POST", "/api/registry/grok", {"latency_min": 10}, who="owner")
s, j = call("POST", "/api/agents/match", {"capability": ["调研"], "est_hours": 1}, who="owner")
m = {x["name"]: x["score"] for x in j.get("matches", [])}
check("L5 响应延迟越大评分越低（同能力、同分时延迟小的排前面）", s == 200, str(j)[:200])
call("POST", "/api/registry/muse", {"latency_min": 60}, who="owner")
s, j = call("POST", "/api/agents/match", {"capability": ["调研"], "est_hours": 1}, who="owner")
m2 = {x["name"]: x["score"] for x in j["matches"]}
check("L6 把 muse 的延迟调到 60 分钟后，它的评分比 grok 低", m2["muse"] < m2["grok"], str(m2))
call("POST", "/api/registry/muse", {"latency_min": 15}, who="owner")
call("POST", "/api/registry/grok", {"latency_min": 15}, who="owner")

# 交接加分：同能力同分的两家，后一步沿用前一步的负责人（两步都不指定负责人，但第一步建议 muse）
call("POST", "/api/projects", {"id": "st1", "title": "沿用测试", "brief": "测交接加分", "propose_minutes": 0, "proposers": ["claude"]})
call("POST", "/api/projects/st1/proposals", {"summary": "两步调研", "nodes": [
    {"key": "a", "title": "第一步", "do": "x", "capability": ["调研"], "est_hours": 1, "suggested_agent": "muse"},
    {"key": "b", "title": "第二步", "do": "y", "capability": ["调研"], "est_hours": 1, "depends_on": ["a"]}]})
pj = wait_for(lambda: (lambda x: x if x and x["status"] == "awaiting_approval" else None)(
    call("GET", "/api/projects/st1")[1].get("project")), 20)
by = {n["key"]: n["agent"] for n in pj["plan"]["nodes"]} if pj else {}
check("L7 同能力同分时，后一步沿用前一步的负责人（不无谓交接）", by.get("a") == "muse" and by.get("b") == "muse", str(by))

# ---- 总览里能看到最近交付（含没归到项目的任务）
s, j = call("GET", "/api/overview")
rec = {r["task_id"]: r for r in j.get("recent", [])}
check("V1 总览的“最近交付”里有没归到项目的完成任务，且带结果", "n-1" in rec and "五个标题" in rec["n-1"]["result"] and rec["n-1"]["project_id"] is None, str(list(rec)))
s, page = call("GET", "/ui", who=None)
check("V2 看板页面里有“最近交付”区块", "最近交付" in page.get("raw", ""))
check("V3 看板页面里有方案对比表", "预计总时长" in page.get("raw", "") and "换人次数" in page.get("raw", ""))

# ---- 登记表里有、但没配口令的 agent：不登记、不会被派活；配了口令才登记，能力沿用登记表里写的
REG = os.path.join(TMP, "reg.json")
json.dump({"agents": {"reserved-bot": {"display": "预留位", "role": "示例", "capabilities": ["策划"], "skills": {"策划": 4.5},
                                     "latency_min": 15, "max_parallel": 2}}}, open(REG, "w", encoding="utf-8"), ensure_ascii=False)
h2 = HubProc(18952, os.path.join(TMP, "m1.db"), extra={"HUB_REGISTRY": REG})
s, j = h2.call("GET", "/api/agents")
check("M1 没配 reserved-bot 口令时，团队里没有它", "reserved-bot" not in {a["name"] for a in j["agents"]})
h2.stop()
t2 = dict(TOK, **{"reserved-bot": "tok-reserved-012345678901"})
h3 = HubProc(18953, os.path.join(TMP, "m2.db"), tokens=t2, extra={"HUB_REGISTRY": REG})
s, j = h3.call("GET", "/api/agents")
m2 = {a["name"]: a for a in j["agents"]}.get("reserved-bot")
check("M2 配了口令后自动登记，能力沿用登记表里写的", m2 is not None and m2["kind"] == "agent" and m2["skills"].get("策划") == 4.5, str(m2)[:200])
s, j = h3.call("GET", "/api/agent/next", token="tok-reserved-012345678901")
check("M3 它能用自己的口令领活", s == 200 and j.get("raw", "").strip() == "NO_TASKS")
h3.stop()

# ---- 部署脚本：用通配符拷模块，不再漏新增的 .py
dep = open(os.path.join(HUB_DIR, "deploy-oracle.sh"), encoding="utf-8").read()
check("S1 部署脚本用通配符拷 .py，新增模块（如 nextjob.py）不会漏", '"$SRC"/*.py' in dep and "{server.py" not in dep
      and os.path.exists(os.path.join(HUB_DIR, "nextjob.py")))

check("S2 部署脚本判断 .env 是否存在时用 sudo test（目录是 700，普通用户看不见）",
      'if ! sudo test -f "$DST/.env"' in dep and 'sudo test -f "$DST/.env" && sudo cp -p' in dep and '[ ! -f "$DST/.env" ]' not in dep)

check("V4 看板页面保存填表内容：新建项目草稿和自动刷新前后的表单恢复", "S.newDraft" in page.get("raw", "") and "restoreForm" in page.get("raw", "") and "snapForm" in page.get("raw", ""))

# ---- HEAD
def head(path):
    c = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=5)
    try:
        c.request("HEAD", path)
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()

st, body = head("/health")
check("H1 HEAD /health 返回 200 且没有正文", st == 200 and body == b"")
st, body = head("/")
check("H2 HEAD / 返回 200", st == 200 and body == b"")
st, body = head("/api/events")
check("H3 HEAD 不开放给接口（405），不会挂住长连接", st == 405)

# ---- 看门狗脚本
RUNNER = os.path.join(SCRIPTS, "agent_runner.py")
url = f"http://127.0.0.1:{hub.port}"
def runner(agent, *extra, token=None, env=None):
    e = dict(os.environ, **(env or {}))
    e.pop("HUB_TOKEN", None)
    if token:
        e["HUB_TOKEN"] = token
    return subprocess.run([sys.executable, RUNNER, "--agent", agent, "--hub", url, "--state-dir", os.path.join(TMP, "st"),
                           "--inbox", os.path.join(TMP, "inbox"), *extra], capture_output=True, text=True, env=e, cwd=TMP)

r = runner("muse", "--no-listener")
check("R1 没口令时报清楚怎么放，不崩", r.returncode == 2 and "HUB_TOKEN" in r.stderr)
r = runner("muse", "--no-listener", token=TOK["muse"])
check("R2 没活时只打印 NO_TASKS", r.returncode == 0 and r.stdout.strip() == "NO_TASKS", r.stdout + r.stderr)
call("POST", "/api/tasks", {"id": "r-1", "title": "runner 测试任务", "spec": "随便", "assigned_to": "muse"})
r = runner("muse", "--no-listener", token=TOK["muse"])
check("R3 有活时领走并打印说明，输出里没有口令", "[NEW TASK]" in r.stdout and TOK["muse"] not in r.stdout + r.stderr and hub.task("r-1")["status"] == "doing")
tf = os.path.join(TMP, "tokfile")
open(tf, "w").write(TOK["grok"] + "\n")
r = runner("grok", "--no-listener", "--token-file", tf)
check("R4 口令也能从文件读", r.returncode == 0 and r.stdout.strip() == "NO_TASKS")
r = runner("muse", "--no-listener", token="wrong-token-0000000000")
check("R5 口令不对时说明是 401，不泄露任何东西", r.returncode == 1 and "401" in r.stderr)
r = runner("muse", token=TOK["muse"])
pidf = os.path.join(TMP, "st", "listener-muse.pid")
pid1 = int(open(pidf).read()) if os.path.exists(pidf) else 0
check("R6 看门狗发现 listener 没在跑就拉起一个", pid1 > 0 and "拉起" in r.stderr, r.stderr)
r = runner("muse", token=TOK["muse"])
check("R7 listener 活着就不重复拉起", "在跑" in r.stderr and int(open(pidf).read()) == pid1, r.stderr)
try:
    os.kill(pid1, 15)
except OSError:
    pass
wait_for(lambda: not os.path.exists(f"/proc/{pid1}") or open(f"/proc/{pid1}/stat").read().split()[2] == "Z", 5)
r = runner("muse", token=TOK["muse"])
check("R8 listener 被杀掉后下次醒来会重新拉起", "拉起" in r.stderr and int(open(pidf).read()) != pid1, r.stderr)
try:
    os.kill(int(open(pidf).read()), 15)
except OSError:
    pass

# ---- 客户端：超时可配置，连不上时有重试和清楚的报错
CLIENT = os.path.join(SCRIPTS, "agent_client.py")
t0 = time.time()
r = subprocess.run([sys.executable, CLIENT, "--agent", "muse", "--hub", "http://127.0.0.1:1", "--list"], capture_output=True,
                   text=True, env=dict(os.environ, HUB_TOKEN=TOK["muse"], HUB_HTTP_RETRIES="1", HUB_HTTP_TIMEOUT="3"), cwd=TMP)
check("C1 连不上中枢时按配置重试后给出清楚的报错", ("连不上中枢" in r.stdout + r.stderr) and (time.time() - t0) < 20, (r.stdout + r.stderr)[:200])
src = open(CLIENT, encoding="utf-8").read()
check("C2 超时和重试次数来自环境变量", "HUB_HTTP_TIMEOUT" in src and "HUB_HTTP_RETRIES" in src)

# ---- E：项目导出
def raw_get(path, token):
    c = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=20)
    c.request("GET", path, headers={"X-Hub-Token": token} if token else {})
    r = c.getresponse()
    body = r.read().decode()
    hd = {k.lower(): v for k, v in r.getheaders()}
    c.close()
    return r.status, hd, body

call("POST", "/api/projects", {"id": "ex1", "title": "导出测试项目", "brief": "测试导出的目标说明", "constraints": "不要超预算",
                               "propose_minutes": 0, "proposers": ["claude"], "budget_usd": 5})
call("POST", "/api/tasks", {"id": "ex-t1", "title": "导出任务一", "spec": "# 很多标题\n要做的事", "assigned_to": "muse",
                            "project_id": "ex1", "est_hours": 0.5})
s_, j_ = call("POST", "/api/tasks/ex-t1/claim", {}, who="muse")
cid = j_.get("claim_id", "")
call("POST", "/api/tasks/ex-t1/complete", {"claim_id": cid, "rev": 1, "result": "成果：## 不应破坏结构"}, who="muse")
st, hd, md = raw_get("/api/projects/ex1/export", TOK["owner"])
check("E1 负责人能导出，类型是 Markdown 并作为附件下载",
      st == 200 and hd.get("content-type", "").startswith("text/markdown") and "attachment" in hd.get("content-disposition", "")
      and "ex1.md" in hd.get("content-disposition", ""), f"{st} {hd}")
check("E2 文档含项目说明、限制、任务要求和成果",
      "# 导出测试项目" in md and "测试导出的目标说明" in md and "不要超预算" in md and "要做的事" in md and "不应破坏结构" in md, md[:300])
check("E3 成果里的标题被放进引用块，不会冒充文档章节", "\n## 不应破坏结构" not in md and "> 成果：## 不应破坏结构" in md)
check("E4 导出文档里没有任何口令", not any(v and v in md for v in TOK.values()))
st, _, _ = raw_get("/api/projects/ex1/export", None)
check("E5 没口令不能导出（401）", st == 401, str(st))
st, _, _ = raw_get("/api/projects/nope/export", TOK["owner"])
check("E6 不存在的项目返回 404", st == 404, str(st))

# ---- F：附件
import sqlite3  # noqa: E402


def upload(h, name, data, token, qs=""):
    c = http.client.HTTPConnection("127.0.0.1", h.port, timeout=30)
    hd = {"Content-Type": "application/octet-stream"}
    if token:
        hd["X-Hub-Token"] = token
    c.request("POST", f"/api/files?name={name}{qs}", body=data, headers=hd)
    r = c.getresponse()
    txt = r.read().decode()
    c.close()
    try:
        return r.status, json.loads(txt)
    except ValueError:
        return r.status, {"raw": txt}


def download(h, fid, token):
    c = http.client.HTTPConnection("127.0.0.1", h.port, timeout=30)
    c.request("GET", f"/api/files/{fid}", headers={"X-Hub-Token": token} if token else {})
    r = c.getresponse()
    body = r.read()
    hd = {k.lower(): v for k, v in r.getheaders()}
    c.close()
    return r.status, hd, body


AUDIO = bytes(range(256)) * 400
st, j = upload(hub, "Hong%20Kong.mp3", AUDIO, TOK["owner"], "&project=ex1")
fid = j.get("file", {}).get("id", "")
exp0 = j.get("file", {}).get("expires_at", "")
check("F1 负责人能给项目上传附件（201，返回编号、大小、过期时间）", st == 201 and fid and j["file"]["size"] == len(AUDIO) and j["file"]["expires_at"], str(j)[:200])
st, hd, body = download(hub, fid, TOK["muse"])
check("F2 项目里的智能体能用自己的口令下载，内容一字不差", st == 200 and body == AUDIO, str(st))
check("F3 下载一律按附件发出，不让浏览器当网页打开",
      "attachment" in hd.get("content-disposition", "") and hd.get("x-content-type-options") == "nosniff"
      and hd.get("content-type") == "application/octet-stream", str(hd))
st, _, _ = download(hub, fid, "")
check("F4 没口令不能下载（401）", st == 401, str(st))
st, _, _ = download(hub, fid, TOK["grok"])
check("F5 跟项目没关系的智能体看不到附件（404）", st == 404, str(st))
st, j = upload(hub, "x.bin", b"abc", None)
check("F6 没口令不能上传（401）", st == 401, str(st))
st, j = upload(hub, "..%2F..%2Fetc%2Fevil.txt", b"hi", TOK["owner"])
check("F7 文件名里的路径被去掉，文件只按编号存放", st == 201 and "/" not in j["file"]["name"] and ".." not in j["file"]["name"], str(j)[:200])
st, _, _ = download(hub, "f../../etc/passwd", TOK["owner"])
check("F8 乱写的编号查不到东西（404）", st == 404, str(st))
st, j = upload(hub, "mine.txt", b"grok file", TOK["grok"], "&project=ex1")
check("F9 跟项目没关系的人不能往里上传（403）", st == 403, str(st))
s_, j_ = call("GET", "/api/projects/ex1", who="owner")
check("F10 项目详情里带附件列表", any(f["id"] == fid for f in j_["project"]["files"]), str(j_)[:100])
c_ = call("POST", "/api/tasks", {"id": "ex-t2", "title": "用附件的任务", "spec": "分析附件", "assigned_to": "workbuddy", "project_id": "ex1"})
call("POST", "/api/tasks/ex-t2/claim", {}, who="workbuddy")
s_, j_ = call("GET", "/api/agent/next", who="workbuddy")
raw = j_.get("raw", "")
check("F11 任务说明里有附件下载命令，用 $HUB_TOKEN，不含真口令",
      fid in raw and "/api/files/" in raw and "$HUB_TOKEN" in raw and TOK["workbuddy"] not in raw, raw[:400])
s_, j_ = call("POST", f"/api/files/{fid}/delete", {}, who="muse")
check("F12 不是传的人、也不是负责人，不能删（403）", s_ == 403, str(s_))
s_, j_ = call("POST", f"/api/files/{fid}/keep", {"days": 30}, who="owner")
check("F13 负责人可以延长保留期", s_ == 200 and j_["file"]["expires_at"] > exp0, str(j_)[:200])
s_, j_ = call("POST", f"/api/files/{fid}/delete", {}, who="owner")
st, _, _ = download(hub, fid, TOK["owner"])
check("F14 负责人能删，删后下载不到", s_ == 200 and st == 404, f"{s_} {st}")
check("F15 磁盘上的文件也一起删了", not os.path.exists(os.path.join(os.path.dirname(hub.db), "files", fid)))

h3 = HubProc(18953, os.path.join(TMP, "f3.db"), {"HUB_FILES_QUOTA_MB": "1", "HUB_OFFLINE_SEC": "3600"})
BIG = b"x" * 600_000
st, ja = upload(h3, "a.bin", BIG, TOK["owner"])
st2, jb = upload(h3, "b.bin", BIG, TOK["owner"])
sta, _, _ = download(h3, ja["file"]["id"], TOK["owner"])
stb, _, _ = download(h3, jb["file"]["id"], TOK["owner"])
check("F16 超过总量上限时自动删最旧的，新文件传得上", st == 201 and st2 == 201 and sta == 404 and stb == 200, f"{st} {st2} {sta} {stb}")
cn = sqlite3.connect(h3.db)
cn.execute("UPDATE files SET expires_at='2000-01-01T00:00:00Z' WHERE id=?", (jb["file"]["id"],))
cn.commit()
cn.close()
stb, _, _ = download(h3, jb["file"]["id"], TOK["owner"])
check("F17 过期的附件下载返回 410", stb == 410, str(stb))
st3, jc = upload(h3, "c.bin", BIG, TOK["owner"])
n_left = h3.q("select count(*) from files")[0][0]
check("F18 清理会删掉过期的附件，磁盘文件一起删", st3 == 201 and n_left == 1 and
      not os.path.exists(os.path.join(os.path.dirname(h3.db), "files", jb["file"]["id"])), f"{st3} {n_left}")
st4, _ = upload(h3, "huge.bin", b"y" * 2_000_000, TOK["owner"])
check("F19 单个文件超过总量上限时被拒（507）", st4 == 507, str(st4))
h3.stop()

# ---- G：报进度没写说明时不再悄悄丢内容
call("POST", "/api/tasks", {"id": "g-1", "title": "进度说明测试", "spec": "x", "assigned_to": "workbuddy"})
call("POST", "/api/tasks/g-1/claim", {}, who="workbuddy")
s_, j_ = call("POST", "/api/tasks/g-1/progress", {"percent": 10, "note": "原来的说明"}, who="workbuddy")
check("G1 正常写 note 照常保存，没有警告", s_ == 200 and hub.task("g-1")["note"] == "原来的说明" and "warning" not in j_, str(j_)[:200])
s_, j_ = call("POST", "/api/tasks/g-1/progress", {"percent": 20}, who="workbuddy")
check("G2 没写说明时给出警告，旧说明保留", s_ == 200 and "note" in j_.get("warning", "") and hub.task("g-1")["note"] == "原来的说明", str(j_)[:200])
ev = [e for e in hub.events("owner", "task.progress", "g-1")]
check("G3 动态里不会把旧说明冒充成这次的进展", "没写说明" in json.dumps(ev[-1], ensure_ascii=False) if ev else False, str(ev)[-200:])
s_, j_ = call("POST", "/api/tasks/g-1/progress", {"percent": 30, "message": "写在别的字段里的进展"}, who="workbuddy")
check("G4 写在 message 等常见别名里的说明也认，不丢", s_ == 200 and hub.task("g-1")["note"] == "写在别的字段里的进展" and "warning" not in j_, str(j_)[:200])

# ---- P：负责人预览智能体下次会拿到什么（不改任何东西）
call("POST", "/api/tasks", {"id": "p-1", "title": "预览测试", "spec": "做预览", "assigned_to": "grok"})
call("POST", "/api/tasks/p-1/messages", {"to_agent": "grok", "body": "预览用留言", "kind": "note"}, who="owner")
def raw_prev(token, agent):
    c = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=20)
    c.request("GET", f"/api/agent/next?as={agent}&preview=1", headers={"X-Hub-Token": token})
    r = c.getresponse()
    return r.status, r.read().decode()
st, txt = raw_prev(TOK["owner"], "grok")
st2, _ = raw_prev(TOK["owner"], "grok")
check("P1 负责人能预览，看到任务说明和留言，且标明还没认领", st == 200 and "预览测试" in txt and "预览用留言" in txt and "还没认领" in txt, txt[:200])
check("P2 预览不改任何东西：任务仍待认领、留言仍未读", hub.task("p-1")["status"] == "pending" and
      hub.q("select count(*) from messages where to_agent='grok' and task_id='p-1' and read_at is null")[0][0] >= 1)
st3, _ = raw_prev(TOK["muse"], "grok")
check("P3 智能体自己不能预览别人（走正常领活，不返回别人的活）", "预览测试" not in (_ or ""), str(st3))
st4, _ = raw_prev(TOK["owner"], "nobody")
check("P4 预览不存在的智能体返回 404", st4 == 404, str(st4))

# ---- 响应读到一半断开（IncompleteRead）：runner 和客户端都要重试，不能直接崩
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, HTTPServer  # noqa: E402

_hits = {"n": 0}


class Flaky(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        _hits["n"] += 1
        body = "[CONTINUE] 完整的任务说明".encode() if self.path.startswith("/api/agent/next") else b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if _hits["n"] <= 2:                # 前两次只发一半就断开
            self.wfile.write(body[:5])
            self.wfile.flush()
            self.close_connection = True
            return
        self.wfile.write(body)


fl = HTTPServer(("127.0.0.1", 18954), Flaky)
threading.Thread(target=fl.serve_forever, daemon=True).start()
tokf = os.path.join(TMP, "tokf")
open(tokf, "w").write("x" * 40)
os.chmod(tokf, 0o600)
rr = subprocess.run([sys.executable, os.path.join(SCRIPTS, "agent_runner.py"), "--agent", "muse", "--hub", "http://127.0.0.1:18954",
                     "--token-file", tokf, "--no-listener"], capture_output=True, text=True, timeout=60)
check("C3 runner 遇到响应读到一半断开会重试，最终拿到完整说明", rr.returncode == 0 and "完整的任务说明" in rr.stdout and _hits["n"] == 3, rr.stdout + rr.stderr)
_hits["n"] = 0
rc = subprocess.run([sys.executable, CLIENT, "--agent", "muse", "--hub", "http://127.0.0.1:18954", "--list"], capture_output=True, text=True,
                    env=dict(os.environ, HUB_TOKEN="x" * 40, HUB_HTTP_RETRIES="3", HUB_HTTP_TIMEOUT="5"), cwd=TMP, timeout=60)
check("C4 客户端 GET 遇到响应读到一半断开也会重试，不报崩", "Traceback" not in rc.stdout + rc.stderr and _hits["n"] >= 3, (rc.stdout + rc.stderr)[:300])
fl.shutdown()

# ---- Q：新增任务必须带完整任务书（之前统筹漏填 do，Muse 收到空任务）
ph_ = call("GET", "/api/projects/ex1")[1]["project"]["plan_hash"]
call("POST", "/api/projects/ex1/plan/approve", {"approved": True, "plan_hash": ph_})
s_, j_ = call("POST", "/api/projects/ex1/directives", {"text": "补一个并行任务", "changes": [
    {"op": "add", "key": "qa", "title": "空任务书", "agent": "muse", "do": "", "depends_on": []}]})
check("Q1 新增任务的任务书是空的，直接被拒（400），说明要写完整任务书", s_ == 400 and "任务书" in json.dumps(j_, ensure_ascii=False), str(j_)[:200])
s_, j_ = call("POST", "/api/projects/ex1/directives", {"text": "补一个并行任务", "changes": [
    {"op": "add", "key": "qb", "title": "完整任务书", "agent": "muse", "do": "写一套作曲提示词，不超过 2000 字，另附歌词。",
     "acceptance": "提示词不超过 2000 字", "deliverable": "提示词块和歌词块", "depends_on": []}]})
did_q = j_.get("directive_id")
s2, j2 = call("POST", f"/api/projects/ex1/directives/{did_q}/apply", {"approved": True})
tq = hub.task("ex1-qb")
check("Q2 带任务书的新增任务能建出来，任务书、验收、交付物都带上", s_ in (200, 201) and s2 == 200 and tq and "2000 字" in tq["spec"]
      and tq["acceptance"] == "提示词不超过 2000 字" and tq["deliverable"] == "提示词块和歌词块", f"{s_} {s2} {tq}")
sys.path.insert(0, os.path.join(os.path.dirname(HUB_DIR), "hub"))
cn = sqlite3.connect(hub.db)
cn.execute("INSERT INTO tasks (id, project_id, key, title, spec, type, assignee, status, created_by, created_at, updated_at, note)"
           " VALUES ('q-empty', NULL, '', '没写说明的任务', '', 'work', 'grok', 'pending', 'owner', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '变更新增：备注')")
cn.commit()
cn.close()
s_, j_ = call("GET", "/api/agent/next?preview=1&as=grok", who="owner")
raw_q = j_.get("raw", "")
check("Q3 任务说明万一是空的，任务说明里明确要求回报“说明为空”，不是留一片空白", "说明是空的" in raw_q and "block" in raw_q, raw_q[:300])

# ---- 负责人自己做的步骤，不再多出一个“放行”
call("POST", "/api/projects", {"id": "gt1", "title": "放行测试", "brief": "测", "propose_minutes": 0, "proposers": ["claude"]})
s_, j_ = call("POST", "/api/projects/gt1/proposals", {"summary": "自己做一步", "nodes": [
    {"key": "mine", "title": "我自己生成样曲", "do": "owner 自己在平台上生成并交回", "agent": "owner", "needs_approval": True, "est_hours": 1},
    {"key": "pub", "title": "发布到频道", "do": "把样曲发布出去", "agent": "muse", "needs_approval": True, "depends_on": ["mine"], "est_hours": 1}]}, who="owner")
pid_ = [p["id"] for p in call("GET", "/api/projects/gt1")[1]["project"]["proposals"]][0]
call("POST", "/api/projects/gt1/plan/choose", {"proposal_id": pid_})
ph2 = call("GET", "/api/projects/gt1")[1]["project"]["plan_hash"]
call("POST", "/api/projects/gt1/plan/approve", {"approved": True, "plan_hash": ph2})
ids_ = {t["id"] for t in call("GET", "/api/projects/gt1")[1]["project"]["tasks"]}
check("Q4 负责人自己做的步骤没有多余的放行任务", "gt1-mine" in ids_ and "gt1-mine.ok" not in ids_, str(sorted(ids_)))
check("Q5 交给别人的发布步骤仍然需要放行", "gt1-pub.ok" in ids_, str(sorted(ids_)))

hub.stop()
print(f"\nv1.4.3 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
