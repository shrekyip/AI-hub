#!/usr/bin/env python3
"""v1.5.8：开源版的"可选"——初始化向导 + 目录文件。
部署的人自己选：怎么部署、统筹的大脑用谁、接入哪些 agent；不要求用作者的那几家。
- hub/catalog.json 的内容自洽（每个 agent 的接入方式、预设、种子都存在）；
- scripts/hub-init.py 能按答案生成 .env（随机口令、权限 600）、登记表、每家接入说明、启动脚本；
- 向导不问、也不把口令写进说明文件；校验错误给出人话；
- 生成的配置真的能把中枢启动起来，看板里是选的那几个 agent。
不需要口令和外网。用法：python3 hub/tests/test_v158.py
"""
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, check  # noqa: E402

ROOT = os.path.dirname(HUB_DIR)
INIT = os.path.join(ROOT, "scripts", "hub-init.py")
spec = importlib.util.spec_from_file_location("hub_init", INIT)
hi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hi)
cat = json.load(open(os.path.join(HUB_DIR, "catalog.json"), encoding="utf-8"))
seed = json.load(open(os.path.join(HUB_DIR, "registry.seed.json"), encoding="utf-8"))["agents"]
TMP = tempfile.mkdtemp(prefix="hub-v158-")

# ---- A 目录文件自洽
modes, agents, brains, deps = cat["modes"], cat["agents"], cat["brains"], cat["deployments"]
bad = []
for k, a in agents.items():
    for m in [a["mode"]] + list(a.get("alt_modes") or []):
        if m not in modes:
            bad.append(f"{k}:模式{m}不存在")
    if a.get("seed") and a["seed"] not in seed:
        bad.append(f"{k}:种子{a['seed']}不存在")
    if a.get("worker_preset") and a["worker_preset"] not in brains["openai-compatible"]["presets"]:
        bad.append(f"{k}:预设{a['worker_preset']}不存在")
    if a["mode"] == "internal-worker" and not a.get("worker_preset"):
        bad.append(f"{k}:内部执行要有 worker_preset")
    if not a.get("seed") and not a.get("registry"):
        bad.append(f"{k}:既没有种子也没有登记模板")
    if not a.get("verified") and not a.get("verified_note"):
        bad.append(f"{k}:未验证的要写说明")
    if not hi.NAME_RE.match(k) or k in hi.RESERVED:
        bad.append(f"{k}:名字不合规")
check("A1 目录里每个 agent 的接入方式、种子、预设、说明都存在", not bad, "; ".join(bad))
check("A2 部署方式、大脑、接入方式都有必需的字段", all({"title", "summary", "limits", "bind", "reaches_cloud"} <= set(v) for v in deps.values())
      and all({"title", "needs", "env"} <= set(v) for v in brains.values()) and all({"title", "summary", "agent_side"} <= set(v) for v in modes.values()))
check("A3 至少有一个不依赖服务器的选项，也有云端能连的选项", any(not d["reaches_cloud"] for d in deps.values()) and any(d["reaches_cloud"] for d in deps.values()))
check("A4 不要求用作者的那几家：有通用的“其他 agent”和“命令行 agent”", "other-http" in agents and "cli-agent" in agents and "chatgpt" in agents)
NAME = "mu" + "bi"
blob = json.dumps(cat, ensure_ascii=False).lower() + open(INIT, encoding="utf-8").read().lower()
check("A5 目录和向导里没有作者私有的名字", NAME not in blob and ("shre" + "ky") not in blob.replace("ai project from " + "shre" + "ky", ""))

# ---- B 生成
ANS = {"deployment": "server", "public_url": "https://hub.example.com", "owner": "boss", "timezone": "Asia/Shanghai",
       "brains": ["claude-code", "openai-compatible"], "openai_compatible": {"preset": "deepseek"},
       "agents": [{"type": "workbuddy"}, {"type": "grok"}, {"type": "muse", "name": "writer"}, {"type": "deepseek"},
                  {"type": "chatgpt", "model": "some-model"}, {"type": "cli-agent"}, {"type": "other-http", "name": "bot-x", "mode": "listener"}]}
files, warns, toks, norm = hi.generate(ANS, cat, os.path.join(TMP, "out1"))
env = files[".env"][0]
check("B1 口令：每个要口令的人一个，各不相同，至少 32 位；内部执行的 agent 没有口令",
      set(toks) == {"boss", "workbuddy", "grok", "writer", "cli-agent", "bot-x"} and len(set(toks.values())) == 6 and all(len(v) >= 32 for v in toks.values()), str(list(toks)))
check("B2 .env 里有口令、名字、时区、对外地址，权限 600", all(f"{n}={t}" in env for n, t in toks.items()) and "HUB_OWNER=boss" in env
      and "HUB_TZ=Asia/Shanghai" in env and "HUB_PUBLIC_URL=https://hub.example.com" in env and files[".env"][1] == 0o600)
