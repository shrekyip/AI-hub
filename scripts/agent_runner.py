#!/usr/bin/env python3
"""Agent Hub v1.4.3 — 定时唤醒用的“看门狗 + 领活”小脚本（只用标准库，不打印口令）。

给 Muse 这类“后台程序可能被回收”的 agent：放进定时任务里，每次醒来跑一次：
  python3 agent_runner.py --agent muse --hub https://hub.example.com
它做两件事：
  1) 看门狗：监听程序（agent_client.py --listen）还活着就不动，死了就在后台重新拉起来。
  2) 领活：调 GET /api/agent/next?claim=1，把中枢给的说明原样打印出来。
     打印 NO_TASKS 就什么都不用做，直接结束；否则按说明干活，干完用说明里的命令回报。
任何带口令的请求都算“在线”，所以哪怕没活，每次醒来也会让看板显示这一家在线。

口令的来源（按顺序）：环境变量 HUB_TOKEN；文件 --token-file（默认 ~/.hub/token，建议 chmod 600）。
只想用领活、不要后台监听：加 --no-listener。

v1.5.5 干净版（推荐安全检查严格的云端 agent 用；安全检查不会再把任务说明当成注入）：
  领活：python3 agent_runner.py --agent muse --hub https://hub.example.com --no-listener --plain
        说明里只有任务资料，没有任何命令和链接；附件自动下载到 ~/hub-inbox/<任务号>/。
  回报：python3 agent_runner.py --agent muse --hub https://hub.example.com do --complete 任务号 --result-file 结果.md --attach 定稿.md
        do 后面的参数原样交给同目录的 agent_client.py（--progress / --complete / --block / --ack-revision / --propose …），
        口令由本脚本从 ~/.hub/token 读出、经环境变量传过去，命令行和输出里都不会出现口令。
"""
import json
import re
import argparse
import http.client
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def read_token(path):
    t = os.environ.get("HUB_TOKEN", "").strip()
    if t:
        return t
    try:
        return open(os.path.expanduser(path), encoding="utf-8").read().strip()
    except OSError:
        return ""


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # 已经退出但没人收尸的僵尸进程，kill -0 也成功，不能算活着
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def ensure_listener(agent, hub, token, inbox, state_dir, on_wake=""):
    os.makedirs(state_dir, exist_ok=True)
    pidf = os.path.join(state_dir, f"listener-{agent}.pid")
    try:
        if alive(int(open(pidf).read().strip())):
            return "listener 在跑"
    except (OSError, ValueError):
        pass
    env = dict(os.environ, HUB_TOKEN=token, HUB_URL=hub)
    log = open(os.path.join(state_dir, f"listener-{agent}.log"), "ab")
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "agent_client.py"), "--agent", agent, "--hub", hub,
                          "--inbox", inbox, "--listen"] + wake_args(on_wake), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True)
    with open(pidf, "w") as f:
        f.write(str(p.pid))
    return f"listener 已重新拉起（pid {p.pid}）"


def wake_args(on_wake):
    """--on-wake：有新活、要求改了、请你出方案、有留言时都跑这一条命令（例如叫醒 agent 的 webhook）。"""
    if not on_wake:
        return []
    return [x for k in ("--on-task", "--on-revise", "--on-propose", "--on-message") for x in (k, on_wake)]


def fetch_next(hub, token, claim, timeout, plain=False):
    q = [k for k, on in (("claim=1", claim), ("style=plain&format=json", plain)) if on]
    r = urllib.request.Request(hub.rstrip("/") + "/api/agent/next" + ("?" + "&".join(q) if q else ""))
    r.add_header("X-Hub-Token", token)
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def safe_name(name):
    """附件名只留安全的字符，去掉路径，免得写到任务文件夹外面。"""
    n = re.sub(r"[^\w.\-\u4e00-\u9fff]", "_", os.path.basename(name or "")).lstrip(".")
    return n[:120] or "file"


