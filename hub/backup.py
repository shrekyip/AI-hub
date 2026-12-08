#!/usr/bin/env python3
"""给 hub.db 做一份一致的备份（用 SQLite 自带的在线备份，中枢不用停）。
直接拷 hub.db 文件不安全：数据库开着 WAL，拷出来的可能是半截的。
用法：python3 backup.py /opt/agent-hub/hub.db /opt/agent-hub/backups   （放进 cron 每天跑一次）
保留最近 14 份。备份里有任务内容，没有口令；要同步到网盘就同步 backups 这个文件夹。
"""
import os
import sqlite3
import sys
import time


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        return 1
    src, folder = sys.argv[1], sys.argv[2]
    os.makedirs(folder, exist_ok=True)
    dst = os.path.join(folder, f"hub-{time.strftime('%Y%m%d-%H%M%S')}.db")
    a = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    b = sqlite3.connect(dst)
    try:
        a.backup(b)
        ok = b.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        a.close()
        b.close()
    if ok != "ok":
        os.remove(dst)
        print(f"备份校验没过：{ok}")
        return 2
    old = sorted(f for f in os.listdir(folder) if f.startswith("hub-") and f.endswith(".db"))[:-14]
    for f in old:
        os.remove(os.path.join(folder, f))
    print(f"备份好了：{dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
