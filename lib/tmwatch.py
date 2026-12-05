"""`tm watch`: a live, human-readable view of what the CEO (bin/ceo-tick / tm cycle) is doing.

  tm watch            CEO dispatch feed: task picked, routing (model + why), the instruction sent to the
                      writer/reviewer (first 15 lines), tests, review scores, fix requests, commits, draft PRs.
                      Replays the last --history hours from cycles.jsonl first, then follows events.jsonl.
  tm watch --worker   live output of the running worker (newest ~/.tm-am2/logs/*.log), pretty-printed;
                      switches automatically when the next worker starts.
  tm watch --panel    one-shot compact queue + quota + current-activity panel (use with `watch -c -n 30`).

Robust by design: files are re-opened when they rotate or shrink, missing files are waited for, a bad
line is skipped, never raises out of the follow loop. Read-only: never touches the queue or state.
"""
import datetime as dt
import json
import os
import re
import shutil
import sys
import textwrap
import time
from pathlib import Path

C = {"dim": "\033[2m", "b": "\033[1m", "r": "\033[31m", "g": "\033[32m", "y": "\033[33m", "bl": "\033[34m",
     "m": "\033[35m", "c": "\033[36m", "x": "\033[0m"}
if os.environ.get("NO_COLOR"):
    C = {k: "" for k in C}
ROLE = {"writer": "写手", "reviewer": "审稿", "probe": "探针"}
STATUS = {"done": "完成 ✅", "blocked": "阻塞 ⛔", "needs_review": "等待跨厂商审稿 ⏳", "handoff": "移交 ↪",
          "ready": "退回队列(配额) ↩", "in_progress": "进行中", "proposed": "提案(待批准)", "vetoed": "否决"}
STATE = {"ok": "可用", "soft": "降级", "cool": "冷却中", "external": "外部", "excluded": "排除"}
PANEL = {"in_progress": "▶ 进行中", "needs_review": "⏳ 待审稿", "ready": "· 就绪", "blocked": "⛔ 阻塞",
         "handoff": "↪ 移交", "proposed": "? 提案", "done": "✅ 完成"}
LOGNAME_RE = re.compile(r"^(\d{8}-\d{6})-(.+)-(writer|reviewer|probe)-([a-z]+)_(.+)\.log$")


def width():
    return max(40, shutil.get_terminal_size((100, 30)).columns)


def hm(epoch):
    return dt.datetime.fromtimestamp(float(epoch)).astimezone().strftime("%H:%M:%S")


def pretty_model(mk, effort=None):
    if not mk:
        return "（无）"
    v, _, m = (mk or "?:?").partition(":")
    name = {"codex": "Codex", "claude": "Claude", "cursor": "Cursor"}.get(v, v)
    m2 = m.capitalize() if v == "claude" else m
    return "%s %s%s" % (name, m2, " (%s)" % effort if effort else "")


def ktok(n):
    n = n or 0
    return "%.2fM" % (n / 1e6) if n >= 1e6 else "%.1fk" % (n / 1e3) if n >= 1000 else str(n)


def scores_str(sc):
    order = ["correctness", "tests", "goal_alignment", "waste"]
    vals = [str(sc.get(k, "?")) for k in order if k in sc] or [str(v) for v in (sc or {}).values()]
    return "/".join(vals) if vals else "-"


def out(line="", color=None, indent=0, wrap=True):
    pre = " " * indent
    lines = str(line).splitlines() or [""]
    w = width()
    for ln in lines:
        chunks = textwrap.wrap(ln, w - indent, subsequent_indent="  ", drop_whitespace=False) if wrap and ln else [ln]
        for ch in chunks or [""]:
            sys.stdout.write("%s%s%s%s\n" % (C.get(color, "") if color else "", pre, ch, C["x"] if color else ""))
    sys.stdout.flush()


