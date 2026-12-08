#!/usr/bin/env python3
"""Agent Hub v1.4 — 项目层：多方方案、计划、分配、日程、变更指令、推进循环。

全是确定性规则，不调任何模型。Claude 的输出（chief.py）进到这里时一律当成不可信数据：
先过 validate_nodes / validate_changes，再等用户本人批准，才会变成任务。
"""
import hashlib
from datetime import timedelta

import core
from core import (CHIEF, OWNER, HubError, J, L, emit, get_agent, get_project_row, get_task, insert_task,
                  iso, now, now_s, parse_t, s_id, s_list, s_num, s_str, task_out)

PROPOSE_MIN = core.env_int("HUB_PROPOSE_MIN", 20)
MAX_NODES = core.env_int("HUB_MAX_NODES", 60)
STALL_HOURS = core.env_int("HUB_STALL_HOURS", 12)
DIGEST_HOUR = core.env_int("HUB_DIGEST_HOUR", 8)
P_STATUSES = ("proposing", "awaiting_approval", "running", "paused", "done", "cancelled")


# ---------------------------------------------------------------- 方案节点校验
def validate_nodes(conn, nodes, need_agent=False):
    """方案 / 计划的节点表。任何来源（agent、Claude、看板）都走这一个口子。
    返回规范化后的节点；不合规抛 400。"""
    if not isinstance(nodes, list) or not (1 <= len(nodes) <= MAX_NODES):
        raise HubError(400, f"nodes 得是 1 到 {MAX_NODES} 个节点的列表")
    out, keys = [], set()
    for i, n in enumerate(nodes):
        if not isinstance(n, dict):
            raise HubError(400, f"第 {i + 1} 个节点不是对象")
        key = n.get("key")
        if not isinstance(key, str) or not core.KEY_RE.match(key):
            raise HubError(400, f"第 {i + 1} 个节点的 key 不合规（字母数字、-、_，最长 24 位）")
        if key in keys:
            raise HubError(400, f"节点 key 重复：{key}")
        keys.add(key)
        typ = n.get("type") or "work"
        if typ not in ("work", "approval"):
            raise HubError(400, f"节点 {key} 的 type 只能是 work 或 approval")
        agent = n.get("agent") or n.get("suggested_agent") or ""
        dropped = ""
        if typ == "approval":
            agent = OWNER
        if agent:
            a = get_agent(conn, agent) if isinstance(agent, str) else None
            if not a or a["kind"] == "provider":
                if need_agent:
                    raise HubError(400, f"节点 {key} 的 agent 不认识或不能接活：{agent}")
                dropped, agent = str(agent)[:40], ""
        elif need_agent:
            raise HubError(400, f"节点 {key} 还没分配给谁")
        out.append({
            "key": key, "type": typ,
            "title": s_str(n.get("title"), f"节点 {key} 的 title", 120, required=True),
            "do": s_str(n.get("do"), f"节点 {key} 的 do", 4000),
            "agent": agent, "role": s_str(n.get("role"), "role", 60),
            "capability": s_list(n.get("capability"), "capability", 8, 40),
            "depends_on": s_list(n.get("depends_on"), "depends_on", 30, 24),
            "est_hours": s_num(n.get("est_hours"), "est_hours", 0, 2000, 1),
            "est_cost": s_num(n.get("est_cost") if n.get("est_cost") is not None else n.get("est_cost_usd"),
                              "est_cost", 0, 100000),
            "deliverable": s_str(n.get("deliverable"), "deliverable", 1000),
            "acceptance": s_str(n.get("acceptance"), "acceptance", 2000),
            "tools": s_list(n.get("tools"), "tools", 8, 40),
            "requires": s_list(n.get("requires"), "requires", 10, 200),
            "needs_approval": n.get("needs_approval") is True,
            "why": (f"原方案写的 {dropped} 不能当负责人，中枢按能力登记改派。" if dropped else "")
            + s_str(n.get("why"), "why", 500),
        })
    for n in out:
        for d in n["depends_on"]:
            if d not in keys or d == n["key"]:
                raise HubError(400, f"节点 {n['key']} 依赖了不存在的节点 {d}")
    # 判环：拓扑排序
    indeg = {n["key"]: len(n["depends_on"]) for n in out}
    kids = {}
    for n in out:
        for d in n["depends_on"]:
            kids.setdefault(d, []).append(n["key"])
    q = [k for k, v in indeg.items() if v == 0]
    seen = 0
    while q:
        k = q.pop()
        seen += 1
        for c in kids.get(k, []):
            indeg[c] -= 1
            if indeg[c] == 0:
                q.append(c)
    if seen != len(out):
        raise HubError(400, "节点之间的依赖成环了")
    return out


# ---------------------------------------------------------------- 能力匹配与分配
def skill_score(conn, a, caps):
    """0 到 5 分。先看登记的熟练度，再看能力关键词，最后按实际交付记录修正。"""
    if not caps:
        return 2.5
    words = list(a["capabilities"]) + [s for b in a["bots"] if isinstance(b, dict) for s in (b.get("skills") or [])]
    total = 0.0
    for c in caps:
        cl, best = c.lower(), 0.0
        for k, v in a["skills"].items():
            kl = str(k).lower()
            if kl == cl or kl in cl or cl in kl:
                try:
                    best = max(best, float(v))
                except (TypeError, ValueError):
                    pass
        if best == 0 and any(cl in str(w).lower() or str(w).lower() in cl for w in words):
            best = 2.5
        r = conn.execute("SELECT done, failed, reworked FROM skill_stats WHERE agent=? AND skill=?",
                         (a["name"], c)).fetchone()
        if r and (r["done"] + r["failed"]) >= 3:
            rate = (r["done"] - 0.5 * r["reworked"]) / (r["done"] + r["failed"])
            best *= 0.6 + 0.4 * max(0.0, min(1.0, rate))
        total += best
    return total / len(caps)


def hourly(a):
    try:
        return float((a.get("cost") or {}).get("usd_per_hour") or 0)
    except (TypeError, ValueError):
        return 0.0


def tool_cost(conn, tools):
    c = 0.0
    for name in tools:
        p = get_agent(conn, name)
        if p and p["kind"] == "provider":
            try:
                c += float(p["cost"].get("usd_per_task") or 0)
            except (TypeError, ValueError):
                pass
    return c


HANDOFF_BONUS = 0.8  # 同一家接着做前一步，评分加这么多


def rank_agents(conn, caps, est_hours=1, prefer="", bot_role=True, sticky=()):
    rows = [core.agent_out(r) for r in conn.execute("SELECT * FROM agents WHERE kind IN ('agent','chief')")]
    out = []
    for a in rows:
        if (a["kind"] == "chief" or a.get("internal")) and not a["online"]:
            continue  # 内部执行的（claude、deepseek）没配好就别分活给它
        sk = skill_score(conn, a, caps)
        cost = hourly(a) * (est_hours or 1)
        # 交接有代价：每换一家，就多一次“等对方醒来”和“重新读上下文”。能留在同一家做完的，加分
        score = (sk + (0.5 if a["online"] else 0) + (1.0 if prefer == a["name"] else 0) - min(1.5, cost / 5)
                 + (HANDOFF_BONUS if a["name"] in sticky else 0) - min(0.6, int(a.get("latency_min") or 0) / 60))
        role = ""
        if bot_role:
            for b in a["bots"]:
                if isinstance(b, dict) and any(c.lower() in " ".join(map(str, b.get("skills") or [])).lower()
                                               for c in caps):
                    role = str(b.get("name") or "")[:60]
                    break
        out.append({"name": a["name"], "score": round(score, 2), "skill": round(sk, 2), "online": a["online"],
                    "est_cost": round(cost, 2), "role": role})
    out.sort(key=lambda d: (-d["score"], d["name"]))
    return out