def download_files(hub, token, key, fs, inbox, timeout):
    """干净版：把附件下载到 inbox/<任务号或项目号>/，返回已下载的路径和没下成的说明。"""
    folder = os.path.join(inbox, safe_name(key))
    os.makedirs(folder, exist_ok=True)
    got, bad = [], []
    for f in fs or []:
        fid = str(f.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", fid):
            continue
        dest = os.path.join(folder, safe_name(f.get("name")))
        if os.path.exists(dest) and os.path.getsize(dest) == f.get("size"):
            got.append(dest)
            continue
        try:
            r = urllib.request.Request(hub.rstrip("/") + "/api/files/" + fid)
            r.add_header("X-Hub-Token", token)
            with urllib.request.urlopen(r, timeout=max(timeout, 120)) as resp, open(dest + ".part", "wb") as out:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    out.write(chunk)
            os.replace(dest + ".part", dest)
            got.append(dest)
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            bad.append(f"{f.get('name')}（{type(e).__name__}）")
    return got, bad


def run_do(a, token, rest):
    """do 子命令：参数原样交给 agent_client.py，口令只走环境变量。"""
    if not rest:
        print("do 后面要跟 agent_client.py 的参数，比如 --complete 任务号 --result-file 结果.md", file=sys.stderr)
        return 2
    env = dict(os.environ, HUB_TOKEN=token, HUB_URL=a.hub)
    cmd = [sys.executable, os.path.join(HERE, "agent_client.py"), "--agent", a.agent, "--hub", a.hub, "--inbox", a.inbox] + rest
    return subprocess.call(cmd, env=env)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agent", required=True)
    ap.add_argument("--hub", default=os.environ.get("HUB_URL", ""))
    ap.add_argument("--token-file", default="~/.hub/token")
    ap.add_argument("--inbox", default=os.path.expanduser("~/hub-inbox"))
    ap.add_argument("--state-dir", default=os.path.expanduser("~/.hub"))
    ap.add_argument("--no-listener", action="store_true")
    ap.add_argument("--no-claim", action="store_true", help="只看有没有活，不替我认领")
    ap.add_argument("--timeout", type=int, default=int(os.environ.get("HUB_HTTP_TIMEOUT", "40")))
    ap.add_argument("--on-wake", default="", help="交给后台监听程序：有事时跑这条命令（例如 python3 ~/hub/wake_webhook.py）")
    ap.add_argument("--watchdog-only", action="store_true", help="只保证后台监听程序活着，不问中枢要活（给系统 cron 用，不花 agent 额度）")
    ap.add_argument("--plain", action="store_true", help="干净版说明：不含命令和链接，附件自动下载到本地")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="do <agent_client.py 的参数>：回报进度、交付、卡住等")
    a = ap.parse_args()
    if not a.hub:
        print("缺 --hub（中枢地址）", file=sys.stderr)
        return 2
    token = read_token(a.token_file)
    if not token:
        print(f"没找到口令：设环境变量 HUB_TOKEN，或把口令放进 {a.token_file}（chmod 600）", file=sys.stderr)
        return 2
    if a.cmd:
        if a.cmd[0] != "do":
            print(f"不认识的子命令：{a.cmd[0]}（只有 do）", file=sys.stderr)
            return 2
        return run_do(a, token, a.cmd[1:])
    if not a.no_listener:
        try:
            print(f"[runner] {ensure_listener(a.agent, a.hub, token, a.inbox, a.state_dir, a.on_wake)}", file=sys.stderr)
        except OSError as e:
            print(f"[runner] 拉起 listener 失败：{type(e).__name__}", file=sys.stderr)
    if a.watchdog_only:
        return 0
    last = None
    for i in range(3):
        try:
            body = fetch_next(a.hub, token, not a.no_claim, a.timeout, a.plain)
            if not a.plain:
                print(body, end="")
                return 0
            r = json.loads(body)
            print(r.get("brief") or "NO_TASKS")
            key = r.get("task_id") or r.get("project_id")
            if r.get("files") and key:
                got, bad = download_files(a.hub, token, key, r["files"], a.inbox, a.timeout)
                if got:
                    print("附件已下载到：\n" + "\n".join("  " + g for g in got))
                if bad:
                    print("这些附件没下载成功，下次醒来会再试：" + "、".join(bad))
            return 0
        except urllib.error.HTTPError as e:
            print(f"中枢拒绝了请求：HTTP {e.code}（401 多半是口令不对）", file=sys.stderr)
            return 1
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
            # ValueError：干净版的 JSON 读到一半断了。HTTPException 包括 IncompleteRead（响应读到一半断了）：网络抖动，重试就好。
            # 重试是安全的：带 claim 时中枢第一次已经认领，再问一次会返回“接着做”，不会重复认领。
            last = e
            if i < 2:
                time.sleep(1 + i * 2)
    print(f"连不上中枢：{type(last).__name__}。下次醒来会再试。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
