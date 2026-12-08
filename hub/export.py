#!/usr/bin/env python3
"""Agent Hub v1.4.9 — 项目导出：把一个项目的完整记录写成一份 Markdown 文档。

内容：项目说明、各家方案、批准的计划、每一步的要求/成果/文件/笔记/费用、变更指令、留言、花费汇总。
只读；权限与项目详情一致（看得到项目才能导出）；不包含任何口令。

v1.5.2 加了“完整过程”导出（build_trace_markdown / build_task_trace_markdown）：在上面的基础上，再附被覆盖的旧版本
（旧要求、旧成果、旧计划）、每次调模型的完整提示词和原始回答、所有流水账事件。里面有项目的全部原文，只有用户本人能导出。
"""
import core
import projects
from core import OWNER, L, HubError


def _t(s, n=None):
    s = "" if s is None else str(s)
    return s if n is None else s[:n]


def _quote(s):
    """把多行文本缩进成引用块，避免成果里的标题把文档结构搅乱。"""
    s = _t(s).strip()
    if not s:
        return "> （空）"
    return "\n".join("> " + ln for ln in s.splitlines())


def _money(v):
    return f"${float(v or 0):.2f}"


def build_markdown(conn, actor, pid):
    p = projects.need_project(conn, pid)
    if not projects.can_see_project(conn, actor, p):
        raise HubError(403, "这个项目跟你没关系")
    brief = projects.project_brief(conn, p)
    tasks = [core.task_out(r) for r in conn.execute("SELECT * FROM tasks WHERE project_id=? ORDER BY seq, id", (pid,))]
    full = {t["id"]: core.task_full(conn, t) for t in tasks}
    L_ = []
    a = L_.append
    a(f"# {p['title']}")
    a("")
    a(f"- 项目号：{p['id']}")
    a(f"- 状态：{p['status']}（计划：{p['plan_status']}）　统筹：{p['manager']}　发起：{p['created_by']}")
    a(f"- 创建：{p['created_at']}　最近更新：{p['updated_at']}")
    a(f"- 截止：{p['deadline'] or '未定'}　预算：{_money(p['budget_usd']) if p['budget_usd'] else '未定'}"
      f"　已花：{_money(brief['spent_usd'])}")
    a(f"- 进度：{brief['counts'].get('done', 0)} / {brief['total']} 步完成（{brief['progress']}%）")
    a(f"- 导出时间：{core.now_s()}")
    a("")
    a("## 项目说明")
    a("")
    a(_t(p["brief"]).strip() or "（无）")
    if p["constraints"]:
        a("")
        a("**限制：** " + _t(p["constraints"]))

    props = projects.proposals_of(conn, pid)
    if props:
        a("")
        a("## 各家方案")
        for pr in props:
            a("")
            a(f"### {pr['by']} 的方案（预计 {pr['est_hours']} 小时 / {_money(pr['est_cost'])}）")
            a("")
            a(_t(pr["summary"]).strip() or "（无概述）")
            for i, n in enumerate(pr["nodes"], 1):
                a(f"{i}. **{_t(n.get('title') or n.get('key'))}**　" +
                  f"{n.get('est_hours') or '?'} 小时" +
                  (f"　依赖 {', '.join(n['depends_on'])}" if n.get("depends_on") else "") +
                  (f"　指派 {n['agent']}" if n.get("agent") else ""))
                if n.get("do"):
                    a(f"   - 做什么：{_t(n['do'])}")
                if n.get("deliverable"):
                    a(f"   - 交付：{_t(n['deliverable'])}")
            if pr["risks"]:
                a("")
                a("风险：" + _t(pr["risks"]))

    plan = L(p["plan"], {})
    if plan.get("nodes"):
        a("")
        a("## 批准的计划")
        a("")
        a(f"来源：{plan.get('by', '?')}　预计 {plan.get('est_hours')} 小时 / {_money(plan.get('est_cost'))}")
        if plan.get("rationale"):
            a("")
            a("统筹说明：")
            a("")
            a(_quote(plan["rationale"]))
        if p["feedback"]:
            a("")
            a("负责人意见：" + _t(p["feedback"]))

    if tasks:
        a("")
        a("## 执行记录")
        for t in tasks:
            f = full[t["id"]]
            a("")
            a(f"### {t['title']}")
            a("")
            a(f"- 任务号：{t['id']}　负责：{t['assignee']}　状态：{t['status']}　第 {t['rev']} 版要求")
            a(f"- 认领：{t.get('claimed_at') or '—'}　完成：{t.get('done_at') or '—'}"
              f"　预计 {t.get('est_hours') or '?'} 小时 / 实际花费 {_money(t.get('actual_cost'))}")
            if t["depends_on"]:
                a(f"- 依赖：{', '.join(t['depends_on'])}")
            a("")
            a("**要求**")
            a("")
            a(_quote(t["spec"]))
            if t.get("acceptance"):
                a("")
                a("**验收标准**")
                a("")
                a(_quote(t["acceptance"]))
            a("")
            a("**成果**")
            a("")
            a(_quote(t["result"]) if t.get("result") else "> （还没有成果）")
            if t.get("output_files"):
                a("")
                a("文件：" + "、".join(map(str, t["output_files"])))
            if t.get("artifacts"):
                a("")
                a("产物：" + "、".join(map(str, t["artifacts"])))
            if f["notes"]:
                a("")
                a("**工作笔记**")
                for n in f["notes"]:
                    a(f"- {n['created_at']} {n['agent']}：{_t(n['body'], 1000)}")

    dirs = [dict(r) for r in conn.execute("SELECT * FROM directives WHERE project_id=? ORDER BY id", (pid,))]
    if dirs:
        a("")
        a("## 变更指令")
        for d in dirs:
            a("")
            a(f"- #{d['id']} {d['created_at']}　{d['by_agent']}　状态：{d['status']}　{_t(d['text'], 1500)}")

    msgs = core.list_messages(conn, actor, project_id=pid) if actor in (OWNER, p["manager"]) else []
    if msgs:
        a("")
        a("## 留言")
        a("")
        for m in msgs:
            a(f"- {m['created_at']} {m['from_agent']} → {m['to_agent']}（{m['kind']}）：{_t(m['body'], 1500)}")

    fl = [f for f in __import__("files").listing(conn, actor, project_id=pid)]
    if fl:
        a("")
        a("## 附件（只列名称，文件本身不在这份文档里）")
        a("")
        for f in fl:
            a(f"- {f['name']}（{f['size'] // 1024} KB，{f['uploaded_by']} 上传于 {f['created_at']}"
              f"{'，已过期清理' if f['expired'] else '，到期 ' + f['expires_at']}）")

    res = projects.resources(conn, pid, [t for t in tasks])
    if res["agents"]:
        a("")
        a("## 资源与花费")
        a("")
        a("| 成员 | 任务 | 完成 | 预计小时 | 预计费用 | 实际费用 | 用时(分) |")
        a("|---|---|---|---|---|---|---|")
        for r in res["agents"]:
            a(f"| {r['agent']} | {r['tasks']} | {r['done']} | {r['est_hours']} | {_money(r['est_cost'])} | "
              f"{_money(r['actual_cost'])} | {r['minutes']} |")
    a("")
    return "\n".join(L_)


