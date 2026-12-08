#!/usr/bin/env python3
"""接入前的环境检查：在某个 agent 的云电脑里跑，看它能不能挂 Agent Hub 的监听程序。只用标准库，不读、不打印任何口令。

用法（都在云电脑的同一个文件夹里跑）：
  python3 probe_env.py report  https://hub.example.com    # 当场检查，输出一段 JSON，整段发给负责人
  python3 probe_env.py start-bg                          # 启动一个后台小程序，每 60 秒写一行心跳（不联网、不读任何东西）
  python3 probe_env.py report  https://hub.example.com    # 隔几小时、隔一天再跑一次：看心跳有没有断、上次留下的文件还在不在
  python3 probe_env.py stop-bg                           # 测完停掉并清理

输出里 bg.alive 是 true、heartbeats 的数量在涨，说明这台云电脑允许后台常驻；
persist.previous_runs 大于 0，说明文件能跨会话留下来。
"""
import json
import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request

HOME = os.path.expanduser("~")
DIR = os.path.join(HOME, ".hub_probe")
BEAT = os.path.join(DIR, "heartbeat.log")
PIDF = os.path.join(DIR, "bg.pid")
RUNS = os.path.join(DIR, "runs.log")


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def bg_loop():
    while True:
        with open(BEAT, "a") as f:
            f.write(f"{int(time.time())}\n")
        time.sleep(60)


def start_bg():
    os.makedirs(DIR, exist_ok=True)
    if os.path.exists(PIDF):
        try:
            if alive(int(open(PIDF).read().strip())):
                print("后台小程序已经在跑，先 stop-bg 再 start-bg")
                return
        except ValueError:
            pass
    p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "_loop"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    open(PIDF, "w").write(str(p.pid))
    print(f"已启动，pid={p.pid}。隔几小时再跑 report 看心跳。")


def stop_bg():
    try:
        pid = int(open(PIDF).read().strip())
        if alive(pid):
            os.kill(pid, 15)
    except (OSError, ValueError):
        pass
    shutil.rmtree(DIR, ignore_errors=True)
    print("已停止并清理 ~/.hub_probe")


def https_check(url):
    out = {"url": url}
    host = url.split("//", 1)[-1].split("/", 1)[0].split(":")[0]
    t0 = time.time()
    try:
        out["dns"] = socket.gethostbyname(host)
    except OSError as e:
        out["dns_error"] = type(e).__name__
        return out
    try:
        r = urllib.request.urlopen(url.rstrip("/") + "/health", timeout=15, context=ssl.create_default_context())
        body = json.loads(r.read().decode())
        out.update(ok=bool(body.get("ok")), hub_version=body.get("version"), status=r.status,
                   ms=int((time.time() - t0) * 1000))
    except Exception as e:  # noqa: BLE001
        out.update(ok=False, error=f"{type(e).__name__}: {str(e)[:120]}")
    # 一个无关的外网地址，用来区分"整体不能联外网"和"只是连不上中枢"
    try:
        urllib.request.urlopen("https://pypi.org/simple/", timeout=10)
        out["other_site_ok"] = True
    except Exception as e:  # noqa: BLE001
        out["other_site_ok"] = False
        out["other_site_error"] = type(e).__name__
    return out


def report(hub):
    os.makedirs(DIR, exist_ok=True)
    runs = []
    if os.path.exists(RUNS):
        runs = [x for x in open(RUNS).read().split() if x.isdigit()]
    open(RUNS, "a").write(f"{int(time.time())}\n")
    beats = []
    if os.path.exists(BEAT):
        beats = [int(x) for x in open(BEAT).read().split() if x.isdigit()]
    pid = None
    try:
        pid = int(open(PIDF).read().strip())
    except (OSError, ValueError):
        pass
    now = int(time.time())
    gaps = [b - a for a, b in zip(beats, beats[1:])]
    d = shutil.disk_usage(HOME)
    r = {
        "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": platform.python_version(),
        "os": platform.platform(),
        "user": os.environ.get("USER") or os.environ.get("USERNAME") or "?",
        "home_writable": os.access(HOME, os.W_OK),
        "disk_free_gb": round(d.free / 2**30, 1),
        "tools": {t: bool(shutil.which(t)) for t in ("crontab", "systemctl", "nohup", "curl", "git", "tmux", "screen")},
        "persist": {"previous_runs": len(runs), "first_run_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(runs[0]))) if runs else None},
        "bg": {
            "pid": pid, "alive": bool(pid and alive(pid)), "heartbeats": len(beats),
            "last_beat_age_sec": (now - beats[-1]) if beats else None,
            "longest_gap_sec": max(gaps) if gaps else None,
            "first_beat_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(beats[0])) if beats else None,
        },
        "proxy_env_set": any(k in os.environ for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")),
    }
    if hub:
        r["hub"] = https_check(hub)
    print(json.dumps(r, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "_loop":
        bg_loop()
    elif cmd == "start-bg":
        start_bg()
    elif cmd == "stop-bg":
        stop_bg()
    elif cmd == "report":
        report(sys.argv[2] if len(sys.argv) > 2 else "")
    else:
        print(__doc__)
