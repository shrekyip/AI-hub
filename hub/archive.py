#!/usr/bin/env python3
"""给 hub.db 里超过 90 天的流水账打包，方便放进云存储做长期备份。**只拷贝，不删库里的任何一行。**
用法：python3 archive.py /opt/agent-hub/hub.db /opt/agent-hub/archive [--days 90]   （放进 cron 每天跑一次就行）

打什么：事件、接口访问记录、用量、留言、笔记、已发通知、模型调用记录（完整提示词和原始回答）、历史版本（被覆盖的旧要求/旧成果/旧计划）。
怎么打：按“表 + 月份”一个压缩文件，例如 events-2025-03.jsonl.gz（每行一条记录，原样的字段）。
只打“整个月都超过 N 天”的月份，所以每个包一旦生成就不会再变：重复跑不会改已有的包，也不会生成新包（直到下个月满 N 天）。
清单 MANIFEST.json 记着每个包的条数和 sha256，上传后可以用它核对。
注意：包里有项目的全部原文（提示词、成果），和 hub.db 的备份一样敏感，只能放进只有你和 Muse 能访问的云存储。
这个脚本不联网、不上传；上传由 Muse 负责（同步输出目录就行）。
"""
import gzip
import hashlib
import json
import os
import re
import sqlite3
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone

TABLES = [("events", "created_at"), ("audit", "at"), ("usage", "created_at"), ("messages", "created_at"),
          ("notes", "created_at"), ("outbox", "created_at"), ("llm_log", "created_at"), ("history", "created_at")]


def next_month_start(month):
    y, m = int(month[:4]), int(month[5:7])
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return f"{y:04d}-{m:02d}-01T00:00:00Z"


def month_start(month):
    return f"{month}-01T00:00:00Z"


def write_pack(path, cur):
    """把游标里的行写成 gzip 的 jsonl。mtime 固定为 0，同样的内容永远得到同样的字节。"""
    cols = [d[0] for d in cur.description]
    n = 0
    tmp = path + ".tmp"
    with open(tmp, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            for row in cur:
                gz.write((json.dumps(dict(zip(cols, row)), ensure_ascii=False) + "\n").encode("utf-8"))
                n += 1
    os.replace(tmp, path)
    return n


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv):
    args = [a for a in argv[1:]]
    days = 90
    if "--days" in args:
        i = args.index("--days")
        try:
            days = int(args[i + 1])
            del args[i:i + 2]
        except (IndexError, ValueError):
            print(__doc__)
            return 1
    if len(args) != 2 or days < 1:
        print(__doc__)
        return 1
    src, out = args
    if not os.path.isfile(src):
        print(f"找不到库文件：{src}")
        return 2
    os.makedirs(out, exist_ok=True)
    mpath = os.path.join(out, "MANIFEST.json")
    old = {}
    if os.path.isfile(mpath):
        with open(mpath, encoding="utf-8") as f:
            old = {e["file"]: e for e in json.load(f).get("packs", [])}
    packs = dict(old)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds").replace("+00:00", "Z")
    db = sqlite3.connect("file:" + urllib.parse.quote(os.path.abspath(src)) + "?mode=ro", uri=True)
    new, kept = 0, 0
    try:
        have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col in TABLES:
            if table not in have:
                continue
            months = [r[0] for r in db.execute(f"SELECT DISTINCT substr({col},1,7) FROM {table} WHERE {col} < ? ORDER BY 1", (cutoff,))
                      if r[0] and re.fullmatch(r"\d{4}-\d{2}", r[0])]
            for month in months:
                if next_month_start(month) > cutoff:
                    continue  # 这个月还有没满天数的记录，下次再说
                fname = f"{table}-{month}.jsonl.gz"
                path = os.path.join(out, fname)
                rows = db.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} >= ? AND {col} < ?",
                                  (month_start(month), next_month_start(month))).fetchone()[0]
                prev = old.get(fname)
                if prev and prev.get("rows") == rows and os.path.isfile(path) and sha256_of(path) == prev.get("sha256"):
                    kept += 1
                    continue
                n = write_pack(path, db.execute(f"SELECT * FROM {table} WHERE {col} >= ? AND {col} < ? ORDER BY rowid",
                                                (month_start(month), next_month_start(month))))
                packs[fname] = {"file": fname, "table": table, "month": month, "rows": n, "sha256": sha256_of(path),
                                "bytes": os.path.getsize(path),
                                "packed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
                new += 1
    finally:
        db.close()
    if packs != old:  # 没有变化就不碰清单，重复跑一个字节都不变
        manifest = {"note": "超过 %d 天的整月流水账；每个包的条数和 sha256 在这里，上传后可核对" % days,
                    "packs": sorted(packs.values(), key=lambda e: e["file"])}
        tmp = mpath + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)
        os.replace(tmp, mpath)
    print(f"打包完成：新打 {new} 个包，已有且没变 {kept} 个，共 {len(packs)} 个。输出目录：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