class Follower:
    """tail -F for one file: survives rotation (inode change), truncation and late creation."""

    def __init__(self, path, from_end=True):
        self.path, self.f, self.ino, self.buf = str(path), None, None, ""
        self.from_end = from_end

    def _open(self):
        try:
            f = open(self.path, "r", errors="replace")
        except OSError:
            return False
        st = os.fstat(f.fileno())
        if self.from_end:
            f.seek(0, os.SEEK_END)
        self.f, self.ino, self.from_end = f, st.st_ino, False  # a file that appears later is read from start
        return True

    def lines(self):
        if self.f is None and not self._open():
            return []
        try:
            st = os.stat(self.path)
            if st.st_ino != self.ino or st.st_size < self.f.tell():
                self.f.close()
                self.f, self.buf = None, ""
                if not self._open():
                    return []
        except OSError:
            return []
        data = self.f.read()
        if not data:
            return []
        data = self.buf + data
        parts = data.split("\n")
        self.buf = parts.pop()
        return parts


def read_jsonl(path, since=0):
    rows = []
    try:
        with open(path, errors="replace") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if r.get("ts", 0) >= since:
                    rows.append(r)
    except OSError:
        pass
    return rows


# ------------------------------------------------------------------- feed
WHY_ZH = [
    (r"^highest-priority ready task with all dependencies done \((\d+) ready\)", r"就绪队列中优先级最高、依赖已全部完成（共 \1 个就绪）"),
    (r"^resume: finished work waiting for cross-vendor review", "续作：已写完的代码在等跨厂商审稿"),
    (r"^forced by --task", "手动指定 --task"),
]


def zh_why(s):
    for pat, rep in WHY_ZH:
        if re.search(pat, s or ""):
            return re.sub(pat, rep, s)
    return s or ""


