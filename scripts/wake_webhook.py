#!/usr/bin/env python3
"""Agent Hub v1.5.5 — 有活时叫醒 agent 的小脚本（只用标准库）。

给“定时醒来每次都花额度、但能被 webhook 叫醒”的 agent（比如 Grok）：
后台监听程序 agent_client.py --listen 不花额度地等中枢的事件，有新活、要求改了、请你出方案、有留言时，
跑这个脚本去调 agent 自己的 webhook，agent 才醒来干活。没活的时候一分钱额度都不花。

  webhook 地址放在 ~/.hub/webhook（一行，chmod 600），别写进命令行、别贴进聊天。
  由 agent_runner.py --on-wake "python3 ~/hub/wake_webhook.py" 交给后台监听程序。

合并叫醒：几件事接连到来，只叫一次。两次叫醒至少隔 HUB_WAKE_GAP 秒（默认 300）：
间隔内来的事，等间隔过了再补叫一次（期间别的进程已经叫过就不再叫）。
agent 醒来后应一直领活到 NO_TASKS 为止，所以合并不会漏活。
发出去的内容只有事件类型和任务号，不带任务内容，也不带口令。

webhook 要密钥时：把请求头写进 ~/.hub/webhook-headers（chmod 600），一行一个，格式“头名: 值”，
例如 `Authorization: Bearer xxxx` 或 `X-Webhook-Secret: xxxx`，按 webhook 面板上写的头名来。
"""
import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.request

STATE = os.path.expanduser(os.environ.get("HUB_STATE_DIR", "~/.hub"))
GAP = int(os.environ.get("HUB_WAKE_GAP", "300"))


def read_url():
    try:
        u = open(os.path.join(STATE, "webhook"), encoding="utf-8").read().strip()
    except OSError:
        return ""
    ok = u.startswith("https://") or (os.environ.get("HUB_WAKE_ALLOW_HTTP") == "1" and u.startswith("http://127.0.0.1"))
    return u if ok else ""  # 只认 https；HUB_WAKE_ALLOW_HTTP 只给自动测试用本机地址


def read_headers():
    """~/.hub/webhook-headers：每行“头名: 值”。读不到就不带。"""
    out = {}
    try:
        lines = open(os.path.join(STATE, "webhook-headers"), encoding="utf-8").read().splitlines()
    except OSError:
        return out
    for ln in lines:
        k, sep, v = ln.partition(":")
        k, v = k.strip(), v.strip()
        if sep and k and v and all(c.isalnum() or c in "-_" for c in k) and "\n" not in v and "\r" not in v:
            out[k] = v
    return out


def last_wake(stamp):
    try:
        return os.path.getmtime(stamp)
    except OSError:
        return 0.0


def main():
    url = read_url()
    if not url:
        print("[wake] 没找到 webhook：把 https:// 开头的地址写进 ~/.hub/webhook（chmod 600）", flush=True)
        return 2
    os.makedirs(STATE, exist_ok=True)
    stamp = os.path.join(STATE, "last-wake")
    me = time.time()
    with open(os.path.join(STATE, "wake.lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)  # 同时来的几件事排队判断，只有一个能叫
        wait = last_wake(stamp) + GAP - time.time()
        if wait > 0:
            fcntl.flock(lk, fcntl.LOCK_UN)
            time.sleep(wait)
            fcntl.flock(lk, fcntl.LOCK_EX)
            if last_wake(stamp) > me:  # 等的时候别的事件已经叫过了
                return 0
        with open(stamp, "w") as f:
            f.write(str(int(time.time())))
    body = json.dumps({"source": "agent-hub", "event": os.environ.get("HUB_EVENT_TYPE") or "wake",
                       "task_id": os.environ.get("HUB_EVENT_ID", ""),
                       "text": "Agent Hub 有新活。按《Hub 使用说明》领活，一直领到 NO_TASKS 为止。"},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in read_headers().items():
        req.add_header(k, v)
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                print(f"[wake] 已叫醒（HTTP {r.status}）", flush=True)
                return 0
        except urllib.error.HTTPError as e:
            print(f"[wake] webhook 拒绝了：HTTP {e.code}", flush=True)
            return 1
        except (urllib.error.URLError, OSError) as e:
            print(f"[wake] 没叫通（{type(e).__name__}），{'重试' if i < 2 else '放弃'}", flush=True)
            time.sleep(5 * (i + 1))
    try:  # 没叫通：把时间戳退回去，下一件事来时立刻再叫
        os.utime(stamp, (0, 0))
    except OSError:
        pass
    return 1


if __name__ == "__main__":
    sys.exit(main())
