#!/usr/bin/env python3
"""v1.5.6：历史项目能翻出来。
以前首页只摆最近 8 个已结束的项目，没有搜索，也没有“全部历史”入口，更早的项目就找不回来了。
现在：GET /api/projects/history（只给用户本人）能搜标题/目标/项目号、按状态和类型筛、分页，所有项目都在；
首页有“历史项目”按钮和“查看全部历史”链接；看板有 #/h 页面。
不需要口令和外网。用法：python3 hub/tests/test_v156.py
"""
import os
import sqlite3
import sys
import tempfile
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HUB_DIR, RESULTS, HubProc, check  # noqa: E402

TMP = tempfile.mkdtemp(prefix="hub-v156-")
hub = HubProc(18985, os.path.join(TMP, "a.db"))
call = hub.call
hub.beat()

# 造 14 个项目：10 个已完成、2 个已取消、2 个进行中；标题和目标里放可搜的词，还有带 % 和 _ 的
for i in range(14):
    call("POST", "/api/projects", {"id": f"p{i:02d}", "title": f"项目{i:02d}" + (" 香港夜行" if i == 3 else ""),
                                   "brief": "做一条视频" + ("，主题是 Hong_Kong 100% 实拍" if i == 5 else ""), "proposers": ["muse"]})
c = sqlite3.connect(hub.db)
for i in range(14):
    st = "done" if i < 10 else ("cancelled" if i < 12 else "running")
    c.execute("UPDATE projects SET status=?, updated_at=? WHERE id=?", (st, f"2026-11-{10 + i:02d}T10:00:00Z", f"p{i:02d}"))
c.commit()
c.close()

# ---- A 首页的“已结束”仍只摆 8 个，但总数告诉你，并有入口
s, ov = call("GET", "/api/overview")
closed_in_ov = [p for p in ov["projects"] if p["status"] in ("done", "cancelled")]
check("A1 总览带已结束总数（12），不再让人以为只有 8 个", s == 200 and ov["closed_total"] == 12, str(ov.get("closed_total")))
html = open(os.path.join(HUB_DIR, "ui.html"), encoding="utf-8").read()
script = html[html.index("<script>") + 8:html.rindex("</script>")]
check("A2 首页有“历史项目”按钮和“查看全部历史项目”链接",
      '"历史项目"' in script and "查看全部历史项目" in script and '"#/h"' in script)
check("A3 看板有 #/h 页面（搜索、状态筛选、类型、再看 30 个），并且 6 秒自动刷新不会冲掉它",
      "function vHistory()" in script and 'r.page === "h" ? vHistory()' in script and '再看 30 个' in script
      and '["r", "t", "h"].includes(route().page)' in script)

# ---- B 历史接口：全部项目都翻得出来，分页
s, j = call("GET", "/api/projects/history?limit=5")
check("B1 默认列全部项目，按最后动的时间倒序，带总数", s == 200 and j["total"] == 14 and [p["id"] for p in j["projects"]] == ["p13", "p12", "p11", "p10", "p09"], str(j)[:300])
check("B2 各状态的数量一起给（做分页签用）", j["counts"] == {"all": 14, "open": 2, "done": 10, "cancelled": 2}, str(j["counts"]))
s, j2 = call("GET", "/api/projects/history?limit=5&offset=10")
check("B3 翻页：offset=10 拿到最早的 4 个，没有重复也没有漏", s == 200 and [p["id"] for p in j2["projects"]] == ["p03", "p02", "p01", "p00"], str(j2)[:200])
seen = []
for off in (0, 5, 10):
    seen += [p["id"] for p in call("GET", f"/api/projects/history?limit=5&offset={off}")[1]["projects"]]
check("B4 三页合起来正好是 14 个不同的项目（比首页的 8 个多）", len(seen) == 14 and len(set(seen)) == 14)

# ---- C 筛选和搜索
s, j = call("GET", "/api/projects/history?status=done&limit=50")
check("C1 只看已完成：10 个", j["total"] == 10 and all(p["status"] == "done" for p in j["projects"]))
s, j = call("GET", "/api/projects/history?status=cancelled")
check("C2 只看已取消：p11、p10", [p["id"] for p in j["projects"]] == ["p11", "p10"], str(j)[:200])
s, j = call("GET", "/api/projects/history?status=open")
check("C3 只看进行中：2 个", j["total"] == 2 and {p["id"] for p in j["projects"]} == {"p12", "p13"})
s, j = call("GET", "/api/projects/history?q=" + quote("香港夜行"))
check("C4 搜标题：找到 p03", [p["id"] for p in j["projects"]] == ["p03"], str(j)[:200])
s, j = call("GET", "/api/projects/history?q=Hong_Kong")
check("C5 搜目标里的词（带下划线）：只找到 p05，下划线不当通配符", [p["id"] for p in j["projects"]] == ["p05"], str(j)[:200])
s, j = call("GET", "/api/projects/history?q=100%25")
check("C6 搜带 % 的词：只找到 p05，不会匹配全部", [p["id"] for p in j["projects"]] == ["p05"], str(j)[:200])
s, j = call("GET", "/api/projects/history?q=p07")
check("C7 搜项目号", [p["id"] for p in j["projects"]] == ["p07"], str(j)[:200])
s, j = call("GET", "/api/projects/history?q=" + quote("没有这个词"))
check("C8 搜不到：空列表，不报错", s == 200 and j["projects"] == [] and j["total"] == 0)
s, j = call("GET", "/api/projects/history?status=done&q=" + quote("项目0"))
check("C9 搜索和状态可以一起用", s == 200 and j["total"] == 10 and all(p["id"] < "p10" for p in j["projects"]), str(j)[:200])