check("B3 两个大脑 → auto；订阅令牌和 key 留空等你填", "HUB_CHIEF_BACKEND=auto" in env and "\nCLAUDE_CODE_OAUTH_TOKEN=\n" in env and "\nDEEPSEEK_API_KEY=\n" in env)
m = re.search(r"^HUB_CHIEF_MODELS='(.*)'$", env, re.M)
models = json.loads(m.group(1)) if m else []
check("B4 模型登记是合法 JSON，单引号包住；内部执行的 agent 和大脑模型都登记了，同名只登记一次",
      sorted(x["name"] for x in models) == ["chatgpt", "deepseek"] and all(x["base"].startswith("https://") for x in models), str(models)[:200])
check("B5 HUB_WORKERS 只有由中枢调用模型的 agent", "HUB_WORKERS=deepseek,chatgpt" in env)
check("B6 .env 里没有行尾注释（systemd 不认）", not any(re.match(r"^[A-Z_]+=.*\s#\s", ln) for ln in env.split("\n")), "")
reg = json.loads(files["registry.json"][0])["agents"]
check("B7 登记表：只有选的 agent 和内置统筹；改名后用新名字；Muse 的显示名不带来源猜测",
      set(reg) == {"claude", "workbuddy", "grok", "writer", "deepseek", "chatgpt", "cli-agent", "bot-x"} and reg["writer"]["display"] == "Muse", str(sorted(reg)))
check("B8 每个 agent 一份接入说明，服务器方式没有 start.sh", {f"connect/{n}.md" for n in ("workbuddy", "grok", "writer", "deepseek", "chatgpt", "cli-agent", "bot-x")} <= set(files) and "start.sh" not in files)
leak = [rel for rel, (txt, _) in files.items() if rel != ".env" and any(t in txt for t in toks.values())]
check("B9 口令不会出现在 .env 以外的任何文件里（说明、NEXT、登记表）", not leak, str(leak))
g = files["connect/workbuddy.md"][0]
check("B10 简单 HTTP 方式的说明：用环境变量取口令，不含口令值，带安全红线", 'X-Hub-Token: $HUB_TOKEN' in g and "不要输出" in g and "/api/agent/next?claim=1" in g and "hub.example.com" not in g.replace("HUB_URL=https://hub.example.com", ""), g[:80])
check("B11 干净版脚本方式、webhook 方式、监听方式的说明各自带对应的命令",
      "--plain" in files["connect/writer.md"][0] and "wake_webhook.py" in files["connect/grok.md"][0] and "--listen" in files["connect/bot-x.md"][0])
check("B12 未验证的 agent 有明显的警示，已验证的写明作者怎么在用",
      "未验证" in files["connect/chatgpt.md"][0] and "已验证" in files["connect/grok.md"][0])
nx = files["NEXT.md"][0]
check("B13 NEXT.md：列出要填的 key、服务器步骤、每个 agent 的说明入口、安全提醒", "CLAUDE_CODE_OAUTH_TOKEN" in nx and "deploy-oracle.sh" in nx and "connect/grok.md" in nx and "security.md" in nx)
check("B14 提醒里指出没实测的 agent", any("chatgpt" in w and "没有实测" in w for w in warns), str(warns))

# ---- C 校验错误给人话
def fails(ans, word):
    try:
        hi.generate(ans, cat, os.path.join(TMP, "out_x"))
    except SystemExit as e:
        return word in str(e)
    return False

check("C1 名字重复", fails({"owner": "me", "agents": [{"type": "grok", "name": "me"}]}, "重复"))
check("C2 名字用保留字 claude", fails({"owner": "me", "agents": [{"type": "grok", "name": "claude"}]}, "保留字"))
check("C3 名字不合规", fails({"owner": "Me!", "agents": []}, "不合规"))
check("C4 不存在的 agent 类型", fails({"owner": "me", "agents": [{"type": "nope"}]}, "不在目录里"))
check("C5 接入方式不适用", fails({"owner": "me", "agents": [{"type": "workbuddy", "mode": "webhook-wake"}]}, "不适用"))
check("C6 自定义接口没填模型名", fails({"owner": "me", "brains": ["openai-compatible"], "openai_compatible": {"preset": "custom", "base": "https://x.example.com/v1"}}, "模型名"))
check("C7 云端方式却用 http 地址", fails({"deployment": "server", "public_url": "http://hub.example.com", "owner": "me"}, "https"))
check("C8 key 的环境变量名写成小写", fails({"owner": "me", "agents": [{"type": "deepseek", "key_env": "my-key"}]}, "环境变量名"))
f2, w2, _, _ = hi.generate({"deployment": "local", "owner": "me", "agents": [{"type": "grok"}]}, cat, os.path.join(TMP, "out2"))
check("C9 本机方式选了云端 agent：不报错，但提醒它连不上", any("连不上" in w for w in w2) and "start.sh" in f2, str(w2))
f3, w3, _, _ = hi.generate({"owner": "me", "brains": ["none"], "agents": []}, cat, os.path.join(TMP, "out3"))
check("C10 什么都不选也能生成（先不配大脑、没有 agent）：大脑是 off", "HUB_CHIEF_BACKEND=off" in f3[".env"][0] and "HUB_TOKENS=me=" in f3[".env"][0])