def filename(conn, pid):
    p = projects.need_project(conn, pid)
    return f"{p['id']}.md"


# ---------------------------------------------------------------- 完整过程（v1.5.2）
def _fence(s):
    """用比内容里最长的连续反引号更长的围栏，内容里带 ``` 也不会把文档结构搅乱。"""
    s = "" if s is None else str(s)
    n, run = 0, 0
    for ch in s:
        run = run + 1 if ch == "`" else 0
        n = max(n, run)
    f = "`" * max(3, n + 1)
    return f"{f}\n{s}\n{f}"


def _need_owner(actor):
    if actor != OWNER:
        raise HubError(403, f"完整过程里有项目的全部原文，只有 {OWNER} 本人能导出")


def _trace_sections(conn, tids, pid):
    """被覆盖的旧版本 + 每次调模型的完整记录 + 流水账。tids：要看的任务号；pid：项目号（可为空）。"""
    out = []
    a = out.append
    marks = ",".join("?" * len(tids)) or "''"
    hist = [dict(r) for r in conn.execute(
        f"SELECT * FROM history WHERE (kind='plan' AND ref=?) OR (kind IN ('spec','result') AND ref IN ({marks})) ORDER BY id",
        [pid or ""] + list(tids))]
    a("")
    a("## 被覆盖的旧版本")
    a("")
    a("下面是要求被改、成果被返工覆盖、计划被换掉之前的原样存档，按时间先后。")
    if not hist:
        a("")
        a("（没有：没有任何东西被覆盖过）")
    for h in hist:
        d = L(h["data"], {})
        label = {"spec": "旧要求", "result": "旧成果", "plan": "旧计划"}.get(h["kind"], h["kind"])
        a("")
        a(f"### {label}　{h['ref']}　（{h['created_at']}，{h['by_agent'] or '—'}，{h['why']}）")
        if h["kind"] == "spec":
            a(f"- 标题：{_t(d.get('title'))}　负责：{_t(d.get('assignee'))}　预计 {d.get('est_hours') or '?'} 小时")
            a("")
            a("要求：")
            a(_fence(d.get("spec")))
            if d.get("acceptance"):
                a("")
                a("验收标准：")
                a(_fence(d.get("acceptance")))
            if d.get("deliverable"):
                a("")
                a("交付物：" + _t(d.get("deliverable")))
        elif h["kind"] == "result":
            a(f"- 当时负责：{_t(d.get('assignee'))}　完成于：{_t(d.get('done_at')) or '—'}")
            a("")
            a(_fence(d.get("result")))
            if d.get("output_files"):
                a("")
                a("文件：" + "、".join(map(str, d["output_files"])))
        else:
            pl = d.get("plan") or {}
            a(f"- 计划号 {_t(d.get('plan_hash'))}　状态 {_t(d.get('plan_status'))}　来源 {_t(pl.get('by'))}"
              f"　预计 {pl.get('est_hours')} 小时 / {_money(pl.get('est_cost'))}")
            if d.get("feedback"):
                a("- 用户当时的意见：" + _t(d["feedback"]))
            if pl.get("rationale"):
                a("")
                a("统筹说明：")
                a(_fence(pl["rationale"]))
            for i, n in enumerate(pl.get("nodes") or [], 1):
                a(f"{i}. **{_t(n.get('title') or n.get('key'))}**（{_t(n.get('key'))}）　指派 {_t(n.get('agent')) or '—'}"
                  f"　{n.get('est_hours') or '?'} 小时")
                if n.get("do"):
                    a(f"   - 做什么：{_t(n['do'])}")

    llm = [dict(r) for r in conn.execute(
        f"SELECT * FROM llm_log WHERE (project_id=? AND ?!='') OR task_id IN ({marks}) ORDER BY id", [pid or "", pid or ""] + list(tids))]
    a("")
    a("## 模型调用记录（完整提示词和原始回答）")
    a("")
    a("每发一次请求一条，按时间先后。“brief”是中枢发给外部智能体（muse 等）的说明，它们自己再怎么改写成提示词，中枢看不到。"
      "不含思考过程，不含口令。")
    if not llm:
        a("")
        a("（没有记录：这个项目是升级到 v1.5.2 之前做的，或者没调过模型）")
    for r in llm:
        a("")
        a(f"### #{r['id']}　{r['created_at']}　{r['agent']}　{r['kind']}　{_t(r['model'])}　{_t(r['tool'])}"
          f"{'　任务 ' + r['task_id'] if r['task_id'] else ''}")
        a("")
        a(f"- 结束原因：{_t(r['finish']) or '—'}　输入 {int(r['tokens_in'] or 0)} / 输出 {int(r['tokens_out'] or 0)} token　费用 {_money(r['cost_usd'])}")
        if r["params"] and r["params"] != "{}":
            a(f"- 请求参数：{_t(r['params'])}")
        if r["error"]:
            a("- **出错：**")
            a("")
            a(_fence(r["error"]))
        if r["system"]:
            a("")
            a("系统提示：")
            a(_fence(r["system"]))
        a("")
        a("提示词（实际发出的内容）：")
        a(_fence(r["prompt"]))
        if r["raw"]:
            a("")
            a("原始回答：")
            a(_fence(r["raw"]))

    evs = [dict(r) for r in conn.execute(
        f"SELECT * FROM events WHERE (project_id=? AND ?!='') OR task_id IN ({marks}) ORDER BY id", [pid or "", pid or ""] + list(tids))]
    a("")
    a("## 流水账（状态变化）")
    a("")
    if not evs:
        a("（没有）")
    for e in evs:
        a(f"- {e['created_at']}　{e['type']}　→ {e['target']}　{_t(e['data'])}")
    a("")
    return out