def fmt_event(e):
    k, t = e.get("kind"), hm(e.get("ts", time.time()))
    task = e.get("task", "")
    head = "%s[%s]%s " % (C["dim"], t, C["x"])
    if k == "tick_start":
        out(head + "════ CEO 开始新一轮 tick（最多 %s 个周期 / %s 分钟）════" % (e.get("max", "?"), e.get("budget", "?")), "b")
    elif k == "tick_end":
        out(head + "════ CEO tick 结束 ════", "b")
    elif k == "task_picked":
        out(head + "📋 CEO 选中任务 %s%s%s [%s %s] %s" % (C["b"], task, C["x"], e.get("priority"), e.get("type"), e.get("title", "")), "c")
        out("理由：%s%s" % (zh_why(e.get("why")), "；依赖 %s 已完成" % ",".join(e["depends_on"]) if e.get("depends_on") else ""), "dim", 11)
    elif k == "route":
        role = ROLE.get(e.get("role"), e.get("role"))
        chain = e.get("chain") or []
        chosen = e.get("chosen")
        skipped = []
        for c in chain:
            if c["model"] == chosen:
                break
            if c["state"] != "ok" or e.get("pass_state") == "ok":
                skipped.append("%s（%s%s）" % (c["model"], STATE.get(c["state"], c["state"]), ": " + c["why"][:60] if c.get("why") else ""))
        cost = next((c.get("cost") for c in chain if c["model"] == chosen), "")
        why = "链中第一个可用模型（%s 档）" % cost
        if e.get("pass_state") == "soft":
            why = "只剩降级可用：%s" % e.get("soft_why")
        if (e.get("attempt") or 1) > 1:
            why += "；第 %s 次尝试（前一个失败/限额）" % e["attempt"]
        out(head + "🧭 路由 %s → %s%s%s  原因：%s" % (role, C["b"], pretty_model(chosen, e.get("effort")), C["x"], why), "y")
        if skipped:
            out("跳过：" + "；".join(skipped), "dim", 11)
    elif k == "dispatch":
        role = ROLE.get(e.get("role"), e.get("role"))
        out(head + "📨 CEO → %s%s%s %s：指令（%s 字，前 15 行）" % (C["b"], pretty_model(e.get("model"), e.get("effort")), C["x"], role,
                                                          e.get("prompt_chars")), "m")
        for ln in (e.get("prompt_head") or "").splitlines():
            out("│ " + ln[:width() - 16], "dim", 11, wrap=False)
    elif k == "call_done":
        role = ROLE.get(e.get("role"), e.get("role"))
        st = e.get("status")
        mark = {"ok": ("✔", "g"), "limited": ("⚠ 触发限额", "y"), "error": ("✖ 出错", "r")}.get(st, (st, None))
        out(head + "%s %s %s 返回  用时 %ss  tokens 输入 %s / 缓存 %s / 输出 %s" % (
            mark[0], pretty_model(e.get("model")), role, int(e.get("secs") or 0), ktok(e.get("tokens_in")),
            ktok(e.get("tokens_cached")), ktok(e.get("tokens_out"))), mark[1])
        if e.get("error"):
            out("错误：" + e["error"][:300], "r", 11)
        elif e.get("role") == "writer" and e.get("text_tail"):
            tail = [ln for ln in e["text_tail"].splitlines() if ln.strip()][-3:]
            for ln in tail:
                out("↳ " + ln, "dim", 11)
    elif k == "tests":
        ok = str(e.get("rc")) == "0"
        summ = " ".join(e.get("summary") or [])[:120]
        out(head + "🧪 测试 第%s轮 exit %s %s  %s" % (e.get("round"), e.get("rc"), "✅" if ok else "❌", summ), "g" if ok else "r")
        if e.get("files"):
            out("改动文件（%s 行 diff）：%s" % (e.get("diff_lines"), ", ".join(e["files"])), "dim", 11)
    elif k == "verdict":
        passes = e.get("passes")
        out(head + "⚖️  审稿打分 %s %s  %s（%s 审 %s 的代码）" % (
            scores_str(e.get("scores") or {}), "✅" if passes else "❌", e.get("verdict"),
            pretty_model(e.get("reviewer")), pretty_model(e.get("writer"))), "g" if passes else "r")
        out("分数顺序：正确性/测试/目标契合/无浪费；%s 条小建议" % e.get("nits", 0), "dim", 11)
        if e.get("summary"):
            out("评语：" + e["summary"][:320], "dim", 11)
        for b in (e.get("blocking") or [])[:4]:
            out("✖ 阻塞问题：" + b[:200], "r", 11)
    elif k == "fix_request":
        out(head + "🔁 CEO → 写手：返工第 %s 轮，需修复 %d 个阻塞问题" % (e.get("round"), len(e.get("blocking") or [])), "y")
    elif k == "finish":
        st = e.get("status")
        out(head + "🏁 %s%s%s → %s  %s%s" % (C["b"], task, C["x"], STATUS.get(st, st), (e.get("reason") or "")[:160],
                                         "  commit %s" % e["commit"][:9] if e.get("commit") else ""),
            "g" if st == "done" else "y")
    elif k == "publish":
        if e.get("error"):
            out(head + "🚀 发布 %s 失败：%s" % (task, e["error"][:200]), "r")
    elif k == "queue":
        st = e.get("state")
        msg = {"idle": "队列里没有就绪任务（等 CEO 按计划生成新任务）",
               "held": "就绪任务都在 hold（等你放行）：%s" % ",".join(e.get("tasks") or []),
               "waiting_quota": "就绪任务的模型链都在冷却，等配额恢复：%s" % ",".join(e.get("tasks") or [])}.get(st, st)
        out(head + "💤 " + msg, "dim")
    else:
        out(head + "%s %s" % (k, json.dumps({x: y for x, y in e.items() if x not in ("ts", "iso", "kind")}, ensure_ascii=False)[:200]), "dim")


