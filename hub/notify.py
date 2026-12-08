#!/usr/bin/env python3
"""Agent Hub v1.4 — 推送：Telegram、邮件、企业微信群机器人、通用 webhook。

发给用户的事件（等你审批、计划待批、任务失败、卡住、日报……）先进 outbox 表，
这里的线程负责发出去，失败会重试。Telegram 还能回指令（/approve、/say……），
只认配置里那一个 chat id。

环境变量（哪个配了就启用哪个）：
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
  SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASS SMTP_FROM SMTP_TO  （465 用 SSL，其他端口用 STARTTLS）
  WECOM_WEBHOOK       企业微信群机器人的完整地址（https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…）
  PUSH_WEBHOOK        通用 webhook，POST JSON {"title","body"}（Server酱、ntfy、自建都能接）
"""
import json
import os
import smtplib
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from email.header import Header
from email.mime.text import MIMEText

import core
import projects
from core import OWNER, HubError, iso, now, now_s, rd, tx

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TG_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = core.env_int("SMTP_PORT", 465)
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER)
SMTP_TO = os.environ.get("SMTP_TO", "")
WECOM = os.environ.get("WECOM_WEBHOOK", "")
WEBHOOK = os.environ.get("PUSH_WEBHOOK", "")
MAX_TRIES = 6


def channels():
    out = []
    if TG_TOKEN and TG_CHAT:
        out.append("telegram")
    if SMTP_HOST and SMTP_TO:
        out.append("email")
    if WECOM:
        out.append("wecom")
    if WEBHOOK:
        out.append("webhook")
    return out


def check_config():
    for name, url in (("TELEGRAM_API_BASE", TG_BASE if TG_TOKEN else ""), ("WECOM_WEBHOOK", WECOM),
                      ("PUSH_WEBHOOK", WEBHOOK)):
        if url and not url.startswith("https://") and not core.DEV:
            raise SystemExit(f"配置错误：{name} 必须是 https")


def link(project_id=None):
    if not core.PUBLIC_URL:
        return ""
    return f"\n{core.PUBLIC_URL}/ui" + (f"#/p/{project_id}" if project_id else "")


TITLES = {
    "task.approval_needed": "等你放行", "project.plan_ready": "计划等你批", "directive.proposed": "变更等你确认",
    "task.failed": "任务失败", "task.blocked": "任务卡住", "task.unclaimed_escalated": "任务没人认领",
    "task.stale": "任务认领后没动静", "task.assignee_offline": "派给了离线的 agent", "task.overrun": "任务超时",
    "project.completed": "项目完成", "project.budget_warning": "预算用到 80%",
    "project.budget_exceeded": "预算用完，项目已暂停", "project.stalled": "项目停摆",
    "task.approval_denied": "审批已拒绝", "message": "agent 给你留言", "digest": "项目日报",
    "task.retry_exhausted": "重试到上限", "task.handoff_limit": "转交到上限",
}


def format_event(type_, d):
    title = TITLES.get(type_, type_)
    name = d.get("title") or ""
    pid = d.get("project_id")
    tid = d.get("task_id")
    if type_ == "digest":
        return ("项目周报" if d.get("weekly") else "项目日报") + f" {d.get('day', '')}", d.get("text", "") + link()
    lines = [f"【{title}】{name}"]
    if type_ == "task.approval_needed":
        lines.append((d.get("spec") or "")[:300])
        lines.append(f"回复 /approve {tid} 放行，/deny {tid} 原因 拒绝")
    elif type_ == "project.plan_ready":
        lines.append(f"{d.get('by')} 给出 {d.get('nodes')} 步计划，预计 {d.get('est_hours')} 小时、${d.get('est_cost')}。")
        lines.append("到看板上看方案对比后再批。")
    elif type_ == "directive.proposed":
        lines.append(f"你的指令：{d.get('text')}")
        lines.append(f"影响分析：{d.get('analysis')}")
        lines.append(f"共 {d.get('changes')} 处改动。回复 /apply {pid} {d.get('directive_id')} 确认，或到看板上看明细。")
    elif type_ == "message":
        lines = [f"【{d.get('from')} 留言】{name}", (d.get("body") or "")[:1200]]
        if tid:
            lines.append(f"回复 /msg {tid} {d.get('from')} 你的话")
    elif type_ in ("project.budget_warning", "project.budget_exceeded"):
        lines.append(f"已花 ${d.get('spent_usd')} / 预算 ${d.get('budget_usd')}")
    else:
        for k, label in (("assigned_to", "负责"), ("agent", "来自"), ("note", "说明"), ("waiting_sec", "已等（秒）")):
            if d.get(k) not in (None, ""):
                lines.append(f"{label}：{d[k]}")
    if tid and type_ != "message":
        lines.append(f"任务 {tid}")
    return f"【{title}】{name}"[:120], "\n".join(x for x in lines if x)[:3500] + link(pid)