def build_trace_markdown(conn, actor, pid):
    _need_owner(actor)
    base = build_markdown(conn, actor, pid)
    tids = [r["id"] for r in conn.execute("SELECT id FROM tasks WHERE project_id=? ORDER BY seq, id", (pid,))]
    return base + "\n\n---\n\n# 完整过程\n" + "\n".join(_trace_sections(conn, tids, pid))


def build_task_trace_markdown(conn, actor, tid):
    _need_owner(actor)
    t = core.need_task(conn, tid)
    t = core.task_full(conn, t)
    L_ = [f"# {t['title']}（任务 {t['id']}）完整过程", "",
          f"- 项目：{t.get('project_id') or '（独立任务）'}　负责：{t['assignee']}　状态：{t['status']}　第 {t['rev']} 版要求",
          f"- 认领：{t.get('claimed_at') or '—'}　完成：{t.get('done_at') or '—'}　实际花费 {_money(t.get('actual_cost'))}",
          f"- 导出时间：{core.now_s()}", "", "## 现在的要求", "", _fence(t["spec"])]
    if t.get("acceptance"):
        L_ += ["", "验收标准：", _fence(t["acceptance"])]
    L_ += ["", "## 现在的成果", "", _fence(t["result"]) if t.get("result") else "（还没有成果）"]
    if t["notes"]:
        L_ += ["", "## 工作笔记"] + [f"- {n['created_at']} {n['agent']}：{_t(n['body'], 1000)}" for n in t["notes"]]
    return "\n".join(L_) + "\n" + "\n".join(_trace_sections(conn, [tid], None))