def fmt_vis(line):
    m = re.match(r"^(\S+)\s+(.*)$", line.strip())
    if not m:
        return
    try:
        t = hm(dt.datetime.fromisoformat(m.group(1)).timestamp())
    except ValueError:
        t = m.group(1)[11:19]
    msg = m.group(2)
    head = "%s[%s]%s " % (C["dim"], t, C["x"])
    mp = re.match(r"pushed (\S+) (\w+) to (\S+)", msg)
    mr = re.match(r"opened draft PR (\S+) \((.*)\)", msg)
    if mp:
        out(head + "🚀 推送分支 %s（%s）到 GitHub %s" % (mp.group(1), mp.group(2)[:9], mp.group(3)), "bl")
    elif mr:
        num = mr.group(1).rstrip("/").split("/")[-1]
        out(head + "📬 已开草稿 PR #%s  %s  %s（机器人不合并，等你审）" % (num, mr.group(2), mr.group(1)), "bl")
    elif "fail" in msg or "error" in msg:
        out(head + "⚠ 发布：" + msg[:200], "r")


def replay_cycle(c):
    """Synthesize feed lines for a cycle recorded before events.jsonl existed."""
    t = hm(c.get("ts", 0))
    head = "%s[%s]%s " % (C["dim"], t, C["x"])
    if not c.get("task"):
        return
    r = c.get("result") or {}
    out(head + "📋 %s%s%s [%s] 周期 %s" % (C["b"], c["task"], C["x"], c.get("type"), c.get("cycle")), "c")
    for rd in c.get("rounds") or []:
        v = rd.get("verdict") or {}
        line = "第%d轮：写手 %s → 测试 exit %s → 审稿 %s 打分 %s %s" % (
            (rd.get("round") or 0) + 1, pretty_model(rd.get("writer")), rd.get("tests"), pretty_model(rd.get("reviewer")),
            scores_str(v.get("scores") or {}), v.get("verdict", "-"))
        out(line, "dim", 11)
    out("结果：%s  %s%s" % (STATUS.get(c.get("outcome"), c.get("outcome")), (c.get("reason") or "")[:120],
                          "  commit %s" % r["commit"][:9] if r.get("commit") else ""), "g" if c.get("outcome") == "done" else "y", 11)


def feed(tm, args):
    home = tm.TM_HOME
    since = time.time() - args.history * 3600
    events = read_jsonl(tm.EVENTS, since)
    covered = {e.get("cycle") for e in events if e.get("cycle")}
    out("═" * min(width(), 90), "b")
    out("TM-AM2 CEO 实时调度流   (tm watch；历史回放 %s 小时，然后实时跟随)" % args.history, "b")
    out("═" * min(width(), 90), "b")
    backlog = []
    for c in read_jsonl(tm.CYCLES, since):
        if c.get("task") and c.get("cycle") not in covered:
            backlog.append((c["ts"], "cycle", c))
    for e in events:
        backlog.append((e["ts"], "event", e))
    try:
        for ln in open(home / "visibility.log", errors="replace"):
            m = re.match(r"^(\S+)\s", ln)
            try:
                ts = dt.datetime.fromisoformat(m.group(1)).timestamp() if m else 0
            except ValueError:
                ts = 0
            if ts >= since:
                backlog.append((ts, "vis", ln))
    except OSError:
        pass
    for _ts, kind, obj in sorted(backlog, key=lambda x: x[0]):
        try:
            {"cycle": replay_cycle, "event": fmt_event, "vis": fmt_vis}[kind](obj)
        except Exception as ex:  # noqa: BLE001
            out("(跳过一条无法解析的记录: %s)" % ex, "dim")
    out("──── 以上为历史，以下实时 ────  %s" % dt.datetime.now().astimezone().strftime("%m-%d %H:%M %Z"), "b")
    if args.once:
        return 0
    fe, fv = Follower(tm.EVENTS), Follower(home / "visibility.log")
    last_beat = time.time()
    while True:
        got = False
        for ln in fe.lines():
            try:
                fmt_event(json.loads(ln))
                got = True
            except Exception:  # noqa: BLE001
                continue
        for ln in fv.lines():
            try:
                fmt_vis(ln)
                got = True
            except Exception:  # noqa: BLE001
                continue
        if got:
            last_beat = time.time()
        elif time.time() - last_beat > 600:
            act = activity(tm)
            out("%s[%s]%s … %s" % (C["dim"], hm(time.time()), C["x"], act), "dim")
            last_beat = time.time()
        time.sleep(1)


