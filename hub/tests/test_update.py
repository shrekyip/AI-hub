#!/usr/bin/env python3
"""scripts/update-hub.sh 的本地测试：用假的 sudo / systemctl / 假的服务器目录，
验证 chief 切换、status、升级成功、校验码不符、语法错误、冒烟失败、有任务在干活、安装失败自动回滚。
用法：python3 hub/tests/test_update.py
"""
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, check  # noqa: E402

REPO = os.path.dirname(HUB_DIR)
SCRIPT = os.path.join(REPO, "scripts", "update-hub.sh")
TMP = tempfile.mkdtemp(prefix="hub-upd-")
SHIM = os.path.join(TMP, "shim")
os.makedirs(SHIM)
SERVER = os.path.join(TMP, "opt-agent-hub")
os.makedirs(SERVER)
LOGF = os.path.join(TMP, "calls.log")


def shim(name, body):
    p = os.path.join(SHIM, name)
    open(p, "w").write("#!/bin/bash\n" + body)
    os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)


# 假 sudo：吃掉 -n / -u 用户，直接执行后面的命令
shim("sudo", 'while [ "${1:0:1}" = "-" ]; do if [ "$1" = "-u" ]; then shift 2; else shift; fi; done\n[ $# -eq 0 ] && exit 0\nexec "$@"\n')
PIDF = os.path.join(TMP, "srv.pid")
shim("systemctl", f'''echo "systemctl $@" >> {LOGF}
if [ "$1" = "restart" ]; then
  [ -f {PIDF} ] && kill $(cat {PIDF}) 2>/dev/null
  sleep 0.5
  ( cd {SERVER} && HUB_TOKENS="owner=tok-0123456789abcdef0123456789abcdef" HUB_OWNER=owner HUB_DB={TMP}/srv.db HUB_PORT=18997 \\
    HUB_BIND=127.0.0.1 HUB_DEV=1 exec python3 server.py ) </dev/null >{TMP}/srv.log 2>&1 &
  echo $! > {PIDF}
fi
exit 0
''')
shim("chown", "exit 0\n")
ENV = dict(os.environ, PATH=SHIM + ":" + os.environ["PATH"], HUB_DST=SERVER, HUB_SMOKE_PORT="18998", HUB_HEALTH_PORT="18997")


LAST_RC = [0]


def run(*args, timeout=120):
    r = subprocess.run(["bash", SCRIPT, *args], capture_output=True, text=True, env=ENV, timeout=timeout)
    LAST_RC[0] = r.returncode
    return r.returncode, r.stdout + r.stderr


def install_old():
    for f in os.listdir(HUB_DIR):
        if f.endswith(".py") or f in ("ui.html", "registry.seed.json"):
            shutil.copy(os.path.join(HUB_DIR, f), SERVER)
    src = open(os.path.join(SERVER, "core.py")).read().replace('VERSION = "1.5.0"', 'VERSION = "1.4.18"')
    open(os.path.join(SERVER, "core.py"), "w").write(src)
    open(os.path.join(SERVER, ".env"), "w").write("HUB_BIND=127.0.0.1\nCLAUDE_CODE_OAUTH_TOKEN=secret-oat\nHUB_CHIEF_MODELS=[]\n")
    db = os.path.join(SERVER, "hub.db")
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);"
                    "CREATE TABLE IF NOT EXISTS tasks (id TEXT, status TEXT);")
    c.commit()
    c.close()


def make_release(name, mutate=None, stub_deploy="ok"):
    d = os.path.join(TMP, name, "agent-hub", "hub")
    shutil.copytree(HUB_DIR, d, ignore=shutil.ignore_patterns("__pycache__", "tests", "*.db*", "*.log"))
    if mutate:
        mutate(d)
    dep = os.path.join(d, "deploy-oracle.sh")
    if stub_deploy == "ok":   # 假安装：把文件拷进假服务器目录
        open(dep, "w").write(f'#!/bin/bash\nSRC="$(cd "$(dirname "$0")" && pwd)"\ncp "$SRC"/*.py "$SRC"/ui.html "$SRC"/registry.seed.json "{SERVER}/"\nexit 0\n')
    else:
        open(dep, "w").write("#!/bin/bash\necho 假装安装失败\nexit 1\n")
    z = os.path.join(TMP, name + ".zip")
    with zipfile.ZipFile(z, "w") as zf:
        for root, _, files in os.walk(os.path.join(TMP, name)):
            for f in files:
                p = os.path.join(root, f)
                zf.write(p, os.path.relpath(p, os.path.join(TMP, name)))
    return z


def sha(p):
    import hashlib
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def version():
    import re
    return re.search(r'VERSION = "(.*?)"', open(os.path.join(SERVER, "core.py")).read()).group(1)


def kv():
    c = sqlite3.connect(os.path.join(SERVER, "hub.db"))
    r = c.execute("SELECT v FROM kv WHERE k='chief_backend'").fetchone()
    c.close()
    return r[0] if r else None


