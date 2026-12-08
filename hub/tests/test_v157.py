#!/usr/bin/env python3
"""v1.5.7：开源准备——名字、时区、默认出方案的人都改成配置，不再写死某个人。
- 用户本人的名字用 HUB_OWNER 配（默认 owner）；错误提示里写的是配置的名字，不是固定的名字；
- 口令里没有用户本人时拒绝启动，而且说得出是哪个名字；
- HUB_DEFAULT_PROPOSERS 决定新建项目时默认请谁出方案，/api/me 会带给看板；不配就由看板按“除自己和统筹外所有人”算；
- 时区默认 UTC，不再默认某个城市。
不需要口令和外网。用法：python3 hub/tests/test_v157.py
"""
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, HubProc, check  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v157-")
TK = {"boss": "tok-boss-0123456789abcdef", "muse": "tok-muse-0123456789abcdef", "grok": "tok-grok-0123456789abcdef"}

# ---- A 自定义用户本人的名字
hub = HubProc(18987, os.path.join(TMP, "a.db"), tokens=TK, extra={"HUB_OWNER": "boss", "HUB_DEFAULT_PROPOSERS": "muse, grok", "HUB_SOURCE_URL": "https://example.com/src"})
call = hub.call
s, j = call("GET", "/api/me", token=TK["boss"])
check("A1 配了 HUB_OWNER=boss：boss 是用户本人", s == 200 and j["owner"] is True and j["agent"] == "boss", str(j))
check("A2 /api/me 带上默认出方案的人（逗号和空格都认）", j.get("default_proposers") == ["muse", "grok"], str(j))
check("A2b /api/me 带上源码地址（AGPL：改过的版本要把源码给用户）", j.get("source_url") == "https://example.com/src", str(j))
s, j = call("GET", "/api/me", token=TK["muse"])
check("A3 别人不是用户本人", s == 200 and j["owner"] is False)
s, _ = call("POST", "/api/tasks", {"id": "o1", "title": "写点东西", "assigned_to": "muse", "spec": "随便写"}, token=TK["boss"])
s, j = call("POST", "/api/tasks/o1/pause", {}, token=TK["muse"])
check("A4 没权限时提示里写的是配置的名字 boss", s == 403 and "boss" in str(j), str(j))
hub.stop()

# ---- B 没配 HUB_DEFAULT_PROPOSERS：默认是空，由看板自己算
hub = HubProc(18988, os.path.join(TMP, "b.db"), tokens=TK, extra={"HUB_OWNER": "boss"})
s, j = hub.call("GET", "/api/me", token=TK["boss"])
check("B1 不配就是空列表，也没有源码地址", s == 200 and j.get("default_proposers") == [] and j.get("source_url") == "", str(j))
hub.stop()

# ---- C 默认名字和启动检查
def start(tokens, owner=None, tz=None):
    env = {k: v for k, v in os.environ.items() if k not in ("HUB_OWNER", "HUB_TZ", "HUB_TOKENS", "HUB_DEFAULT_PROPOSERS")}
    env.update(HUB_TOKENS=tokens, HUB_DB=os.path.join(TMP, "c.db"), HUB_PORT="18989", HUB_BIND="127.0.0.1")
    if owner:
        env["HUB_OWNER"] = owner
    return subprocess.run([sys.executable, os.path.join(HUB_DIR, "server.py")], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, universal_newlines=True, timeout=15)

r = start("muse=tok-muse-0123456789abcdef,grok=tok-grok-0123456789abcdef")
check("C1 没配 HUB_OWNER、口令里也没有 owner：拒绝启动，并说清楚缺的是 owner", r.returncode != 0 and "owner" in r.stdout and "拒绝启动" in r.stdout, r.stdout[-200:])
r = start("muse=tok-muse-0123456789abcdef,boss=tok-boss-0123456789abcdef", owner="boss2")
check("C2 配的名字不在口令里：拒绝启动，并说出配的名字", r.returncode != 0 and "boss2" in r.stdout, r.stdout[-200:])

# ---- D 时区默认 UTC
env = {k: v for k, v in os.environ.items() if k != "HUB_TZ"}
out = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {HUB_DIR!r}); import core; print(core.TZ_NAME)"],
                     env=env, stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
check("D1 不配 HUB_TZ 就是 UTC", out == "UTC", out)
env["HUB_TZ"] = "Asia/Shanghai"
out = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {HUB_DIR!r}); import core; print(core.TZ_NAME)"],
                     env=env, stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
check("D2 配了就用配的", out == "Asia/Shanghai", out)

# ---- F 源码地址只认 http/https，别的写法一律当没配（免得点开变成脚本）
env = dict(os.environ, HUB_SOURCE_URL="javascript:alert(1)")
out = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {HUB_DIR!r}); import core; print(repr(core.SOURCE_URL))"],
                     env=env, stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
check("F1 源码地址不是 http/https：忽略", out == "''", out)

# ---- G 看板底部的法律声明（AGPL 要求带界面的程序显示版权、无担保、怎么看许可证）
ui0 = open(os.path.join(HUB_DIR, "ui.html"), encoding="utf-8").read()
check("G1 看板有法律声明：署名行、AGPL-3.0、无担保、许可证链接", all(x in ui0 for x in ("AI Project from SHREKY · 2026", "AGPL-3.0", "不提供任何担保", "agpl-3.0.html")))
check("G2 主界面和登录页都显示这条声明", ui0.count("legalNotice()") >= 3)
check("G3 链接都带 noopener，源码链接来自配置", "noopener" in ui0 and "S.me.source_url" in ui0)

# ---- E 看板和示例配置里没有写死的名字
ui = open(os.path.join(HUB_DIR, "ui.html"), encoding="utf-8").read()
check("E1 看板的默认出方案名单来自服务器配置，不写死具体 agent", 'DEFAULT_PROPOSERS = ["' not in ui and "default_proposers" in ui)
ex = open(os.path.join(HUB_DIR, ".env.example"), encoding="utf-8").read()
check("E2 示例配置用通用名字（owner / agent1），不带具体的人和城市", "HUB_OWNER=owner" in ex and "agent1=" in ex and ("Van" + "couver") not in ex)

print(f"\nv1.5.7 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
