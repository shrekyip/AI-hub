#!/usr/bin/env python3
"""在服务器上验证“Chief 走订阅（claude -p）”行不行。不改任何配置，不打印令牌。
用法：
  CLAUDE_CODE_OAUTH_TOKEN=<setup-token 生成的令牌> python3 test_claude_cli.py [--as-user agenthub] [--runs 10]
  （没设环境变量时会提示你粘贴，输入时屏幕不显示。）
--as-user agenthub：用中枢实际运行的那个系统用户来测（需要 sudo），能顺便验证命令位置和权限对不对。
四步：A 最小调用 → B 隔离（故意放假 key 对比）→ C 结构化 JSON 稳定性 → D 汇总。
"""
import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

SCHEMA = {"type": "object", "properties": {"analysis": {"type": "string"}, "changes": {"type": "array", "items": {
    "type": "object", "properties": {"op": {"type": "string", "enum": ["revise", "add", "message"]}, "reason": {"type": "string"}},
    "required": ["op"]}}}, "required": ["analysis", "changes"]}
PROMPT = ("你是项目统筹。用户说：“把第二步的交付从 3 分钟改成 2 分钟，其他不变。”"
          "请给出影响分析（一两句话）和变更集，changes 里至少一项 op=revise 并写 reason。\n"
          "只输出一个 JSON 对象，不要代码块，符合 Schema：" + json.dumps(SCHEMA, ensure_ascii=False))


def run_claude(env_extra, prompt, home, as_user=None, schema=True, timeout=240):
    exe = shutil.which("claude", path=os.environ.get("PATH", "") + ":/usr/local/bin:/usr/bin")
    if not exe:
        return None, "找不到 claude 命令。装好后让它在 /usr/local/bin（中枢的 systemd 沙箱看不到 /home）。"
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": home, "CLAUDE_CONFIG_DIR": os.path.join(home, "config"),
           "LANG": "C.UTF-8", "DISABLE_AUTOUPDATER": "1"}
    env.update(env_extra)
    args = [exe, "-p", "--output-format", "json", "--tools", "", "--no-session-persistence"]
    if schema:
        args += ["--json-schema", json.dumps(SCHEMA, ensure_ascii=False)]
    cmd = args
    run_cwd = home
    if as_user:
        # 专用目录属于 agenthub、别人进不去，所以不能让当前用户先 cd 进去：交给 env -C 在切换用户之后再进
        cmd = ["sudo", "-u", as_user, "env", "-C", home, "-i"] + [f"{k}={v}" for k, v in env.items()] + args
        env = None
        run_cwd = None
    t0 = time.time()
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, env=env, cwd=run_cwd)
    except subprocess.TimeoutExpired:
        return None, f"超过 {timeout} 秒没返回"
    dt = time.time() - t0
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None, (r.stderr or r.stdout or "没有输出").strip()[:300]
    data["_secs"] = round(dt, 1)
    if data.get("is_error") or r.returncode != 0:
        return None, str(data.get("result") or r.stderr)[:300]
    return data, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--as-user", default="")
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--home", default="/opt/agent-hub/claude-home", help="--as-user 时 claude 用的专用目录（和中枢的 HUB_CHIEF_CLI_HOME 一致）")
    a = ap.parse_args()
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or getpass.getpass("粘贴订阅令牌（不会显示）：").strip()
    if not token:
        print("没有令牌，退出")
        return 1
    if a.as_user:
        home = a.home
        subprocess.run(["sudo", "-u", a.as_user, "mkdir", "-p", home + "/config", home + "/work"], check=False)
    else:
        home = tempfile.mkdtemp(prefix="claude-test-")
        os.makedirs(home + "/config", exist_ok=True)
    ok = {}
    print("A. 最小调用（只带订阅令牌）…")
    d, err = run_claude({"CLAUDE_CODE_OAUTH_TOKEN": token}, "只回复 OK", home, a.as_user or None, schema=False)
    ok["A"] = bool(d)
    print("   ", "通过：返回 %r，用时 %s 秒" % (str(d.get("result"))[:20], d["_secs"]) if d else "失败：" + err)
    if not d:
        print("\n订阅这条路没通，后面的步骤没必要做。常见原因：令牌错、命令不在 PATH、网络出不去。")
        return 2
    print("B. 隔离：故意放一个假的 ANTHROPIC_API_KEY（文档说 -p 模式有它就会优先用它，应该失败）…")
    d1, err1 = run_claude({"CLAUDE_CODE_OAUTH_TOKEN": token, "ANTHROPIC_API_KEY": "sk-ant-fake-invalid-0000"}, "只回复 OK", home,
                          a.as_user or None, schema=False)
    print("   带假 key：", "没失败（!!）说明这个版本没有优先用 key，隔离结论要另查" if d1 else "按预期失败：" + err1[:80])
    d2, err2 = run_claude({"CLAUDE_CODE_OAUTH_TOKEN": token}, "只回复 OK", home, a.as_user or None, schema=False)
    ok["B"] = (d1 is None) and bool(d2)
    print("   干净环境：", "成功（中枢就是这样启动它的：不带任何 ANTHROPIC_ 变量）" if d2 else "失败：" + err2)
    print(f"C. 结构化输出稳定性：连跑 {a.runs} 次…")
    good, secs, errs = 0, [], []
    for i in range(a.runs):
        d, err = run_claude({"CLAUDE_CODE_OAUTH_TOKEN": token}, PROMPT, home, a.as_user or None)
        if not d:
            errs.append(err[:80])
            continue
        out = d.get("structured_output")
        if not isinstance(out, dict):
            try:
                t = str(d.get("result") or "")
                out = json.loads(t[t.find("{"):t.rfind("}") + 1])
            except ValueError:
                out = None
        valid = isinstance(out, dict) and isinstance(out.get("analysis"), str) and isinstance(out.get("changes"), list) \
            and any(isinstance(c, dict) and c.get("op") == "revise" for c in out["changes"])
        good += 1 if valid else 0
        secs.append(d["_secs"])
        print(f"    第 {i + 1} 次：{'合格' if valid else '格式或内容不合格'}，{d['_secs']} 秒")
    ok["C"] = good >= max(1, int(a.runs * 0.9))
    print("D. 汇总")
    print(f"   A 最小调用：{'通过' if ok['A'] else '不通过'}")
    print(f"   B 隔离：{'通过' if ok['B'] else '不通过'}")
    print(f"   C 结构化输出：{good}/{a.runs} 合格" + (f"，平均 {sum(secs) / len(secs):.1f} 秒/次" if secs else "") + f"（{'通过' if ok['C'] else '不通过'}）")
    if errs:
        print("   失败信息示例：", errs[0])
    print("   提醒：输出里的 total_cost_usd 只是估算，订阅下不代表扣费；想确认没有 API 花费，看 Console 用量页。")
    return 0 if all(ok.values()) else 3


if __name__ == "__main__":
    sys.exit(main())