install_old()
rc, out = run("status")
check("U1 status 显示版本、统筹选择，凭证只说有没有、不显示值", rc == 0 and "1.4.18" in out and "CLAUDE_CODE_OAUTH_TOKEN：已配" in out
      and "secret-oat" not in out, out)
rc, out = run("chief", "m:deepseek")
check("U2 chief 切换写进数据库", rc == 0 and kv() == "m:deepseek", out)
rc, out = run("chief", "bad option")
check("U3 chief 拒绝不合规的选项", rc != 0 and kv() == "m:deepseek")
rc, out = run("chief", "m:Bad Name")
check("U4 chief 拒绝不合规的模型名", rc != 0)
rc, out = run("chief")
check("U5 chief 不带参数显示当前选择", "m:deepseek" in out)

z = make_release("rel1")
rc, out = run("update", z, "--sha256", "0" * 64)
check("U6 校验码不符时拒绝，服务器不动", rc != 0 and "校验码对不上" in out and version() == "1.4.18", out)

def broken(d):
    open(os.path.join(d, "chief.py"), "a").write("\ndef (:\n")
zb = make_release("relbad", broken)
rc, out = run("update", zb)
check("U7 语法错误的包被拒，服务器不动", rc != 0 and "语法错误" in out and version() == "1.4.18", out)

def crash(d):
    open(os.path.join(d, "server.py"), "w").write("import sys\nsys.exit(3)\n")
zc = make_release("relcrash", crash)
rc, out = run("update", zc)
check("U8 起不来的包被冒烟测试挡住，服务器不动", rc != 0 and "起不来" in out and version() == "1.4.18", out)

c = sqlite3.connect(os.path.join(SERVER, "hub.db"))
c.execute("INSERT INTO tasks VALUES ('t1','doing')")
c.commit()
c.close()
rc, out = run("update", z, "--sha256", sha(z))
check("U9 有任务在执行时拒绝升级，并提示 --force", rc != 0 and "在执行" in out and version() == "1.4.18", out)

zf = make_release("relfail", stub_deploy="fail")
rc, out = run("update", zf, "--force")
check("U10 安装脚本失败时自动回滚到旧版", rc != 0 and "回滚" in out and version() == "1.4.18", out)

rc, out = run("update", z, "--sha256", sha(z), "--force")
check("U11 校验码一致、--force：升级成功，退出码 0，没有 unbound variable（真服务器上 Muse 发现过）",
      version() == "1.5.0" and "升级完成" in out and LAST_RC[0] == 0 and "unbound" not in out, f"rc={LAST_RC[0]} " + out[-400:])
check("U12 升级不碰 .env 和数据库里的切换选择", "secret-oat" in open(os.path.join(SERVER, ".env")).read() and kv() == "m:deepseek")
rels = os.listdir(os.path.join(SERVER, "releases"))
snap = os.path.join(SERVER, "releases", [r for r in rels if "v1.4.18" in r][0]) if any("v1.4.18" in r for r in rels) else ""
check("U13 升级前的版本代码和 .env 都真的备份进去了（不只是建了个空文件夹）", bool(snap) and os.path.exists(os.path.join(snap, "env.bak"))
      and os.path.exists(os.path.join(snap, "core.py")) and "1.4.18" in open(os.path.join(snap, "core.py")).read(), str(rels))
rc, out = run("status")
check("U13b status 的“可回滚的版本”里列得出备份（真服务器上 Muse 发现过是空的）", "v1.4.18" in out.split("可回滚的版本：")[-1], out)
rc, out = run("rollback")
check("U14 rollback 回到升级前的版本", rc == 0 and version() == "1.4.18", out)

try:
    os.kill(int(open(PIDF).read()), 15)
except (OSError, ValueError):
    pass
rc, out = run("snapshot")
check("U15 snapshot 现在就给当前版本留一份备份", rc == 0 and any("manual" in r for r in os.listdir(os.path.join(SERVER, "releases"))), out)
os.rename(os.path.join(SERVER, "ui.html"), os.path.join(SERVER, "ui.html.gone"))
rc, out = run("update", z, "--sha256", sha(z), "--force")
os.rename(os.path.join(SERVER, "ui.html.gone"), os.path.join(SERVER, "ui.html"))
check("U16 备份不成功就不升级（没有备份不动服务器）", rc != 0 and "备份旧版本失败" in out and version() == "1.4.18", out[-300:])
import re  # noqa: E402
src = open(SCRIPT).read()
bad = [ln for ln in src.splitlines() if re.search(r"sudo (cp|ls|rm|mv|chmod|cat)\b[^\n]*\*", ln) and not ln.lstrip().startswith("#")]
bad += [ln for ln in src.splitlines() if re.search(r"\bls\b[^\n]*\$\{?(REL|DST)", ln) and "sudo bash -c" not in ln and not ln.lstrip().startswith("#")]
check("U17 静态检查：不存在在当前用户下展开通配符或列 700 目录的写法（/opt/agent-hub 普通用户进不去）", not bad, str(bad))

print(f"\nupdate-hub.sh 测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