def assign_nodes(conn, nodes):
    """给没分配的节点挑人、补成本估算。已经指了人的不动。
    前面步骤（depends_on）已经落在谁手上，就优先留给谁：能一家做到底就不换人。"""
    who_by_key = {n["key"]: n["agent"] for n in nodes if n.get("agent")}
    for n in nodes:
        if n["type"] == "approval":
            n["agent"] = OWNER
            who_by_key[n["key"]] = OWNER
            continue
        if not n["agent"]:
            sticky = {who_by_key[d] for d in n["depends_on"] if who_by_key.get(d) not in (None, OWNER)}
            ranked = rank_agents(conn, n["capability"], n["est_hours"], n.get("suggested_agent", ""), sticky=sticky)
            if not ranked:
                raise HubError(409, "现在没有能接活的 agent（都没接入中枢）")
            n["agent"] = ranked[0]["name"]
            if n["agent"] in sticky:
                n["why"] = (n["why"] + "沿用上一步的负责人，省一次交接。")[:600]
            n["role"] = n["role"] or ranked[0]["role"]
            n["why"] = (n["why"] + f"能力匹配 {ranked[0]['skill']} 分，预计成本 ${ranked[0]['est_cost']}")[:600]
        who_by_key[n["key"]] = n["agent"]
        if n["est_cost"] is None:
            a = get_agent(conn, n["agent"]) or {}
            n["est_cost"] = round(hourly(a) * (n["est_hours"] or 1) + tool_cost(conn, n["tools"]), 2)
    return nodes