# ---- D 命令行：交互式、--answers、--show-token、不覆盖
out_i = os.path.join(TMP, "inter")
stdin = "\n".join(["1", "4", "1,4", "", "", "", "", "", "", ""]) + "\n"  # 本机；不配大脑；workbuddy+deepseek；名字和接口都用默认；owner、时区默认
r = subprocess.run([sys.executable, INIT, "--out", out_i], input=stdin, env=dict(os.environ, HUB_INIT_FORCE_INTERACTIVE="1"),
                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=30)
e_i = open(os.path.join(out_i, ".env"), encoding="utf-8").read() if os.path.exists(os.path.join(out_i, ".env")) else ""
check("D1 交互式：按提示回答能生成配置，并且开头就说明不会问 key", r.returncode == 0 and "HUB_OWNER=owner" in e_i and "workbuddy=" in e_i and "HUB_WORKERS=deepseek" in e_i
      and "不会问你任何 key" in r.stdout, r.stdout[-300:])
check("D2 .env 权限是 600，start.sh 可执行", stat.S_IMODE(os.stat(os.path.join(out_i, ".env")).st_mode) == 0o600 and os.access(os.path.join(out_i, "start.sh"), os.X_OK))
json.dump({"owner": "me"}, open(os.path.join(TMP, "a.json"), "w"))
r = subprocess.run([sys.executable, INIT, "--out", out_i, "--answers", os.path.join(TMP, "a.json")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
check("D3 输出目录里已有 .env：不覆盖（里面有现成口令），--force 才行", r.returncode != 0 and "不覆盖" in r.stdout
      and subprocess.run([sys.executable, INIT, "--out", out_i, "--answers", os.path.join(TMP, "a.json"), "--force"], stdout=subprocess.PIPE).returncode == 0)
tk = subprocess.run([sys.executable, INIT, "--show-token", "me", "--env", os.path.join(out_i, ".env")], stdout=subprocess.PIPE, universal_newlines=True)
check("D4 --show-token 能在终端里看到某一家的口令；没有的名字报错并列出有哪些", tk.returncode == 0 and len(tk.stdout.strip()) >= 32
      and "有：" in subprocess.run([sys.executable, INIT, "--show-token", "zzz", "--env", os.path.join(out_i, ".env")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True).stdout)
r = subprocess.run([sys.executable, INIT, "--out", os.path.join(TMP, "nt")], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
check("D5 不是交互终端又没给答案文件：说清楚怎么办，不卡住", r.returncode != 0 and "--answers" in r.stdout)

# ---- E 生成的配置真的能把中枢启动起来（本机方式）
ans = {"deployment": "local", "owner": "me", "brains": ["none"],
       "agents": [{"type": "workbuddy"}, {"type": "deepseek"}, {"type": "chatgpt", "model": "some-model"}, {"type": "cli-agent", "name": "mycli"}]}
fs, ws, tk2, _ = hi.generate(ans, cat, os.path.join(TMP, "boot"))
fs[".env"] = (fs[".env"][0].replace("HUB_PORT=8765", "HUB_PORT=18992"), 0o600)
hi.write_out(fs, os.path.join(TMP, "boot"), False)
p = subprocess.Popen(["bash", os.path.join(TMP, "boot", "start.sh")], stdout=open(os.path.join(TMP, "boot.log"), "w"), stderr=subprocess.STDOUT)
names, me, ok = [], None, False
for _ in range(40):
    try:
        urllib.request.urlopen("http://127.0.0.1:18992/health", timeout=2).read()
        ok = True
        break
    except Exception:
        time.sleep(0.3)
if ok:
    def get(path):
        rq = urllib.request.Request("http://127.0.0.1:18992" + path, headers={"X-Hub-Token": tk2["me"]})
        return json.loads(urllib.request.urlopen(rq, timeout=5).read())
    me = get("/api/me")
    ag = get("/api/agents")["agents"]
    names = sorted(a["name"] for a in ag)
    disp = {a["name"]: a.get("display") for a in ag}
p.terminate()
try:
    p.wait(timeout=5)
except Exception:
    p.kill()
check("E1 向导生成的配置能启动中枢，你自己是用户本人", ok and me and me["owner"] is True and me["agent"] == "me", open(os.path.join(TMP, "boot.log")).read()[-300:])
check("E2 看板里是选的那几个 agent（含内部执行的），没有别人", names == ["chatgpt", "claude", "deepseek", "me", "mycli", "workbuddy"], str(names))
check("E3 登记表生效：显示名来自目录", ok and disp.get("workbuddy", "").startswith("WorkBuddy") and disp.get("mycli") == "命令行 agent", str(disp))

print(f"\nv1.5.8 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