# ---------------------------------------------------------------- 发送
def http_post(url, payload, timeout=20):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def send_telegram(subject, body, chat=None):
    r = http_post(f"{TG_BASE}/bot{TG_TOKEN}/sendMessage",
                  {"chat_id": chat or TG_CHAT, "text": body[:4000], "disable_web_page_preview": True})
    if not r.get("ok"):
        raise RuntimeError(f"telegram: {r.get('description')}")


def send_email(subject, body):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(f"[Agent Hub] {subject}", "utf-8")
    msg["From"], msg["To"] = SMTP_FROM, SMTP_TO
    ctx = ssl.create_default_context()
    if SMTP_PORT == 465:
        s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=25, context=ctx)
    else:
        s = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=25)
        s.starttls(context=ctx)
    try:
        if SMTP_USER:
            s.login(SMTP_USER, SMTP_PASS)
        s.sendmail(SMTP_FROM, [x.strip() for x in SMTP_TO.split(",") if x.strip()], msg.as_string())
    finally:
        s.quit()


def send_wecom(subject, body):
    r = http_post(WECOM, {"msgtype": "text", "text": {"content": body[:2000]}})
    if r.get("errcode") not in (0, None):
        raise RuntimeError(f"wecom: {r.get('errmsg')}")


def send_webhook(subject, body):
    http_post(WEBHOOK, {"title": subject, "body": body, "desp": body, "text": subject})


SENDERS = {"telegram": send_telegram, "email": send_email, "wecom": send_wecom, "webhook": send_webhook}


def flush_outbox():
    with rd() as conn:
        rows = conn.execute("SELECT * FROM outbox WHERE status='queued' AND (next_try IS NULL OR next_try<=?)"
                            " ORDER BY id LIMIT 20", (now_s(),)).fetchall()
    for r in rows:
        err = ""
        try:
            SENDERS[r["channel"]](r["subject"], r["body"])
        except Exception as e:  # noqa: BLE001 - 发不出去就记下来重试
            err = f"{type(e).__name__}: {e}"[:300]
        with tx() as conn:
            if not err:
                conn.execute("UPDATE outbox SET status='sent', sent_at=?, tries=tries+1 WHERE id=?",
                             (now_s(), r["id"]))
            elif r["tries"] + 1 >= MAX_TRIES:
                conn.execute("UPDATE outbox SET status='failed', tries=tries+1, last_error=? WHERE id=?",
                             (err, r["id"]))
            else:
                wait = 30 * 2 ** r["tries"]
                conn.execute("UPDATE outbox SET tries=tries+1, last_error=?, next_try=? WHERE id=?",
                             (err, iso(now() + timedelta(seconds=wait)), r["id"]))


def send_test(actor):
    if actor != OWNER:
        raise HubError(403, f"只有 {OWNER} 能发测试通知")
    with tx() as conn:
        if not core.PUSH_CHANNELS:
            raise HubError(409, "一个推送渠道都没配（见 .env.example 里的 TELEGRAM_* / SMTP_* / WECOM_WEBHOOK）")
        for ch in core.PUSH_CHANNELS:
            conn.execute("INSERT INTO outbox (channel, subject, body, created_at) VALUES (?,?,?,?)",
                         (ch, "测试通知", "这是 Agent Hub 发的测试通知，收到说明这个渠道通了。" + link(), now_s()))
    return {"queued": list(core.PUSH_CHANNELS)}