# ---- D 参数检查和权限
check("D1 status 乱写：400", call("GET", "/api/projects/history?status=oops")[0] == 400)
check("D2 offset 不是整数：400", call("GET", "/api/projects/history?offset=abc")[0] == 400)
s, j = call("GET", "/api/projects/history?limit=9999&offset=-5")
check("D3 limit 超过上限按 50 算，offset 为负按 0 算", s == 200 and j["limit"] == 50 and j["offset"] == 0, str(j)[:120])
check("D4 只给用户本人：agent 看不了（403）", call("GET", "/api/projects/history", who="muse")[0] == 403)
check("D5 /api/projects/history 没有被当成项目号去查", call("GET", "/api/projects/history")[0] == 200)
s, one = call("GET", "/api/projects/p03")
check("D6 历史里的项目点进去能打开（项目页照旧）", s == 200 and one["project"]["id"] == "p03")

# ---- E 一步的完整过程（时间线）：点进历史项目后，每一步都能看到发生过什么
call("POST", "/api/tasks", {"id": "tl1", "title": "写旁白", "assigned_to": "muse", "spec": "写第一版旁白"})
call("POST", "/api/tasks/tl1/claim", {}, who="muse")
call("POST", "/api/tasks/tl1/progress", {"percent": 40, "note": "写了一半", "work_note": "已写 N01-N05，下一步写结尾"}, who="muse")
call("POST", "/api/files?task=tl1&name=draft.md", raw="# 旁白草稿".encode(), who="muse")
call("POST", "/api/tasks/tl1/messages", {"to_agent": "muse", "body": "结尾短一点"})
call("POST", "/api/tasks/tl1/complete", {"result": "旁白第一版全文……" + "长" * 4500}, who="muse")
call("POST", "/api/tasks/tl1/revise", {"reason": "改成更口语", "reopen": True})
call("POST", "/api/tasks/tl1/claim", {}, who="muse")
call("POST", "/api/tasks/tl1/ack-revision", {"rev": 2}, who="muse")
call("POST", "/api/tasks/tl1/complete", {"result": "旁白第二版，更口语"}, who="muse")
s, tl = call("GET", "/api/tasks/tl1/timeline")
kinds = [i["kind"] for i in tl["items"]]
check("E1 过程接口给出时间线，只读", s == 200 and tl["count"] == len(tl["items"]) > 0, str(tl)[:200])
check("E2 有建立、领活、进度、留言、文件、旧要求、旧成果、交付这些环节",
      all(k in kinds for k in ("created", "claimed", "note", "message", "file", "old_spec", "old_result", "done")), str(kinds))
check("E3 按时间先后：建立在最前", kinds[0] == "created" and [i["at"] for i in tl["items"]] == sorted(i["at"] for i in tl["items"]))
note = [i for i in tl["items"] if i["kind"] == "note"][0]
check("E4 进度记录原文都在", "N01-N05" in note["text"] and note["who"] == "muse", str(note))
old = [i for i in tl["items"] if i["kind"] == "old_result"][0]
check("E5 被返工覆盖的旧成果保留着，超长的标 truncated 并只给前 4000 字",
      old["truncated"] is True and len(old["text"]) == 4000 and old["text"].startswith("旁白第一版全文"), str(old)[:150])
fi = [i for i in tl["items"] if i["kind"] == "file"][0]
check("E6 交上来的文件有文件号，未过期", fi.get("file_id") and fi["expired"] is False and "draft.md" in fi["title"], str(fi))
check("E6b 最后一条是现在这一版成果", tl["items"][-1]["kind"] == "done" and "第二版" in tl["items"][-1]["text"], str(tl["items"][-1])[:120])
check("E7 留言在里面", any(i["kind"] == "message" and "结尾短一点" in i["text"] for i in tl["items"]))
check("E8 只给用户本人：muse 看不了（403）", call("GET", "/api/tasks/tl1/timeline", who="muse")[0] == 403)
check("E9 任务号不存在：404", call("GET", "/api/tasks/nope/timeline")[0] == 404)
check("E10 看板每一步有“这一步的过程”可展开，点开才去取", "function tlBlock(t)" in script and "/timeline" in script and "这一步的过程" in script
      and "box.append(tlb)" in script)

hub.stop()
print(f"\nv1.5.6 功能测试：{RESULTS['pass']} 过，{RESULTS['fail']} 没过")
sys.exit(1 if RESULTS["fail"] else 0)