def activity(tm):
    home = tm.TM_HOME
    lock = ""
    try:
        lock = (home / "cycle.lock").read_text().strip()
    except OSError:
        pass
    cur = {}
    try:
        cur = json.loads((home / "current.json").read_text())
    except (OSError, json.JSONDecodeError):
        pass
    if lock and not cur.get("idle") and cur.get("task"):
        el = int(time.time() - (cur.get("stage_started") or cur.get("updated") or time.time()))
        return "运行中：%s 阶段 %s%s（%d 分 %02d 秒）" % (cur.get("task"), cur.get("stage"),
                                                  " · " + pretty_model(cur["model"]) if cur.get("model") else "", el // 60, el % 60)
    if lock:
        return "周期运行中（%s）" % lock
    last = cur.get("last") or {}
    return "空闲%s" % ("；上一个 %s → %s" % (last.get("task"), STATUS.get(last.get("status"), last.get("status"))) if last else "")


# ----------------------------------------------------------------- worker
def worker_logs(tm):
    try:
        return sorted(p for p in Path(tm.LOGS).glob("*.log") if LOGNAME_RE.match(p.name))
    except OSError:
        return []


def short_cmd(c):
    c = re.sub(r"^/bin/bash -lc ", "", c or "").strip("'\"")
    return c


class WorkerFmt:
    def __init__(self):
        self.in_stderr = False

    def line(self, ln):
        if not ln.strip():
            return
        if ln.startswith("--- stderr ---"):
            self.in_stderr = True
            out("── 进程结束（stderr 如下）──", "dim")
            return
        if self.in_stderr:
            out(ln[:width() - 2], "dim", wrap=False)
            return
        if ln.startswith("$ "):
            self.in_stderr = False
            c = ln[2:]
            c = re.sub(r"-o \S+|-c 'sandbox[^']*'|--skip-git-repo-check|--output-format \S+|--verbose|--no-session-persistence", "", c)
            out("⚙ 启动：" + re.sub(r"\s+", " ", c)[:300], "dim")
            return
        try:
            ev = json.loads(ln)
        except json.JSONDecodeError:
            if "[clipped" in ln and ln.startswith("{"):
                # line was clipped in the log (huge command output): recover the useful fields by regex
                m = re.search(r'"command":"((?:[^"\\]|\\.)*)"', ln)
                typ = re.search(r'"type":"(item\.\w+)"', ln)
                cmd = json.loads('"%s"' % m.group(1)) if m else "?"
                if typ and typ.group(1) == "item.completed":
                    out("  ↳ 命令完成（输出很长，日志中已截断）：%s" % short_cmd(cmd)[:width() - 30], "dim", wrap=False)
                else:
                    out("$ " + short_cmd(cmd)[:width() * 2], "c")
                return
            out(ln[:width() - 2], wrap=False)
            return
        t = ev.get("type")
        it = ev.get("item") or {}
        itype = it.get("type")
        if t == "thread.started":
            out("🧵 Codex 会话开始 %s" % ev.get("thread_id", "")[:13], "dim")
        elif t == "turn.started":
            out("▶ Codex 开始工作…", "dim")
        elif t == "item.started" and itype == "command_execution":
            out("$ " + short_cmd(it.get("command"))[:width() * 2], "c")
        elif t == "item.completed" and itype == "command_execution":
            ao = (it.get("aggregated_output") or "").rstrip().splitlines()
            code = it.get("exit_code")
            out("  ↳ exit %s，输出 %d 行" % (code, len(ao)), "g" if code == 0 else "r")
            for x in ao[-3:]:
                out("    " + x[:width() - 6], "dim", wrap=False)
        elif itype == "agent_message" and t == "item.completed":
            out("💬 " + (it.get("text") or "")[:1200], "b")
        elif itype == "reasoning" and t == "item.completed":
            out("🤔 " + (it.get("text") or "")[:400], "dim")
        elif itype == "file_change" and t == "item.completed":
            ch = it.get("changes") or []
            out("✏️  修改文件：" + ", ".join("%s(%s)" % (c.get("path", "?").split("/")[-1], c.get("kind", "")) for c in ch)[:400], "y")
        elif itype in ("todo_list",) and t in ("item.started", "item.updated", "item.completed"):
            items = it.get("items") or []
            out("📝 计划：" + " | ".join(("✔" if i.get("completed") else "·") + i.get("text", "")[:50] for i in items)[:500], "dim")
        elif t == "turn.completed":
            u = ev.get("usage") or {}
            out("🧾 本轮 tokens：输入 %s / 缓存 %s / 输出 %s" % (ktok(u.get("input_tokens")), ktok(u.get("cached_input_tokens")),
                                                     ktok((u.get("output_tokens") or 0) + (u.get("reasoning_output_tokens") or 0))), "dim")
        elif t in ("error", "turn.failed"):
            out("✖ " + json.dumps(ev, ensure_ascii=False)[:300], "r")
        elif t == "system" and ev.get("subtype") == "init":
            out("🧵 Claude 会话开始 模型 %s" % ev.get("model"), "dim")
        elif t == "assistant":
            for c in (ev.get("message") or {}).get("content") or []:
                if c.get("type") == "text" and c.get("text", "").strip():
                    out("💬 " + c["text"][:1200], "b")
                elif c.get("type") == "tool_use":
                    inp = c.get("input") or {}
                    arg = inp.get("command") or inp.get("file_path") or inp.get("pattern") or json.dumps(inp, ensure_ascii=False)
                    out("🔧 %s: %s" % (c.get("name"), str(arg)[:300]), "c")
        elif t == "user":
            for c in (ev.get("message") or {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    cont = c.get("content")
                    txt = cont if isinstance(cont, str) else " ".join(x.get("text", "") for x in cont or [] if isinstance(x, dict))
                    lines = txt.strip().splitlines()
                    out("  ↳ %s（%d 行）" % ((lines[0] if lines else "")[:width() - 20], len(lines)), "dim", wrap=False)
        elif t == "rate_limit_event":
            w = (ev.get("rate_limit_info") or {}).get("unifiedWindows") or {}
            out("📊 Claude 配额：" + "，".join("%s %.0f%%" % (k, 100 * float(v.get("utilization", 0))) for k, v in w.items()), "dim")
        elif t == "result":
            txt = ev.get("result") or ""
            out("✅ 最终回复（%s）：" % ("出错" if ev.get("is_error") else "成功"), "g" if not ev.get("is_error") else "r")
            t2 = txt.strip()
            out("   " + (t2[:700] + (" …（共 %d 字）" % len(t2) if len(t2) > 700 else "")), None)


def worker(tm, args):
    fol, cur, fmt = None, None, WorkerFmt()
    idle_said = 0
    while True:
        logs = worker_logs(tm)
        newest = logs[-1] if logs else None
        if newest and newest != cur:
            first = cur is None
            cur, fmt = newest, WorkerFmt()
            m = LOGNAME_RE.match(newest.name)
            ts, task, role, vendor, model = m.groups()
            out("═" * min(width(), 90), "b")
            out("👷 工人实时输出：%s  %s %s  （日志 %s）" % (task, pretty_model("%s:%s" % (vendor, model)), ROLE.get(role, role), newest.name), "b")
            pf = Path(str(newest) + ".prompt")
            if pf.exists():
                head = pf.read_text(errors="replace").splitlines()[:6]
                for ln in head:
                    out("│ " + ln[:width() - 4], "dim", wrap=False)
            out("═" * min(width(), 90), "b")
            fol = Follower(newest, from_end=False)
            if first:
                # backlog: only the tail of an already long log
                lines = fol.lines()
                for ln in lines[-40:]:
                    fmt.line(ln)
            idle_said = 0
        if fol:
            for ln in fol.lines():
                try:
                    fmt.line(ln)
                except Exception:  # noqa: BLE001
                    pass
        if args.once:
            return 0
        if cur and time.time() - cur.stat().st_mtime > 120 and time.time() - idle_said > 600:
            out("%s[%s]%s … %s" % (C["dim"], hm(time.time()), C["x"], activity(tm)), "dim")
            idle_said = time.time()
        time.sleep(1)


# ------------------------------------------------------------------ panel
def panel(tm):
    cfg, st = tm.load_cfg(), tm.load_state()
    q = tm.load_queue()
    now = dt.datetime.now().astimezone().strftime("%m-%d %H:%M:%S %Z")
    out("%sTM-AM2 队列 + 配额%s   %s   （每 30 秒刷新）" % (C["b"], C["x"], now))
    out("当前：" + activity(tm), "c")
    groups = {}
    for t in q:
        groups.setdefault(t.get("status"), []).append(t)
    for s in ("in_progress", "needs_review", "ready", "blocked", "handoff", "proposed", "done"):
        ts = groups.get(s) or []
        if not ts:
            continue
        ids = " ".join(t["id"] + ("(hold)" if t.get("hold") else "") for t in ts if not t["id"].startswith("smoke"))
        if ids:
            out("%-10s %2d  %s" % (PANEL.get(s, s), len(ts), ids), {"done": "g", "blocked": "r", "in_progress": "y"}.get(s))
    out("")
    sd = tm.status_dict(cfg, st)
    for v, d in sd["vendors"].items():
        parts = []
        cu = (st.get("windows", {}).get("cursor") or {}).get("usage") if v == "cursor" else None
        for n, w in d["windows"].items():
            if cu and n == "monthly":
                continue
            nm = {"five_hour": "5h", "weekly": "周", "seven_day": "7天"}.get(n, n)
            parts.append("%s %s%%（%s重置）" % (nm, w["used_pct"], tm.fmt_ts(w.get("resets_at"))[:11]))
        if cu:
            parts.append(cu.get("line") or "")
        cd = d.get("cooldown")
        out("%-7s %-5s %s%s" % (v, d.get("plan") or "", "；".join(parts) or "-",
                                "  冷却到 %s" % tm.fmt_ts(cd["until"]) if cd else ""), "r" if cd else None)
    soft = [(mk, m) for mk, m in sd["models"].items() if m["state"] in ("soft", "cool")]
    for mk, m in soft:
        out("  %s %s：%s" % (mk, STATE.get(m["state"]), m["why"][:70]), "y")
    ledger = tm.read_jsonl(tm.LEDGER, time.time() - 86400)
    agg = {}
    for r in ledger:
        a = agg.setdefault(r["vendor"], [0, 0, 0])
        a[0] += 1
        a[1] += r.get("tokens_in") or 0
        a[2] += r.get("tokens_out") or 0
    out("近 24h 调用：" + "；".join("%s %d 次 入%s/出%s" % (v, a[0], ktok(a[1]), ktok(a[2])) for v, a in agg.items()), "dim")
    return 0


def main(tm, args):
    try:
        if args.panel:
            return panel(tm)
        if args.worker:
            return worker(tm, args)
        return feed(tm, args)
    except (KeyboardInterrupt, BrokenPipeError):
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0