# ---------------------------------------------------------------- Telegram 回指令
HELP = ("可用指令：\n/status 看各项目进度\n/todo 等我处理的事\n/approve 任务id [备注] 放行\n/deny 任务id 原因 拒绝\n"
        "/say 项目id 一句话 中途改需求（会先给你看影响分析）\n/apply 项目id 变更号 确认变更\n"
        "/msg 任务id agent名 一句话 给 agent 留言\n/pause 项目id · /resume 项目id")


def handle_command(text):
    """Telegram 里发来的指令，一律以用户本人的身份走和看板同一套函数。"""
    parts = text.strip().split(None, 3)
    if not parts:
        return HELP
    cmd = parts[0].split("@")[0].lower()
    try:
        if cmd in ("/status", "/start"):
            with rd() as conn:
                return projects.build_digest(conn)
        if cmd == "/todo":
            with rd() as conn:
                todo = projects.overview(conn, OWNER)["todo"]
            kinds = {"approval": "放行", "plan": "批计划", "directive": "确认变更", "blocked": "卡住", "failed": "失败"}
            return "\n".join(f"· [{kinds.get(t['kind'], t['kind'])}] {t['title']} "
                             f"({t.get('task_id') or t.get('project_id')})" for t in todo) or "现在没有等你处理的事。"
        if cmd in ("/approve", "/deny") and len(parts) >= 2:
            note = " ".join(parts[2:])
            core.task_action(OWNER, parts[1], "approve", {"approved": cmd == "/approve", "note": note})
            return "已放行。" if cmd == "/approve" else "已拒绝。"
        if cmd == "/say" and len(parts) >= 3:
            with tx() as conn:
                r = projects.create_directive(conn, OWNER, parts[1], {"text": " ".join(parts[2:])})
            return f"收到，变更号 {r['directive_id']}。影响分析出来后会推给你确认。"
        if cmd == "/apply" and len(parts) >= 3:
            with tx() as conn:
                r = projects.apply_directive(conn, OWNER, parts[1], int(parts[2]), {"approved": True})
            return f"已应用 {r['applied']} 处改动，相关 agent 会收到新要求。"
        if cmd == "/msg" and len(parts) >= 4:
            with tx() as conn:
                core.send_message(conn, OWNER, {"to_agent": parts[2], "body": parts[3]}, task_id=parts[1])
            return "已转给对方。"
        if cmd in ("/pause", "/resume") and len(parts) >= 2:
            with tx() as conn:
                r = projects.project_control(conn, OWNER, parts[1], cmd[1:], {})
            return f"项目现在是 {r['status']}。"
    except HubError as e:
        return f"没办成：{e.msg}"
    except ValueError:
        return "参数不对。\n" + HELP
    return HELP


def telegram_inbound(stop):
    offset = 0
    with rd() as conn:
        offset = int(core.kv_get(conn, "tg_offset", "0") or 0)
    while not stop.is_set():
        try:
            url = f"{TG_BASE}/bot{TG_TOKEN}/getUpdates?timeout=25&offset={offset}"
            with urllib.request.urlopen(url, timeout=40) as resp:
                data = json.loads(resp.read().decode())
            for u in data.get("result") or []:
                offset = max(offset, int(u.get("update_id", 0)) + 1)
                m = u.get("message") or {}
                if str((m.get("chat") or {}).get("id")) != TG_CHAT:
                    continue  # 只认配置里那一个聊天，别人发来的一律不理
                text = m.get("text") or ""
                if text.startswith("/"):
                    send_telegram("", handle_command(text))
            with tx() as conn:
                core.kv_set(conn, "tg_offset", offset)
        except Exception as e:  # noqa: BLE001
            print(f"[telegram] 收指令出错 {type(e).__name__}: {e}", flush=True)
            stop.wait(10)


def loop(stop):
    while not stop.is_set():
        try:
            flush_outbox()
        except Exception as e:  # noqa: BLE001
            print(f"[notify] 出错 {type(e).__name__}: {e}", flush=True)
        stop.wait(2)


def start(stop):
    check_config()
    core.PUSH_CHANNELS[:] = channels()
    core.PUSH_FORMATTER = format_event
    threading.Thread(target=loop, args=(stop,), daemon=True, name="notify").start()
    if "telegram" in core.PUSH_CHANNELS and os.environ.get("TELEGRAM_INBOUND", "1") == "1":
        threading.Thread(target=telegram_inbound, args=(stop,), daemon=True, name="tg-in").start()