def plan_hash(nodes):
    return hashlib.sha256(J(nodes).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- 项目
def create_project(conn, actor, b):
    if actor != OWNER:
        raise HubError(403, f"立项只能 {OWNER} 本人来")
    title = s_str(b.get("title"), "title", 200, required=True)
    brief = s_str(b.get("brief"), "brief", 20000, required=True)
    pid = s_id(b["id"]) if b.get("id") else core.new_id("p")
    if get_project_row(conn, pid):
        raise HubError(409, f"项目 {pid} 已经有了")
    manager = s_str(b.get("manager"), "manager", 32, default=CHIEF) or CHIEF
    m = get_agent(conn, manager)
    if not m or m["kind"] not in ("agent", "chief") or manager in core.WORKERS:
        raise HubError(400, f"manager 不认识：{manager}")
    want = b.get("proposers")
    # 内部执行的 agent（deepseek 等）也可以勾：它们不会自己来交方案，由中枢用它们的模型替它们写（chief.worker_propose）
    workers = [core.agent_out(r) for r in conn.execute("SELECT * FROM agents WHERE kind IN ('agent','chief')")]
    if want is None:
        proposers = [CHIEF]  # 接口不传这一项：只让统筹出方案；想听别家的主意，立项时勾上他们（多一家多一次等待和消耗）
    else:
        names = {a["name"] for a in workers}
        proposers = [x for x in s_list(want, "proposers", 12, 32) if x in names]
        if not proposers:
            proposers = [CHIEF]  # 一个都没勾：统筹出，免得没人出
    # 勾了谁就请谁。统筹（claude）不再被强行加进来：它默认只当大脑（综合计划、分析变更），出方案要花 token，想让它出就勾上。
    # 没人交方案时由 chief.tick 在截止时间兜底，项目不会卡死。
    mins = s_num(b.get("propose_minutes"), "propose_minutes", 0, 1440, PROPOSE_MIN)
    autonomy = b.get("autonomy") or "gated"
    if autonomy not in ("gated", "high"):
        raise HubError(400, "autonomy 只能是 gated（发布类步骤逐个放行）或 high（批了计划就一路做完）")
    conn.execute(
        "INSERT INTO projects (id, title, brief, status, created_by, manager, deadline, budget_usd, constraints,"
        " autonomy, proposers, propose_deadline, created_at, updated_at, last_progress_at)"
        " VALUES (?,?,?, 'proposing', ?,?,?,?,?,?,?,?,?,?,?)",
        (pid, title, brief, actor, manager, s_str(b.get("deadline"), "deadline", 40) or None,
         s_num(b.get("budget_usd"), "budget_usd", 0, 1e7), s_str(b.get("constraints"), "constraints", 4000),
         autonomy, J(proposers), iso(now() + timedelta(minutes=mins)), now_s(), now_s(), now_s()))
    emit(conn, [p for p in proposers if p != CHIEF], "project.proposal_requested",
         {"project_id": pid, "title": title, "brief": brief[:6000], "constraints": b.get("constraints") or "",
          "deadline": b.get("deadline") or "", "budget_usd": b.get("budget_usd"),
          "reply_by": iso(now() + timedelta(minutes=mins)),
          "how": "POST /api/projects/<id>/proposals，body: {summary, nodes:[{key,title,do,capability,depends_on,"
                 "est_hours,est_cost,deliverable,suggested_agent,tools,requires,needs_approval}], risks}"},
         None, pid)
    return {"project_id": pid, "proposers": proposers}


def need_project(conn, pid):
    p = get_project_row(conn, pid)
    if not p:
        raise HubError(404, "project not found")
    return p


def can_see_project(conn, actor, p):
    if actor in (OWNER, p["manager"], p["created_by"]) or actor in L(p["proposers"], []):
        return True
    return bool(conn.execute("SELECT 1 FROM tasks WHERE project_id=? AND assignee=? LIMIT 1",
                             (p["id"], actor)).fetchone())


def add_proposal(conn, actor, pid, b, source=""):
    p = need_project(conn, pid)
    if p["status"] != "proposing":
        raise HubError(409, f"项目现在是 {p['status']}，不再收方案")
    if actor not in L(p["proposers"], []) and actor != OWNER:
        raise HubError(403, "这个项目没请你出方案")
    nodes = validate_nodes(conn, b.get("nodes"))
    summary = s_str(b.get("summary"), "summary", 4000)
    risks = s_str(b.get("risks"), "risks", 4000)
    conn.execute("INSERT INTO proposals (project_id, by_agent, summary, nodes, risks, source, created_at)"
                 " VALUES (?,?,?,?,?,?,?) ON CONFLICT(project_id, by_agent) DO UPDATE SET summary=excluded.summary,"
                 " nodes=excluded.nodes, risks=excluded.risks, source=excluded.source, created_at=excluded.created_at",
                 (pid, actor, summary, J(nodes), risks, source, now_s()))
    conn.execute("UPDATE projects SET updated_at=? WHERE id=?", (now_s(), pid))
    emit(conn, [OWNER], "project.proposal_received", {"project_id": pid, "title": p["title"], "by": actor,
                                                      "nodes": len(nodes)}, None, pid)
    return {"project_id": pid, "by": actor, "nodes": len(nodes)}


def proposals_of(conn, pid):
    out = []
    for r in conn.execute("SELECT * FROM proposals WHERE project_id=? ORDER BY id", (pid,)):
        nodes = L(r["nodes"], [])
        out.append({"id": r["id"], "by": r["by_agent"], "summary": r["summary"], "risks": r["risks"],
                    "source": r["source"], "nodes": nodes, "created_at": r["created_at"],
                    "est_hours": round(sum(n.get("est_hours") or 0 for n in nodes), 1),
                    "est_cost": round(sum(n.get("est_cost") or 0 for n in nodes), 2)})
    return out


def set_plan(conn, pid, nodes, by, rationale="", based_on=(), source=""):
    """把一份节点表定成待批计划。谁提的都一样：先校验、再补分配、再等用户批。"""
    p = need_project(conn, pid)
    if p["status"] not in ("proposing", "awaiting_approval"):
        raise HubError(409, f"项目现在是 {p['status']}，不能再换计划（要改就用变更指令）")
    nodes = assign_nodes(conn, validate_nodes(conn, nodes))
    nodes = validate_nodes(conn, nodes, need_agent=True)
    h = plan_hash(nodes)
    plan = {"nodes": nodes, "rationale": s_str(rationale, "rationale", 6000), "based_on": list(based_on)[:10],
            "by": by, "source": source, "at": now_s(),
            "est_hours": round(sum(n["est_hours"] or 0 for n in nodes), 1),
            "est_cost": round(sum(n["est_cost"] or 0 for n in nodes), 2)}
    old_plan = L(p["plan"], {})
    if old_plan.get("nodes"):  # 重新综合 / 用户改计划：被换掉的那一版，连同当时的负责人意见一起存档
        core.snapshot(conn, "plan", pid, pid, 0, by, "被新计划替换前的一版",
                      {"plan": old_plan, "plan_hash": p["plan_hash"], "plan_status": p["plan_status"], "feedback": p["feedback"]})
    conn.execute("UPDATE projects SET plan=?, plan_hash=?, plan_status='draft', status='awaiting_approval',"
                 " feedback='', updated_at=? WHERE id=?", (J(plan), h, now_s(), pid))
    emit(conn, [OWNER], "project.plan_ready",
         {"project_id": pid, "title": p["title"], "by": by, "nodes": len(nodes), "est_hours": plan["est_hours"],
          "est_cost": plan["est_cost"], "plan_hash": h}, None, pid)
    return {"project_id": pid, "plan_hash": h, "plan": plan}


def choose_proposal(conn, actor, pid, b):
    if actor != OWNER:
        raise HubError(403, f"选方案只能 {OWNER} 本人来")
    r = conn.execute("SELECT * FROM proposals WHERE project_id=? AND id=?", (pid, b.get("proposal_id"))).fetchone()
    if not r:
        raise HubError(404, "proposal not found")
    return set_plan(conn, pid, L(r["nodes"], []), actor, f"{OWNER} 直接选用了 {r['by_agent']} 的方案",
                    [r["by_agent"]], "manual")


def edit_plan(conn, actor, pid, b):
    if actor != OWNER:
        raise HubError(403, f"改计划只能 {OWNER} 本人来")
    p = need_project(conn, pid)
    old = L(p["plan"], {})
    return set_plan(conn, pid, b.get("nodes"), actor, old.get("rationale", "") + f"\n（{OWNER} 手动改过）",
                    old.get("based_on", []), "manual")


def approve_plan(conn, actor, pid, b):
    """只有用户本人能批；必须带上他看到的那一版的 plan_hash，防止批的不是看的那份。"""
    if actor != OWNER:
        raise HubError(403, f"批计划只能 {OWNER} 本人来")
    p = need_project(conn, pid)
    if p["status"] != "awaiting_approval" or p["plan_status"] != "draft":
        raise HubError(409, "这个项目现在没有待批的计划")
    if not isinstance(b.get("approved"), bool):
        raise HubError(400, "approved 必填（true / false）")
    if not b["approved"]:
        fb = s_str(b.get("feedback") if b.get("feedback") is not None else b.get("note"), "feedback", 4000)
        conn.execute("UPDATE projects SET plan_status='rejected', status='proposing', feedback=?, propose_deadline=?,"
                     " updated_at=? WHERE id=?", (fb, now_s(), now_s(), pid))
        return {"project_id": pid, "plan_status": "rejected"}
    if b.get("plan_hash") != p["plan_hash"]:
        raise HubError(409, "计划在你看过之后又变了，刷新看最新一版再批", plan_hash=p["plan_hash"])
    nodes = validate_nodes(conn, L(p["plan"], {}).get("nodes"), need_agent=True)
    materialize(conn, p, nodes)
    conn.execute("UPDATE projects SET plan_status='approved', status='running', last_progress_at=?, updated_at=?"
                 " WHERE id=?", (now_s(), now_s(), pid))
    core.release_ready(conn, pid)
    return {"project_id": pid, "plan_status": "approved"}


def materialize(conn, p, nodes):
    pid = p["id"]
    ids = {n["key"]: f"{pid}-{n['key']}" for n in nodes}
    for i, n in enumerate(nodes):
        deps = [ids[d] for d in n["depends_on"]]
        # 负责人自己要做的步骤不需要再“放行”一次（自己批准自己没有意义）
        gate = n["type"] == "work" and n["agent"] != OWNER and p["autonomy"] != "high" and (
            n["needs_approval"] or core.needs_gate(n["title"], n["do"], n["capability"]))
        if gate:
            gid = f"{ids[n['key']]}.ok"
            insert_task(conn, tid=gid, project_id=pid, key="", title=f"放行：{n['title']}"[:200],
                        spec=f"这一步涉及发布 / 花钱 / 对外发送。上游产出看完没问题再放行给 {n['agent']}。\n\n{n['do']}",
                        type_="approval", assignee=OWNER, role="", status="waiting", depends_on=deps,
                        created_by=p["manager"], seq=i * 2, est_hours=0.25)
            deps = [gid]
        insert_task(conn, tid=ids[n["key"]], project_id=pid, key=n["key"], title=n["title"], spec=n["do"],
                    type_=n["type"], assignee=n["agent"], role=n["role"], status="waiting", depends_on=deps,
                    created_by=p["manager"], capability=n["capability"], acceptance=n["acceptance"],
                    deliverable=n["deliverable"], tools=n["tools"], requires=n["requires"],
                    est_hours=n["est_hours"], est_cost=n["est_cost"], seq=i * 2 + 1)


def project_control(conn, actor, pid, action, b):
    if actor != OWNER:
        raise HubError(403, f"暂停、恢复、取消项目只能 {OWNER} 本人来")
    p = need_project(conn, pid)
    if action == "pause":
        if p["status"] != "running":
            raise HubError(409, f"项目现在是 {p['status']}，没法暂停")
        conn.execute("UPDATE projects SET status='paused', updated_at=? WHERE id=?", (now_s(), pid))
    elif action == "resume":
        if p["status"] != "paused":
            raise HubError(409, f"项目现在是 {p['status']}，没在暂停")
        bud = s_num(b.get("budget_usd"), "budget_usd", 0, 1e7)
        flags = L(p["flags"], {})
        if bud is not None:
            flags.pop("budget_100", None)
            flags.pop("budget_80", None)
        conn.execute("UPDATE projects SET status='running', budget_usd=COALESCE(?, budget_usd), flags=?,"
                     " last_progress_at=?, updated_at=? WHERE id=?", (bud, J(flags), now_s(), now_s(), pid))
        core.release_ready(conn, pid)
    elif action == "cancel":
        conn.execute("UPDATE projects SET status='cancelled', updated_at=? WHERE id=?", (now_s(), pid))
        for r in conn.execute("SELECT * FROM tasks WHERE project_id=? AND status NOT IN ('done','cancelled')",
                              (pid,)).fetchall():
            core.release_locks(conn, r["id"])
            conn.execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE id=?", (now_s(), r["id"]))
            if r["status"] in ("pending", "doing") and r["type"] == "work":
                emit(conn, [r["assignee"]], "task.cancelled", {"task_id": r["id"], "title": r["title"], "by": actor},
                     r["id"], pid)
    elif action == "requires":
        flags = L(p["flags"], {})
        done = set(flags.get("requires_done") or [])
        item = s_str(b.get("item"), "item", 200, required=True)
        done.add(item) if b.get("done") is not False else done.discard(item)
        flags["requires_done"] = sorted(done)
        conn.execute("UPDATE projects SET flags=? WHERE id=?", (J(flags), pid))
    return {"project_id": pid, "status": need_project(conn, pid)["status"]}


# ---------------------------------------------------------------- 变更指令
OPS = ("revise", "cancel", "add", "reassign", "message", "pause", "resume")


def validate_changes(conn, pid, changes):
    """变更集：Claude 分析出来的、或用户手写的，都先过这里。只认项目里真实存在的任务。"""
    if not isinstance(changes, list) or len(changes) > 40:
        raise HubError(400, "changes 得是最多 40 条的列表")
    tids = {r["id"] for r in conn.execute("SELECT id FROM tasks WHERE project_id=?", (pid,))}
    out, new_keys = [], set()
    for i, c in enumerate(changes):
        if not isinstance(c, dict) or c.get("op") not in OPS:
            raise HubError(400, f"第 {i + 1} 条变更的 op 只能是 {' / '.join(OPS)}")
        op = c["op"]
        o = {"op": op, "reason": s_str(c.get("reason"), "reason", 1000)}
        if op in ("revise", "cancel", "reassign", "pause", "resume"):
            if c.get("task_id") not in tids:
                raise HubError(400, f"第 {i + 1} 条变更指的任务不在这个项目里：{c.get('task_id')}")
            o["task_id"] = c["task_id"]
        if op == "revise":
            for k, mx in (("title", 200), ("spec", 20000), ("acceptance", 4000), ("deliverable", 1000)):
                if c.get(k) is not None:
                    o[k] = s_str(c[k], k, mx)
            if c.get("est_hours") is not None:
                o["est_hours"] = s_num(c["est_hours"], "est_hours", 0, 2000)
            o["reopen"] = c.get("reopen") is True
            if len(o) <= 4 and not o["reason"]:
                raise HubError(400, f"第 {i + 1} 条 revise 没说改什么")
        elif op == "reassign":
            a = get_agent(conn, c.get("agent") or "")
            if not a or a["kind"] not in ("agent", "chief"):
                raise HubError(400, f"第 {i + 1} 条 reassign 的 agent 不认识：{c.get('agent')}")
            o["agent"] = a["name"]
        elif op == "add":
            key = c.get("key")
            if not isinstance(key, str) or not core.KEY_RE.match(key) or key in new_keys \
                    or f"{pid}-{key}" in tids:
                raise HubError(400, f"第 {i + 1} 条 add 的 key 不合规或重复：{key}")
            new_keys.add(key)
            a = get_agent(conn, c.get("agent") or "")
            if not a or a["kind"] not in ("agent", "chief"):
                raise HubError(400, f"第 {i + 1} 条 add 的 agent 不认识：{c.get('agent')}")
            do = s_str(c.get("do"), "do", 4000)
            if len(do) < 6:
                raise HubError(400, f"第 {i + 1} 条 add（{key}）的 do 是空的或太短：新增任务必须写完整任务书（做什么、交什么、怎么算做完），执行者只看这一段")
            o.update(key=key, agent=a["name"], title=s_str(c.get("title"), "title", 200, required=True),
                     do=do, role=s_str(c.get("role"), "role", 60),
                     acceptance=s_str(c.get("acceptance"), "acceptance", 4000),
                     deliverable=s_str(c.get("deliverable"), "deliverable", 1000),
                     capability=s_list(c.get("capability"), "capability", 8, 40),
                     est_hours=s_num(c.get("est_hours"), "est_hours", 0, 2000, 1),
                     depends_on=s_list(c.get("depends_on"), "depends_on", 30, 64),
                     before=s_list(c.get("before"), "before", 30, 64))
        elif op == "message":
            if not core.is_worker(conn, c.get("to") or ""):
                raise HubError(400, f"第 {i + 1} 条 message 的收件人不认识：{c.get('to')}")
            o.update(to=c["to"], body=s_str(c.get("body"), "body", 4000, required=True))
        out.append(o)
    for o in out:
        if o["op"] == "add":
            for d in o["depends_on"] + o["before"]:
                if d not in tids and d not in new_keys:
                    raise HubError(400, f"add {o['key']} 引用了不存在的任务：{d}")
    return out


def create_directive(conn, actor, pid, b):
    """用户中途改主意。带 changes 就是手写的变更集，直接待确认；
    只有一句话就先存着，等 Claude（或兜底规则）分析出影响哪些任务。"""
    if actor != OWNER:
        raise HubError(403, f"变更指令只能 {OWNER} 本人下")
    p = need_project(conn, pid)
    if p["status"] not in ("running", "paused"):
        raise HubError(409, f"项目现在是 {p['status']}，还没开工或已经结束")
    text = s_str(b.get("text"), "text", 4000, required=True)
    tid = b.get("task_id")
    if tid and not conn.execute("SELECT 1 FROM tasks WHERE id=? AND project_id=?", (tid, pid)).fetchone():
        raise HubError(400, "task_id 不在这个项目里")
    status, changes = "received", []
    if b.get("changes") is not None:
        changes, status = validate_changes(conn, pid, b["changes"]), "proposed"
    cur = conn.execute("INSERT INTO directives (project_id, task_id, by_agent, text, status, changes, source,"
                       " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                       (pid, tid, actor, text, status, J(changes), "manual" if changes else "", now_s(), now_s()))
    return {"directive_id": cur.lastrowid, "status": status}


def propose_changes(conn, did, changes, analysis, source):
    d = conn.execute("SELECT * FROM directives WHERE id=?", (did,)).fetchone()
    if not d or d["status"] != "received":
        return
    changes = validate_changes(conn, d["project_id"], changes)
    conn.execute("UPDATE directives SET status='proposed', changes=?, analysis=?, source=?, updated_at=? WHERE id=?",
                 (J(changes), s_str(analysis, "analysis", 6000), source, now_s(), did))
    p = need_project(conn, d["project_id"])
    emit(conn, [OWNER], "directive.proposed",
         {"project_id": p["id"], "title": p["title"], "directive_id": did, "text": d["text"][:300],
          "changes": len(changes), "analysis": analysis[:600]}, d["task_id"], p["id"])


def fallback_changes(conn, d):
    """没有 Claude 时的兜底：点名了任务就直接改那个任务的要求；没点名就只能把话带给在干活的人。"""
    if d["task_id"]:
        t = get_task(conn, d["task_id"])
        return ([{"op": "revise", "task_id": t["id"], "reason": d["text"], "reopen": t["status"] == "done"}],
                "没接 Claude，按你点的任务直接改要求。影响到别的任务的话，请在看板上逐个改。")
    rows = conn.execute("SELECT DISTINCT assignee FROM tasks WHERE project_id=? AND status IN ('pending','doing')"
                        " AND type='work'", (d["project_id"],)).fetchall()
    return ([{"op": "message", "to": r["assignee"], "body": f"【{OWNER} 的变更指令】{d['text']}"} for r in rows
             if r["assignee"] != CHIEF and r["assignee"] not in core.WORKERS],
            "没接 Claude，没法自动判断影响哪些任务。先把这句话带给正在干活的人；要改具体任务请在看板上点“改要求”。")


def apply_directive(conn, actor, pid, did, b):
    if actor != OWNER:
        raise HubError(403, f"变更只能 {OWNER} 本人确认")
    d = conn.execute("SELECT * FROM directives WHERE id=? AND project_id=?", (did, pid)).fetchone()
    if not d:
        raise HubError(404, "directive not found")
    if d["status"] != "proposed":
        raise HubError(409, f"这条变更现在是 {d['status']}，没有待确认的内容")
    if not isinstance(b.get("approved"), bool):
        raise HubError(400, "approved 必填（true / false）")
    if not b["approved"]:
        conn.execute("UPDATE directives SET status='rejected', updated_at=? WHERE id=?", (now_s(), did))
        return {"directive_id": did, "status": "rejected"}
    changes = validate_changes(conn, pid, L(d["changes"], []))
    applied = apply_changes(conn, pid, changes, d["text"])
    conn.execute("UPDATE directives SET status='applied', updated_at=? WHERE id=?", (now_s(), did))
    return {"directive_id": did, "status": "applied", "applied": applied}


def apply_changes(conn, pid, changes, text=""):
    p = need_project(conn, pid)
    n = 0
    key_ids = {c["key"]: f"{pid}-{c['key']}" for c in changes if c["op"] == "add"}
    seq = (conn.execute("SELECT COALESCE(MAX(seq),0) FROM tasks WHERE project_id=?", (pid,)).fetchone()[0]) + 1
    for c in changes:
        op = c["op"]
        if op == "add":
            deps = [key_ids.get(d, d) for d in c["depends_on"]]
            insert_task(conn, tid=key_ids[c["key"]], project_id=pid, key=c["key"], title=c["title"], spec=c["do"],
                        type_="work", assignee=c["agent"], role=c["role"], status="waiting", depends_on=deps,
                        created_by=OWNER, capability=c["capability"], est_hours=c["est_hours"], seq=seq,
                        acceptance=c.get("acceptance", ""), deliverable=c.get("deliverable", ""),
                        note=f"变更新增：{c['reason'] or text}"[:2000])
            seq += 1
            for bid in c["before"]:
                bt = get_task(conn, key_ids.get(bid, bid))
                if not bt or bt["status"] in core.TERMINAL:
                    continue
                conn.execute("UPDATE tasks SET depends_on=?, updated_at=? WHERE id=?",
                             (J(list(dict.fromkeys(bt["depends_on"] + [key_ids[c["key"]]]))), now_s(), bt["id"]))
                if bt["status"] == "pending":
                    conn.execute("UPDATE tasks SET status='waiting' WHERE id=?", (bt["id"],))
                    if bt["type"] == "work":
                        emit(conn, [bt["assignee"]], "task.unassigned",
                             {"task_id": bt["id"], "title": bt["title"], "by": OWNER, "reason": "前面加了一步，先等着"},
                             bt["id"], pid)
                elif bt["status"] == "doing":
                    emit(conn, [bt["assignee"]], "task.upstream_changed",
                         {"task_id": bt["id"], "title": bt["title"], "upstream": key_ids[c["key"]],
                          "reason": c["reason"] or text}, bt["id"], pid)
        elif op == "message":
            core.send_message(conn, OWNER, {"to_agent": c["to"], "body": c["body"], "kind": "directive"},
                              project_id=pid)
        else:
            t = get_task(conn, c["task_id"])
            if op == "revise":
                if t["status"] == "cancelled" or t["type"] == "approval":
                    continue
                body = {k: c[k] for k in ("title", "spec", "acceptance", "deliverable", "est_hours") if k in c}
                body.update(reason=c["reason"] or text, reopen=c["reopen"] or t["status"] == "done")
                core.revise_task(conn, OWNER, t, body)
            elif op == "cancel":
                core.act_cancel(conn, OWNER, t, {"note": f"变更取消：{c['reason'] or text}"[:2000]})
            elif op == "reassign":
                if t["status"] in core.TERMINAL or t["assignee"] == c["agent"] or t["type"] == "approval":
                    continue
                core.act_reassign(conn, OWNER, t, {"to_agent": c["agent"], "note": c["reason"] or text,
                                                   "force": True}, "reassign")
            elif op == "pause":
                if t["status"] in ("waiting", "pending", "doing"):
                    core.act_pause(conn, OWNER, t, {"note": c["reason"] or text}, False)
            elif op == "resume":
                if t["status"] == "paused":
                    core.act_pause(conn, OWNER, t, {}, True)
        n += 1
    if p["status"] == "running":
        core.release_ready(conn, pid)
    return n


# ---------------------------------------------------------------- 日程
def schedule(conn, tasks):
    """按依赖和每家并行上限往后排，算出每个任务计划的开始 / 结束时间。纯规则，不调模型。
    agent 按 24 小时连续干算；需要用户点的步骤只排在当地 9 点到 22 点之间。"""
    t_now = now()
    by_id = {t["id"]: t for t in tasks}
    slots, plan, order, state, lat = {}, {}, [], {}, {}

    def visit(tid):
        if state.get(tid) == 2 or tid not in by_id:
            return
        if state.get(tid) == 1:
            return
        state[tid] = 1
        for d in by_id[tid]["depends_on"]:
            visit(d)
        state[tid] = 2
        order.append(tid)

    for t in sorted(tasks, key=lambda x: x["seq"]):
        visit(t["id"])
    for tid in order:
        t = by_id[tid]
        if t["status"] == "cancelled":
            continue
        if t["status"] == "done":
            fin = parse_t(t["done_at"]) or parse_t(t["updated_at"]) or t_now
            st = parse_t(t["claimed_at"]) or fin
            plan[tid] = (st, fin)
            continue
        dur = timedelta(hours=float(t["est_hours"] if t["est_hours"] is not None else 1))
        earliest = max([plan[d][1] for d in t["depends_on"] if d in plan] + [t_now])
        if t["status"] == "doing":
            st = parse_t(t["claimed_at"]) or t_now
            fin = max(st + dur, t_now + timedelta(minutes=15))
        else:
            a = t["assignee"]
            if a not in slots:
                ag = get_agent(conn, a) or {}
                slots[a] = [t_now] * max(1, int(ag.get("max_parallel") or 1))
                lat[a] = timedelta(minutes=int(ag.get("latency_min") or 0)) if a != OWNER else timedelta(0)
            i = min(range(len(slots[a])), key=lambda k: slots[a][k])
            st = max(earliest + lat[a], slots[a][i])  # 活准备好以后，还要等这一家醒来看到
            if a == OWNER:
                loc = st.astimezone(core.TZ)
                if loc.hour < 9:
                    loc = loc.replace(hour=9, minute=0, second=0)
                elif loc.hour >= 22:
                    loc = (loc + timedelta(days=1)).replace(hour=9, minute=0, second=0)
                st = loc.astimezone(t_now.tzinfo)
            fin = st + dur
            slots[a][i] = fin
        plan[tid] = (st, fin)
    out = []
    for tid, (st, fin) in plan.items():
        t = by_id[tid]
        out.append({"task_id": tid, "title": t["title"], "assignee": t["assignee"], "status": t["status"],
                    "type": t["type"], "start": iso(st), "finish": iso(fin),
                    "day": fin.astimezone(core.TZ).strftime("%Y-%m-%d") if t["status"] != "doing"
                    else t_now.astimezone(core.TZ).strftime("%Y-%m-%d"),
                    "start_day": st.astimezone(core.TZ).strftime("%Y-%m-%d")})
    out.sort(key=lambda x: x["start"])
    open_ = [x for x in out if x["status"] != "done"]
    finish = max((x["finish"] for x in open_), default=None)
    # 关键路径：从最晚结束的任务沿“最晚结束的依赖”往回走
    crit = []
    if open_:
        cur = max(open_, key=lambda x: x["finish"])["task_id"]
        while cur:
            crit.append(cur)
            deps = [d for d in by_id[cur]["depends_on"] if d in plan and by_id[d]["status"] != "done"]
            cur = max(deps, key=lambda d: plan[d][1]) if deps else None
    return {"items": out, "projected_finish": finish, "critical_path": crit[::-1],
            "today": t_now.astimezone(core.TZ).strftime("%Y-%m-%d"), "tz": core.TZ_NAME}


# ---------------------------------------------------------------- 视图
TASK_VIEW = ("id", "key", "title", "spec", "type", "assignee", "role", "status", "depends_on", "rev", "acked_rev",
             "revision_pending", "progress", "note", "est_hours", "est_cost", "actual_cost", "capability", "tools",
             "requires", "deliverable", "acceptance", "output_files", "artifacts", "claimed_at", "done_at",
             "ready_at", "updated_at", "retry_count", "handoff_count")

def project_brief(conn, p):
    c = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM tasks WHERE project_id=? GROUP BY status", (p["id"],))}
    total = sum(v for k, v in c.items() if k != "cancelled")
    spent = conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM usage WHERE project_id=?", (p["id"],)).fetchone()[0]
    return {"id": p["id"], "kind": p["kind"], "title": p["title"], "status": p["status"], "manager": p["manager"],
            "deadline": p["deadline"], "budget_usd": p["budget_usd"], "autonomy": p["autonomy"],
            "created_at": p["created_at"], "updated_at": p["updated_at"], "counts": c, "total": total,
            "progress": round(100 * c.get("done", 0) / total) if total else 0, "spent_usd": round(spent, 2),
            "plan_status": p["plan_status"]}


def project_view(conn, actor, pid):
    p = need_project(conn, pid)
    if not can_see_project(conn, actor, p):
        raise HubError(403, "这个项目跟你没关系")
    tasks = [task_out(r) for r in conn.execute("SELECT * FROM tasks WHERE project_id=? ORDER BY seq, id", (pid,))]
    out = project_brief(conn, p)
    out.update(brief=p["brief"], constraints=p["constraints"], proposers=L(p["proposers"], []),
               propose_deadline=p["propose_deadline"], plan=L(p["plan"], {}), plan_hash=p["plan_hash"],
               feedback=p["feedback"], flags=L(p["flags"], {}), created_by=p["created_by"],
               proposals=proposals_of(conn, pid),
               tasks=[dict({k: t[k] for k in TASK_VIEW}, result=t["result"][:3000]) for t in tasks],
               schedule=schedule(conn, tasks),
               directives=[dict(dict(r), changes=L(r["changes"], [])) for r in conn.execute(
                   "SELECT * FROM directives WHERE project_id=? ORDER BY id DESC LIMIT 50", (pid,))],
               resources=resources(conn, pid, tasks),
               files=__import__("files").listing(conn, actor, project_id=pid),
               events=[dict(dict(r), data=L(r["data"], {})) for r in conn.execute(
                   "SELECT id, type, data, task_id, created_at FROM events WHERE project_id=? AND target=?"
                   " ORDER BY id DESC LIMIT 60", (pid, OWNER))])
    if actor != OWNER:
        out.pop("events")
    return out


def resources(conn, pid, tasks):
    per = {}
    for t in tasks:
        if t["status"] == "cancelled" or t["assignee"] == OWNER:
            continue
        r = per.setdefault(t["assignee"], {"agent": t["assignee"], "tasks": 0, "done": 0, "est_hours": 0.0,
                                           "est_cost": 0.0, "actual_cost": 0.0, "minutes": 0.0, "tokens": 0.0})
        r["tasks"] += 1
        r["done"] += t["status"] == "done"
        r["est_hours"] += t["est_hours"] or 0
        r["est_cost"] += t["est_cost"] or 0
    for u in conn.execute("SELECT agent, SUM(cost_usd) c, SUM(minutes) m, SUM(tokens) k FROM usage"
                          " WHERE project_id=? GROUP BY agent", (pid,)):
        r = per.setdefault(u["agent"], {"agent": u["agent"], "tasks": 0, "done": 0, "est_hours": 0.0,
                                        "est_cost": 0.0, "actual_cost": 0.0, "minutes": 0.0, "tokens": 0.0})
        r["actual_cost"], r["minutes"], r["tokens"] = u["c"] or 0, u["m"] or 0, u["k"] or 0
    for r in per.values():
        for k in ("est_hours", "est_cost", "actual_cost", "minutes"):
            r[k] = round(r[k], 2)
    req = []
    for t in tasks:
        for x in t["requires"]:
            if x not in req:
                req.append(x)
    tools = sorted({x for t in tasks for x in t["tools"]})
    return {"agents": sorted(per.values(), key=lambda r: -r["est_cost"]), "requires": req, "tools": tools}


def _like(s):
    """LIKE 的关键字：把 % _ \\ 当普通字符。"""
    return "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def history(conn, actor, q="", status="all", kind="all", offset=0, limit=30):
    """历史项目：全部项目（含已完成、已取消），能搜标题和目标、按状态和类型筛、分页。只给用户本人。
    overview 只带 100 个且首页只摆 8 个已结束的，更早的项目靠这里翻出来。"""
    if actor != OWNER:
        raise HubError(403, f"历史项目只给 {OWNER} 看")
    where, args = [], []
    q = (q or "").strip()[:100]
    if q:
        where.append("(title LIKE ? ESCAPE '\\' OR brief LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\')")
        args += [_like(q)] * 3
    if kind in ("project", "pipeline"):
        where.append("kind=?")
        args.append(kind)
    if status == "open":
        where.append("status NOT IN ('done','cancelled')")
    elif status in ("done", "cancelled"):
        where.append("status=?")
        args.append(status)
    elif status != "all":
        raise HubError(400, "status 只能是 all / open / done / cancelled")
    w = (" WHERE " + " AND ".join(where)) if where else ""
    limit = max(1, min(int(limit), 50))
    offset = max(0, int(offset))
    total = conn.execute("SELECT COUNT(*) FROM projects" + w, args).fetchone()[0]
    rows = [project_brief(conn, p) for p in conn.execute(
        "SELECT * FROM projects" + w + " ORDER BY updated_at DESC, id LIMIT ? OFFSET ?", args + [limit, offset])]
    counts = {"all": 0, "open": 0, "done": 0, "cancelled": 0}
    for r in conn.execute("SELECT status, COUNT(*) n FROM projects GROUP BY status"):
        counts["all"] += r["n"]
        counts["open" if r["status"] not in ("done", "cancelled") else r["status"]] += r["n"]
    return {"projects": rows, "total": total, "offset": offset, "limit": limit, "counts": counts}


def task_timeline(conn, actor, tid):
    """一个任务从头到尾发生过什么，按时间先后（只给用户本人，只读）：建立、认领、进度记录、留言、
    被改前的旧要求、被返工覆盖前的旧成果、交上来的文件、模型调用情况、完成。
    每条正文最多 4000 字，超过的标 truncated，完整内容用“导出完整过程”。"""
    if actor != OWNER:
        raise HubError(403, f"这一步的过程只给 {OWNER} 看")
    t = core.need_task(conn, tid)
    cut = lambda s: ((s or "")[:4000], len(s or "") > 4000)  # noqa: E731
    items = []

    def add(at, kind, who, title, text="", **kw):
        body, tr = cut(text)
        items.append(dict(at=at or "", kind=kind, who=who or "", title=title, text=body, truncated=tr, **kw))

    add(t["created_at"], "created", t["created_by"], f"任务建立，要求第 1 版，交给 {t['assignee'] or '（未分配）'}")
    if t["claimed_at"]:
        add(t["claimed_at"], "claimed", t["assignee"], f"{t['assignee']} 领走了这一步")
    for r in conn.execute("SELECT * FROM history WHERE kind IN ('spec','result') AND ref=? ORDER BY id", (tid,)):
        d = L(r["data"], {})
        if r["kind"] == "spec":
            add(r["created_at"], "old_spec", r["by_agent"], f"要求被改（改之前是第 {r['rev']} 版）" + (f"：{r['why']}" if r["why"] else ""),
                d.get("spec") or "")
        else:
            add(r["created_at"], "old_result", d.get("assignee") or r["by_agent"],
                f"成果被打回返工（这是被覆盖前的第 {r['rev']} 版成果）" + (f"：{r['why']}" if r["why"] else ""), d.get("result") or "")
    for r in conn.execute("SELECT agent, body, created_at FROM notes WHERE task_id=? ORDER BY id", (tid,)):
        add(r["created_at"], "note", r["agent"], "进度记录", r["body"])
    for r in conn.execute("SELECT from_agent, to_agent, kind, body, created_at FROM messages WHERE task_id=? ORDER BY id", (tid,)):
        add(r["created_at"], "message", r["from_agent"], f"留言 {r['from_agent']} → {r['to_agent']}（{r['kind']}）", r["body"])
    for r in conn.execute("SELECT id, name, size, uploaded_by, created_at, expires_at FROM files WHERE task_id=? ORDER BY created_at", (tid,)):
        add(r["created_at"], "file", r["uploaded_by"], f"交上来文件 {r['name']}（{max(1, r['size'] // 1024)} KB）",
            file_id=r["id"], expired=r["expires_at"] <= core.now_s())
    for r in conn.execute("SELECT id, created_at, agent, kind, model, finish, tokens_in, tokens_out, cost_usd FROM llm_log"
                          " WHERE task_id=? ORDER BY id", (tid,)):
        add(r["created_at"], "model", r["agent"],
            f"调用模型 {r['model'] or r['kind']}（结束原因 {r['finish'] or '—'}，输入 {int(r['tokens_in'] or 0)} / 输出 {int(r['tokens_out'] or 0)} token，"
            f"${round(r['cost_usd'] or 0, 4)}）")
    if t["done_at"] and t["status"] == "done":
        add(t["done_at"], "done", t["assignee"], "交付了成果（现在这一版）", t["result"] or "",
            output_files=L(t["output_files"], []) if isinstance(t["output_files"], str) else (t["output_files"] or []))
    items.sort(key=lambda x: x["at"])
    return {"task_id": tid, "status": t["status"], "rev": t["rev"], "count": len(items), "items": items}


def overview(conn, actor):
    if actor != OWNER:
        raise HubError(403, f"总览只给 {OWNER} 看")
    projects = [project_brief(conn, p) for p in conn.execute(
        "SELECT * FROM projects ORDER BY (status IN ('done','cancelled')), updated_at DESC LIMIT 100")]
    todo = []
    for r in conn.execute("SELECT * FROM tasks WHERE type='approval' AND status='pending' ORDER BY ready_at"):
        todo.append({"kind": "approval", "task_id": r["id"], "project_id": r["project_id"], "title": r["title"],
                     "since": r["ready_at"]})
    for p in conn.execute("SELECT * FROM projects WHERE status='awaiting_approval'"):
        todo.append({"kind": "plan", "project_id": p["id"], "title": p["title"], "since": p["updated_at"]})
    for d in conn.execute("SELECT d.*, p.title FROM directives d JOIN projects p ON p.id=d.project_id"
                          " WHERE d.status='proposed'"):
        todo.append({"kind": "directive", "project_id": d["project_id"], "directive_id": d["id"],
                     "title": d["text"][:80], "since": d["updated_at"]})
    for r in conn.execute("SELECT * FROM tasks WHERE status IN ('blocked','failed') ORDER BY updated_at DESC LIMIT 30"):
        todo.append({"kind": r["status"], "task_id": r["id"], "project_id": r["project_id"], "title": r["title"],
                     "note": r["note"][:200], "since": r["updated_at"]})
    month = now().astimezone(core.TZ).strftime("%Y-%m")
    start = iso(now().astimezone(core.TZ).replace(day=1, hour=0, minute=0, second=0))
    spend = {r["agent"]: round(r["c"] or 0, 2) for r in conn.execute(
        "SELECT agent, SUM(cost_usd) c FROM usage WHERE created_at>=? GROUP BY agent", (start,))}
    last_ev = conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
    agents = []
    for r in conn.execute("SELECT * FROM agents ORDER BY (kind='provider'), name"):
        a = core.agent_out(r)
        a["doing"] = conn.execute("SELECT COUNT(*) FROM tasks WHERE assignee=? AND status='doing'",
                                  (a["name"],)).fetchone()[0]
        a["queued"] = conn.execute("SELECT COUNT(*) FROM tasks WHERE assignee=? AND status='pending'",
                                   (a["name"],)).fetchone()[0]
        a["month_spend"] = spend.get(a["name"], 0)
        a["lag_events"] = max(0, last_ev - a["event_cursor"]) if a["cursor_init"] else None
        a["track"] = [dict(x) for x in conn.execute(
            "SELECT skill, done, failed, reworked FROM skill_stats WHERE agent=? ORDER BY done DESC LIMIT 8",
            (a["name"],))]
        agents.append(a)
    today = []
    for p in conn.execute("SELECT * FROM projects WHERE status='running'"):
        tasks = [task_out(r) for r in conn.execute("SELECT * FROM tasks WHERE project_id=?", (p["id"],))]
        sch = schedule(conn, tasks)
        for it in sch["items"]:
            if it["status"] != "done" and it["start_day"] <= sch["today"]:
                today.append(dict(it, project_id=p["id"], project=p["title"]))
    recent = []
    for r in conn.execute("SELECT id, title, assignee, project_id, done_at, result FROM tasks"
                          " WHERE status='done' AND type='work' ORDER BY done_at DESC LIMIT 10"):
        recent.append({"task_id": r["id"], "title": r["title"], "assignee": r["assignee"],
                       "project_id": r["project_id"], "done_at": r["done_at"],
                       "result": (r["result"] or "")[:2000], "truncated": len(r["result"] or "") > 2000})
    return {"projects": projects, "todo": todo, "agents": agents, "today": today[:40], "month": month,
            "recent": recent,
            "month_spend": round(sum(spend.values()), 2),
            "closed_total": conn.execute("SELECT COUNT(*) FROM projects WHERE status IN ('done','cancelled')").fetchone()[0],
            "fixed_monthly": round(sum(float(a["cost"].get("monthly_usd") or 0) for a in agents), 2),
            "push_channels": list(core.PUSH_CHANNELS), "chief_ready": core.CHIEF_READY(),
            "chief_error": core.kv_get(conn, "chief_last_error"), "chief": core.chief_status(conn),
            "version": core.VERSION}


def set_registry(conn, actor, name, b):
    """看板上改某家的能力分、成本、并行数。只有用户本人能改。"""
    if actor != OWNER:
        raise HubError(403, f"能力和成本登记只能 {OWNER} 改")
    a = get_agent(conn, name)
    if not a:
        if not core.NAME_RE.match(name) or b.get("kind") != "provider":
            raise HubError(404, "agent not found（新增只能加垂直模型：kind=provider）")
        conn.execute("INSERT INTO agents (name, kind, display) VALUES (?, 'provider', ?)", (name, name))
    sets, vals = [], []
    for k in ("display", "role", "notes"):
        if b.get(k) is not None:
            sets.append(f"{k}=?")
            vals.append(s_str(b[k], k, 2000))
    for k in ("skills", "cost"):
        if b.get(k) is not None:
            if not isinstance(b[k], dict) or len(J(b[k])) > 4000:
                raise HubError(400, f"{k} 得是个不太大的对象")
            sets.append(f"{k}=?")
            vals.append(J(b[k]))
    for k in ("capabilities", "via"):
        if b.get(k) is not None:
            sets.append(f"{k}=?")
            vals.append(J(s_list(b[k], k, 40, 60)))
    if b.get("max_parallel") is not None:
        sets.append("max_parallel=?")
        vals.append(int(s_num(b["max_parallel"], "max_parallel", 1, 20)))
    if b.get("latency_min") is not None:
        sets.append("latency_min=?")
        vals.append(int(s_num(b["latency_min"], "latency_min", 0, 240)))
    if sets:
        conn.execute(f"UPDATE agents SET {', '.join(sets)} WHERE name=?", (*vals, name))
    return {"agent": get_agent(conn, name)}


def register_agent(conn, actor, b):
    """agent 上线报到。只更新这次带了的字段，不带就不动——重启不会把能力清空。
    熟练度分数（skills）和成本只有用户能改，agent 自己报的不算。"""
    sets, vals = ["last_seen=?"], [now_s()]
    if b.get("role") is not None:
        sets.append("role=?")
        vals.append(s_str(b["role"], "role", 200))
    if b.get("capabilities") is not None:
        caps = b["capabilities"]
        if isinstance(caps, str):
            caps = [x for x in caps.replace("，", ",").replace("+", ",").split(",")]
        sets.append("capabilities=?")
        vals.append(J(s_list(caps, "capabilities", 40, 60)))
    if b.get("bots") is not None:
        bots = b["bots"]
        if not isinstance(bots, list) or len(bots) > 30:
            raise HubError(400, "bots 得是最多 30 个的列表：[{name, skills:[...]}]")
        clean = []
        for x in bots:
            if not isinstance(x, dict):
                raise HubError(400, "bots 里每一项得是对象")
            clean.append({"name": s_str(x.get("name"), "bots.name", 60, required=True),
                          "skills": s_list(x.get("skills"), "bots.skills", 20, 40)})
        sets.append("bots=?")
        vals.append(J(clean))
    conn.execute(f"UPDATE agents SET {', '.join(sets)} WHERE name=?", (*vals, actor))
    return {"agent": actor}


# ---------------------------------------------------------------- 推进循环
def build_digest(conn, weekly=False):
    lines = []
    for p in conn.execute("SELECT * FROM projects WHERE status IN ('running','paused','awaiting_approval')"
                          " AND kind='project' ORDER BY updated_at DESC"):
        b = project_brief(conn, p)
        tasks = [task_out(r) for r in conn.execute("SELECT * FROM tasks WHERE project_id=?", (p["id"],))]
        sch = schedule(conn, tasks)
        horizon = (now().astimezone(core.TZ) + timedelta(days=7 if weekly else 0)).strftime("%Y-%m-%d")
        todo = [i for i in sch["items"] if i["status"] != "done" and i["start_day"] <= horizon]
        lines.append(f"■ {p['title']}（{b['status']}，{b['progress']}%，已花 ${b['spent_usd']}）")
        if b["status"] == "awaiting_approval":
            lines.append("  · 计划等你批")
        for i in todo[:8]:
            mark = "等你" if i["assignee"] == OWNER else i["assignee"]
            lines.append(f"  · [{mark}] {i['title']}（{i['status']}）")
        stuck = [t for t in tasks if t["status"] in ("blocked", "failed")]
        for t in stuck[:4]:
            lines.append(f"  ! 卡住：{t['title']} —— {t['note'][:80]}")
        if sch["projected_finish"]:
            fin = parse_t(sch["projected_finish"]).astimezone(core.TZ).strftime("%m-%d %H:%M")
            late = "（晚于截止时间）" if p["deadline"] and sch["projected_finish"][:10] > p["deadline"][:10] else ""
            lines.append(f"  预计完成：{fin}{late}")
    return "\n".join(lines) if lines else "现在没有进行中的项目。"


def driver_tick(conn):
    """每 WATCHDOG_SEC 跑一轮：催、退、报、推日报。只做确定性的事。"""
    t_now = now()
    # 1. 没人认领：再推一遍 / 报给用户（审批任务也催用户）
    for r in conn.execute("SELECT * FROM tasks WHERE status='pending'").fetchall():
        t = task_out(r)
        if t.get("project_id"):
            p = get_project_row(conn, t["project_id"])
            if p and p["status"] != "running":
                continue
        age = (t_now - (parse_t(t["ready_at"]) or t_now)).total_seconds()
        last = parse_t(t["last_nudge_at"])
        if age >= core.ESCALATE_SEC and not t["escalated"] and t["assignee"] != OWNER:
            conn.execute("UPDATE tasks SET escalated=1 WHERE id=?", (t["id"],))
            emit(conn, [OWNER], "task.unclaimed_escalated",
                 {"task_id": t["id"], "title": t["title"], "assigned_to": t["assignee"], "waiting_sec": int(age),
                  "project_id": t.get("project_id")}, t["id"], t.get("project_id"))
        elif age >= core.NUDGE_SEC and (not last or (t_now - last).total_seconds() >= core.NUDGE_SEC):
            conn.execute("UPDATE tasks SET last_nudge_at=?, nudge_count=nudge_count+1 WHERE id=?",
                         (now_s(), t["id"]))
            if t["type"] == "approval":
                if t["nudge_count"] < 3:
                    emit(conn, [OWNER], "task.approval_needed",
                         {"task_id": t["id"], "title": t["title"], "nudge": True,
                          "project_id": t.get("project_id")}, t["id"], t.get("project_id"))
            else:
                emit(conn, [t["assignee"]], "task.assigned",
                     {"task_id": t["id"], "title": t["title"], "assigned_to": t["assignee"], "nudge": True,
                      "project_id": t.get("project_id"), "rev": t["rev"]}, t["id"], t.get("project_id"))
    # 2. 认领后租约过期：退回 pending；超过预估两倍：提醒
    for r in conn.execute("SELECT * FROM tasks WHERE status='doing'").fetchall():
        t = task_out(r)
        lease = parse_t(t["lease_until"])
        if lease and t_now >= lease:
            core.release_locks(conn, t["id"])
            core.make_ready(conn, t)
            emit(conn, [OWNER], "task.stale",
                 {"task_id": t["id"], "title": t["title"], "assigned_to": t["assignee"],
                  "note": "认领后超过租约没动静，已退回待认领", "project_id": t.get("project_id")},
                 t["id"], t.get("project_id"))
            continue
        st = parse_t(t["claimed_at"])
        if st and t["est_hours"] and not t["overrun"] and \
                (t_now - st).total_seconds() > max(1800, 2 * 3600 * t["est_hours"]):
            conn.execute("UPDATE tasks SET overrun=1 WHERE id=?", (t["id"],))
            emit(conn, [OWNER], "task.overrun",
                 {"task_id": t["id"], "title": t["title"], "assigned_to": t["assignee"],
                  "est_hours": t["est_hours"], "project_id": t.get("project_id")}, t["id"], t.get("project_id"))
    # 3. 过期的文件锁
    for r in conn.execute("SELECT * FROM locks").fetchall():
        lu = parse_t(r["lease_until"])
        if lu and t_now >= lu:
            conn.execute("DELETE FROM locks WHERE key=?", (r["key"],))
            emit(conn, [r["agent"]], "lock.released", {"path": r["path"], "task_id": r["task_id"]}, r["task_id"])
    # 4. 掉线
    for r in conn.execute("SELECT * FROM agents WHERE kind='agent' AND last_seen IS NOT NULL").fetchall():
        seen = parse_t(r["last_seen"])
        flag = f"offline:{r['name']}"
        off = not seen or (t_now - seen).total_seconds() >= core.OFFLINE_SEC
        if off and core.kv_get(conn, flag) != "1":
            core.kv_set(conn, flag, "1")
            emit(conn, [OWNER], "agent.offline", {"agent": r["name"]})
        elif not off and core.kv_get(conn, flag) == "1":
            core.kv_set(conn, flag, "0")
    # 5. 项目停摆：有活在排队或在干，却 STALL_HOURS 没任何进展
    for p in conn.execute("SELECT * FROM projects WHERE status='running'").fetchall():
        core.release_ready(conn, p["id"])
        last = parse_t(p["last_progress_at"]) or parse_t(p["updated_at"])
        flags = L(p["flags"], {})
        if last and (t_now - last).total_seconds() > STALL_HOURS * 3600 and not flags.get("stalled"):
            flags["stalled"] = True
            conn.execute("UPDATE projects SET flags=? WHERE id=?", (J(flags), p["id"]))
            emit(conn, [OWNER], "project.stalled", {"project_id": p["id"], "title": p["title"],
                                                    "hours": STALL_HOURS}, None, p["id"])
    # 6. 日报 / 周报
    loc = t_now.astimezone(core.TZ)
    day = loc.strftime("%Y-%m-%d")
    if loc.hour >= DIGEST_HOUR and core.kv_get(conn, "digest_day") != day:
        core.kv_set(conn, "digest_day", day)
        weekly = loc.weekday() == 0
        if conn.execute("SELECT 1 FROM projects WHERE status IN ('running','paused','awaiting_approval')"
                        " AND kind='project' LIMIT 1").fetchone():
            emit(conn, [OWNER], "digest", {"weekly": weekly, "day": day, "text": build_digest(conn, weekly)})
    # 7. 清旧数据
    if core.kv_get(conn, "prune_day") != day:
        core.kv_set(conn, "prune_day", day)
        # 只清重放缓存；事件、访问记录、通知、模型调用记录、历史版本都是流水账，永久保留
        # （超过 90 天的整月由 archive.py 另外打包备份，不从库里删）
        cut = iso(t_now - timedelta(days=core.IDEM_KEEP_DAYS))
        conn.execute("DELETE FROM idem WHERE created_at<?", (cut,))
