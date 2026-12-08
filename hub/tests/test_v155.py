#!/usr/bin/env python3
"""v1.5.5：任务说明“干净版”，以及给 Grok 这类“定时醒来就花额度”的 agent 用的 webhook 叫醒。
1) /api/agent/next?style=plain：说明里只有任务资料，没有 curl、口令、链接（Muse、Grok 的安全检查会把夹带命令当注入拦下）；
   附件放在 files 字段里；普通版完全不变（WorkBuddy 照旧）。
2) agent_runner.py --plain：附件自动下载到 ~/hub-inbox/<任务号>/；do 子命令把参数交给 agent_client.py，口令只走环境变量。
3) agent_runner.py --watchdog-only：只保后台监听程序活着，不领活；--on-wake 交给监听程序，有事时跑。
4) wake_webhook.py：叫醒 agent 的 webhook，几件事接连来只叫一次，发出去的只有事件和任务号。
用法：python3 hub/tests/test_v155.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, TOK, HubProc, check  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v155-")
SCRIPTS = os.path.join(os.path.dirname(HUB_DIR), "scripts")
RUNNER = os.path.join(SCRIPTS, "agent_runner.py")
hub = HubProc(18983, os.path.join(TMP, "a.db"))
call = hub.call
hub.beat()
URL = f"http://127.0.0.1:{hub.port}"


def tokfile(agent):
    p = os.path.join(TMP, "tok-" + agent)
    open(p, "w").write(TOK[agent])
    os.chmod(p, 0o600)
    return p


def runner(agent, *args, env=None):
    r = subprocess.run([sys.executable, RUNNER, "--agent", agent, "--hub", URL, "--token-file", tokfile(agent),
                        "--inbox", os.path.join(TMP, "inbox-" + agent), "--state-dir", os.path.join(TMP, "st-" + agent),
                        *args], capture_output=True, text=True, timeout=90,
                       env=dict({k: v for k, v in os.environ.items() if k != "HUB_TOKEN"}, **(env or {})))
    return r.returncode, r.stdout, r.stderr


BAD = ("curl", "$HUB_TOKEN", "X-Hub-Token", "http://", "https://", "/api/")

# ---- A 干净版：新任务
call("POST", "/api/tasks", {"id": "vp", "title": "视频", "steps": [{"n": 1, "agent": "muse", "do": "写分镜"},
                                                                {"n": 2, "agent": "workbuddy", "do": "按分镜写口播"}]})
call("POST", "/api/files?task=vp-s1&name=ref.md", raw="# 参考资料".encode())
s, j = call("GET", "/api/agent/next?claim=1&style=plain&format=json", who="muse")
b = j.get("brief", "")
check("A1 干净版新任务：领到了、说明里有任务资料", s == 200 and j["action"] == "claimed" and "写分镜" in b, b[:300])
check("A2 干净版里没有任何命令、口令、链接", not [x for x in BAD if x in b], [x for x in BAD if x in b])
check("A3 干净版开头说明这是资料、按使用说明操作", b.startswith("以下是 Agent Hub 派给你的任务资料") and "使用说明" in b)
check("A4 干净版也要求交全文、附文件", "【全文】" in b and "--attach" in b)
check("A5 附件不给链接，只列名字；files 字段给脚本下载", "ref.md" in b and [f["name"] for f in j.get("files") or []] == ["ref.md"], str(j.get("files")))

# ---- B 普通版不变
call("POST", "/api/tasks", {"id": "wb1", "title": "整理表格", "assigned_to": "workbuddy", "spec": "整理"})
s, j = call("GET", "/api/agent/next?claim=1&format=json", who="workbuddy")
check("B1 不加 style=plain：还是原来带 curl 的说明（WorkBuddy 照旧能用）", "curl" in j["brief"] and "$HUB_TOKEN" in j["brief"] and "files" not in j)
call("POST", "/api/tasks/wb1/complete", {"result": "好了"}, who="workbuddy")

# ---- C 干净版：改要求、出方案、留言
call("POST", "/api/tasks/vp-s1/revise", {"spec": "写分镜，改成 12 镜"})
s, j = call("GET", "/api/agent/next?style=plain&format=json", who="muse")
b = j.get("brief", "")
check("C1 干净版改要求：让它先确认第 2 版，不给命令", j["action"] == "revision" and "ack-revision" in b and "第 2 版" in b
      and not [x for x in BAD if x in b] and j.get("rev") == 2, b[-500:])
call("POST", "/api/projects", {"id": "pp", "title": "新频道", "brief": "做一个新频道", "proposers": ["workbuddy"]})
s, j = call("GET", "/api/agent/next?style=plain&format=json", who="workbuddy")
b = j.get("brief", "")
check("C2 干净版出方案：有格式说明，没有提交命令", j["action"] == "propose" and '"nodes"' in b and not [x for x in BAD if x in b], b[-400:])
call("POST", "/api/tasks", {"id": "g1", "title": "单独的活", "assigned_to": "grok", "spec": "x"})
call("POST", "/api/tasks/g1/messages", {"to_agent": "grok", "body": "记得用新封面"})
call("POST", "/api/tasks/g1/cancel", {})
s, j = call("GET", "/api/agent/next?style=plain&format=json", who="grok")
s2, j2 = call("GET", "/api/agent/next?style=plain&format=json", who="grok")
check("C3 干净版留言：不给标已读命令，交给它就算读过，下次不再重复",
      j["action"] == "messages" and "/api/" not in j["brief"] and j2["action"] == "none", f"{j} {j2}")

# ---- D runner --plain：附件下载到本地；do 子命令交付
call("POST", "/api/tasks/vp-s1/ack-revision", {"rev": 2}, who="muse")
rc, out, err = runner("muse", "--no-listener", "--plain")
inbox = os.path.join(TMP, "inbox-muse", "vp-s1")
check("D1 runner --plain 打印干净版说明，附件下载到 ~/hub-inbox/任务号/",
      rc == 0 and "附件已下载到" in out and open(os.path.join(inbox, "ref.md"), encoding="utf-8").read() == "# 参考资料"
      and "curl" not in out, out + err)
res = os.path.join(TMP, "r.md")
open(res, "w", encoding="utf-8").write("# 12 镜分镜全文")
fin = os.path.join(TMP, "分镜定稿.md")
open(fin, "w", encoding="utf-8").write("第 1 镜……")
rc, out, err = runner("muse", "do", "--complete", "vp-s1", "--result-file", res, "--attach", fin)
t = hub.task("vp-s1")
check("D2 runner do --complete 交付成功，文件也传上去了，口令没出现在输出里",
      rc == 0 and t["status"] == "done" and "中枢附件：分镜定稿.md" in t["output_files"] and TOK["muse"] not in out + err, out + err)
rc, out, err = runner("muse", "do")
check("D3 do 后面没参数：报错说明怎么用", rc == 2 and "do 后面要跟" in err)
rc, out, err = runner("muse", "oops")
check("D4 不认识的子命令：报错", rc == 2 and "不认识的子命令" in err)
s, j = call("GET", "/api/agent/next?claim=1&style=plain&format=json", who="workbuddy")
check("D5 下一步（workbuddy）拿到的干净版里，上游交上来的文件也在 files 里",
      j["action"] == "claimed" and "分镜定稿.md" in [f["name"] for f in j.get("files") or []], str(j.get("files")))

# ---- E watchdog-only 不领活；runner 把 --on-wake 交给监听程序
call("POST", "/api/tasks", {"id": "g2", "title": "剪片", "assigned_to": "grok", "spec": "剪", "force": True})
hits = []


seen_auth = []


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        seen_auth.append(self.headers.get("X-Webhook-Secret"))
        hits.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode()))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


hs = HTTPServer(("127.0.0.1", 18984), Hook)
threading.Thread(target=hs.serve_forever, daemon=True).start()
st = os.path.join(TMP, "st-grok")
os.makedirs(st, exist_ok=True)
open(os.path.join(st, "webhook"), "w").write("http://127.0.0.1:18984/wake")
wenv = {"HUB_WAKE_ALLOW_HTTP": "1", "HUB_STATE_DIR": st, "HUB_WAKE_GAP": "3"}
rc, out, err = runner("grok", "--watchdog-only", "--on-wake", "python3 " + os.path.join(SCRIPTS, "wake_webhook.py"), env=wenv)
check("E1 --watchdog-only：拉起了监听程序，没有领活", rc == 0 and "listener" in err and hub.task("g2")["status"] == "pending" and not out, out + err)
for _ in range(40):
    if hits:
        break
    time.sleep(0.5)
check("E2 监听程序看到派给 grok 的活，跑 wake_webhook 叫醒；发出去的只有事件和任务号",
      len(hits) == 1 and hits[0]["source"] == "agent-hub" and "task_id" in hits[0] and "剪" not in json.dumps(hits[0], ensure_ascii=False), str(hits))
rc, out, err = runner("grok", "--watchdog-only", "--on-wake", "python3 " + os.path.join(SCRIPTS, "wake_webhook.py"), env=wenv)
check("E3 再跑一次 watchdog：监听程序还活着，不重复拉起", rc == 0 and "listener 在跑" in err, err)

# ---- F wake_webhook 合并叫醒
WAKE = os.path.join(SCRIPTS, "wake_webhook.py")
hits.clear()
st2 = os.path.join(TMP, "st-w")
os.makedirs(st2)
open(os.path.join(st2, "webhook"), "w").write("http://127.0.0.1:18984/wake")
e2 = dict(os.environ, HUB_WAKE_ALLOW_HTTP="1", HUB_STATE_DIR=st2, HUB_WAKE_GAP="3")
ps = [subprocess.Popen([sys.executable, WAKE], env=e2, stdout=subprocess.DEVNULL) for _ in range(3)]
time.sleep(0.3)
for p in ps:
    p.wait(timeout=30)
check("F1 几件事接连到来：第一次立刻叫，间隔内的合并成最多一次补叫", 1 <= len(hits) <= 2, str(len(hits)))
time.sleep(3.2)
hits.clear()
seen_auth.clear()
open(os.path.join(st2, "webhook-headers"), "w").write("X-Webhook-Secret: s3cr3t\nbad header: x\n")
r = subprocess.run([sys.executable, WAKE], env=e2, capture_output=True, text=True, timeout=30)
check("F3 webhook 要密钥：按 ~/.hub/webhook-headers 带上请求头，格式不对的行忽略",
      r.returncode == 0 and seen_auth == ["s3cr3t"] and len(hits) == 1, f"{r.stdout} {seen_auth}")
open(os.path.join(st2, "webhook"), "w").write("http://example.com/x")
r = subprocess.run([sys.executable, WAKE], env=e2, capture_output=True, text=True)
check("F2 webhook 不是 https：不叫，报错", r.returncode == 2 and "webhook" in r.stdout)
hs.shutdown()

# ---- G 收尾：停掉测试里拉起的监听程序
try:
    os.kill(int(open(os.path.join(st, "listener-grok.pid")).read()), 15)
except (OSError, ValueError):
    pass
hub.stop()
print(f"\nv1.5.5 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
