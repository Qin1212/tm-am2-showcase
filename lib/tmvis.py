"""TM-AM2 visibility: live STATUS.md (Chinese) + GitHub publishing of finished task branches.

Imported lazily by tm.py.  Every public entry point is best-effort: a failure here (network, git
lock, GitHub API) is logged to $TM_HOME/visibility.log and never fails a cycle.

  status_refresh(push=True)   regenerate STATUS.md; commit+push only STATUS.md, at most every
                              PUSH_EVERY seconds (a detached helper pushes the latest state later)
  activity_set(...)/clear()   what the running cycle is doing right now ($TM_HOME/current.json)
  publish_task(tm, task, q)   push tm/<id>; done -> draft PR into the base branch; blocked -> branch only
  publish_pending(tm, q)      catch up on every done/blocked task of a publishable project
"""
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Edmonton")
PUSH_EVERY = int(os.environ.get("TM_STATUS_PUSH_EVERY", "120"))
SECRET_RE = re.compile(
    r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:ant-)?[A-Za-z0-9_\-]{16,}|"
    r"xox[abpr]-[A-Za-z0-9\-]{10,}|AKIA[0-9A-Z]{16}|(?i:bearer)\s+[A-Za-z0-9._\-]{16,}|"
    r"(?i:(?:api[_-]?key|token|secret|password)\s*[=:]\s*)\S{8,})")
STAGE_ZH = {"writing": "写代码", "fixing": "按评审意见修改", "testing": "跑测试", "reviewing": "跨厂商评审",
            "committing": "提交", "preparing": "准备工作区"}
STATUS_ZH = {"in_progress": "进行中", "ready": "就绪（排队）", "needs_review": "等待评审", "blocked": "阻塞",
             "handoff": "移交", "proposed": "提案（待你批准）", "done": "完成", "vetoed": "已否决"}
ROLE_ZH = {"writer": "编写", "reviewer": "评审", "probe": "探测"}


# ------------------------------------------------------------------ helpers
def _home():
    return Path(os.environ.get("TM_HOME", "~/.tm-am2")).expanduser()


def _repo():
    return Path(__file__).resolve().parent.parent


def _log(msg):
    try:
        with open(_home() / "visibility.log", "a") as f:
            f.write("%s %s\n" % (dt.datetime.now(TZ).isoformat(timespec="seconds"), redact(str(msg))[:2000]))
    except OSError:
        pass


def redact(s):
    return SECRET_RE.sub("[REDACTED]", s or "")


def t_local(epoch, fmt="%m-%d %H:%M"):
    if not epoch:
        return "-"
    return dt.datetime.fromtimestamp(float(epoch), TZ).strftime(fmt) + " MDT"


def _iso_epoch(s):
    try:
        return dt.datetime.fromisoformat(str(s)).timestamp()
    except (TypeError, ValueError):
        return None


def _load_json(p, default):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def _save_json(p, obj):
    tmp = "%s.tmp%d" % (p, os.getpid())
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, p)


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _cell(s, n=80):
    s = redact(str(s if s is not None else "-")).replace("|", "/").replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _git(args, cwd, timeout=60, check=False):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    p = subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=env)
    if check and p.returncode:
        raise RuntimeError("git %s: %s" % (args[0], redact(p.stderr.strip())[:300]))
    return p


def _fmt_tokens(n):
    n = n or 0
    return "%.1fk" % (n / 1000) if n >= 1000 else str(n)


# ----------------------------------------------------------------- activity
def activity_set(**kw):
    """Merge fields into $TM_HOME/current.json (task, title, project, stage, model, cycle, round)."""
    try:
        p = _home() / "current.json"
        cur = _load_json(p, {}) if kw.get("merge", True) else {}
        kw.pop("merge", None)
        if kw.get("stage") and kw.get("stage") != cur.get("stage"):
            kw.setdefault("stage_started", time.time())
        if kw.get("model") and kw.get("model") != cur.get("model"):
            kw.setdefault("model_started", time.time())
        cur.update(kw)
        cur["pid"] = os.getpid()
        cur["updated"] = time.time()
        _save_json(p, cur)
    except Exception as e:  # noqa: BLE001
        _log("activity_set failed: %r" % e)


def activity_clear(last=None):
    try:
        _save_json(_home() / "current.json", {"idle": True, "since": time.time(), "last": last or {}})
    except Exception as e:  # noqa: BLE001
        _log("activity_clear failed: %r" % e)


LOGNAME_RE = re.compile(r"^(\d{8}-\d{6})-(.+)-(writer|reviewer|probe)-([a-z]+)_(.+)\.log$")


def current_activity(ledger):
    """-> dict describing the running cycle, or {'idle': True, ...}."""
    home = _home()
    lock_txt = ""
    try:
        lock_txt = (home / "cycle.lock").read_text().strip()
    except OSError:
        pass
    m = re.search(r"pid=(\d+) since=(\S+)", lock_txt)
    if not (m and _pid_alive(m.group(1))):
        cur = _load_json(home / "current.json", {})
        return {"idle": True, "since": cur.get("since"), "last": cur.get("last") or {}}
    lock_pid, since = int(m.group(1)), _iso_epoch(m.group(2))
    cur = _load_json(home / "current.json", {})
    if cur.get("idle") and since and (cur.get("since") or 0) >= since - 1:
        return {"idle": True, "since": cur.get("since"), "last": cur.get("last") or {}}  # cycle is wrapping up
    if not cur.get("idle") and cur.get("pid") == lock_pid and cur.get("task"):
        cur["since"] = since
        cur["source"] = "cycle"
        return cur
    # older cycle code without activity hooks: infer from the step logs and the ledger
    act = {"task": None, "stage": "preparing", "since": since, "source": "inferred"}
    done_logs = {r.get("log") for r in ledger}
    running = []
    for f in (home / "logs").glob("*.log"):
        mm = LOGNAME_RE.match(f.name)
        if not mm or str(f) in done_logs:
            continue
        started = time.mktime(time.strptime(mm.group(1), "%Y%m%d-%H%M%S"))
        if since and started + 5 < since:
            continue
        running.append((started, mm))
    cyc = time.strftime("%Y%m%d-%H%M%S", time.localtime(since)) if since else None
    if running:
        started, mm = max(running, key=lambda x: x[0])
        role = mm.group(3)
        act.update(task=mm.group(2), model="%s:%s" % (mm.group(4), mm.group(5)), model_started=started,
                   stage_started=started)
        prior = [r for r in ledger if r.get("task") == act["task"] and r.get("role") == "writer"
                 and r.get("status") == "ok" and (r.get("ts") or 0) >= (since or 0) - 5]
        act["stage"] = "reviewing" if role == "reviewer" else ("fixing" if prior else "writing")
    else:
        steps = [r for r in ledger if (r.get("ts") or 0) >= (since or 0) - 5 and r.get("cycle")]
        if steps:
            last = steps[-1]
            act.update(task=last.get("task"), stage_started=last.get("ts"))
            act["stage"] = "testing" if last.get("role") == "writer" and last.get("status") == "ok" else "committing"
    act["cycle"] = cyc
    return act


def am2_repo():
    """owner/name of this repo: $TM_AM2_REPO, else git origin, else a generic placeholder."""
    env = (os.environ.get("TM_AM2_REPO") or "").strip()
    if env:
        return env
    p = _git(["remote", "get-url", "origin"], _repo())
    url = (p.stdout or "").strip()
    m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
    if m:
        return m.group(1).rstrip("/")
    return "OWNER/repo"

# ------------------------------------------------------------ STATUS.md
def build_status(tm):
    cfg, st = tm.load_cfg(), tm.load_state()
    q = tm.load_queue()
    ledger = tm.read_jsonl(tm.LEDGER)
    pub = _load_json(_home() / "publish.json", {})
    titles = {t["id"]: t.get("title", "") for t in q}
    publish_projects = set((cfg.get("publish") or {}).keys())
    now = time.time()
    L = ["# TM-AM2 实时状态", "",
         "> 最后更新：**%s**（America/Edmonton）。每个任务阶段开始和每轮 tick 结束时自动刷新，"
         "最多约每 %d 分钟推送一次到 GitHub。" % (t_local(now, "%Y-%m-%d %H:%M"), max(1, PUSH_EVERY // 60)), ""]
    # ---- current activity
    L += ["## 当前活动", ""]
    act = current_activity(ledger)
    if act.get("idle"):
        last = act.get("last") or {}
        L.append("- ⚪ **空闲**：没有正在运行的周期。")
        if last.get("task"):
            L.append("- 上一个任务：`%s` → %s（%s）" % (last["task"], STATUS_ZH.get(last.get("status"), last.get("status")),
                                                  t_local(act.get("since"))))
    else:
        task = act.get("task")
        stage = act.get("stage") or "preparing"
        L.append("- 🟢 **运行中**：任务 `%s`《%s》" % (task or "?", _cell(titles.get(task, ""), 90)))
        L.append("- 阶段：**%s**（%s）%s" % (STAGE_ZH.get(stage, stage), stage,
                                      "，第 %s 轮" % act["round"] if act.get("round") else ""))
        if act.get("model") and stage in ("writing", "fixing", "reviewing"):
            L.append("- 模型：`%s`%s，开始于 %s（已 %d 分钟）" % (
                act["model"], " (%s)" % act["effort"] if act.get("effort") else "", t_local(act.get("model_started")),
                (now - (act.get("model_started") or now)) / 60))
        elif act.get("stage_started"):
            L.append("- 本阶段开始于 %s（已 %d 分钟）" % (t_local(act["stage_started"]), (now - act["stage_started"]) / 60))
        L.append("- 周期开始于 %s（锁文件 `~/.tm-am2/cycle.lock`，同一时间只跑一个周期）" % t_local(act.get("since")))
    L.append("")
    # ---- quota
    L += ["## 配额（订阅窗口）", "", "| 厂商 | 套餐 | 窗口 | 已用 | 重置时间 | 备注 |", "|---|---|---|---|---|---|"]
    sd = tm.status_dict(cfg, st)
    for v, d in sd["vendors"].items():
        if d["kind"] == "orchestrator_only":
            L.append("| %s | %s | - | - | - | 仅由 Grok Bot 启动云端 agent，无本地配额数据 |" % (v, d.get("plan") or "-"))
            continue
        wins = list(d["windows"].items())
        age = " 快照 %d 分钟前" % ((now - d["updated"]) / 60) if d.get("updated") else ""
        cd = d.get("cooldown")
        note = ("冷却中，至 %s；" % t_local(cd["until"]) if cd else "") + age.strip()
        if d.get("reset_credits"):
            note += "；可用重置次数 %s" % d["reset_credits"]
        cu = (st["windows"].get("cursor") or {}).get("usage") if v == "cursor" else None
        if cu and wins:
            lu = tm.cursor_local_usage()
            note = ("$%.2f / $%.2f 已用；Auto %s；API %s；按需付费%s；来源 cursor.com usage-summary（每小时，%d 分钟前）；"
                    "近 24 小时本账本 %d 次调用" % (cu["used_cents"] / 100.0, cu["limit_cents"] / 100.0,
                                          (cu.get("auto_msg") or "").replace("You've used ", "").replace(" of your included total usage", ""),
                                          (cu.get("api_msg") or "").replace("You've used ", "").replace(" of your included API usage", ""),
                                          "开启" if cu.get("on_demand_enabled") else "关闭", (now - cu["updated"]) / 60, lu["calls"])
                    + ("；" + note if note and "冷却" in note else ""))
        if not wins and v == "cursor":
            u = tm.cursor_local_usage()
            cli = "CLI 报告：套餐 %s，%s" % (d.get("tier") or d.get("plan") or "?",
                                        "已登录" if d.get("authenticated") else "登录状态未知/未登录")
            L.append("| cursor | %s | 月度用量池 | 无公开配额接口（仅网页仪表盘） | 按账单周期 | %s；近 24 小时本账本：%d 次调用，"
                     "tokens %s 入 / %s 缓存 / %s 出%s |" % (
                         d.get("tier") or d.get("plan") or "-", cli, u["calls"], _fmt_tokens(u["in"]),
                         _fmt_tokens(u["cached"]), _fmt_tokens(u["out"]), "；" + note if note else ""))
        elif not wins:
            L.append("| %s | %s | - | 暂无数据 | - | %s |" % (v, d.get("plan") or "-", note or "-"))
        for i, (n, w) in enumerate(wins):
            name = {"five_hour": "5 小时", "weekly": "每周", "seven_day": "7 天", "monthly": "月度含额度"}.get(n, n)
            stale = w.get("resets_at") and w["resets_at"] < now
            pace = tm.window_pace(w)
            used = "%s%%" % w.get("used_pct")
            if pace is not None and w.get("window_min", 0) > 1440:
                used += "（窗口已过 %d%%）" % pace
            if stale:
                used += "（已重置，旧数据）"
            L.append("| %s | %s | %s | %s | %s | %s |" % (v if i == 0 else "", (d.get("plan") or "-") if i == 0 else "",
                                                     name, used, t_local(w.get("resets_at")), note if i == 0 else ""))
    cool = [(mk, m) for mk, m in sd["models"].items() if m["state"] in ("cool", "soft")]
    if cool:
        L.append("")
        for mk, m in cool:
            L.append("- `%s`：%s %s" % (mk, "冷却" if m["state"] == "cool" else "降级(soft)", _cell(m["why"], 100)))
    L.append("")
    # ---- queue
    L += ["## 任务队列", "", "| 状态 | 数量 | 任务 |", "|---|---|---|"]
    order = ["in_progress", "needs_review", "ready", "blocked", "handoff", "proposed", "done", "vetoed"]
    groups = {}
    for t in q:
        groups.setdefault(t.get("status", "?"), []).append(t)
    for s in order + [s for s in groups if s not in order]:
        ts = groups.get(s)
        if not ts:
            continue
        items = []
        for t in ts[:12]:
            hold = "（暂停）" if t.get("hold") else ""
            items.append("`%s` %s%s" % (t["id"], _cell(t.get("title", ""), 60), hold))
        more = "<br>…另 %d 个" % (len(ts) - 12) if len(ts) > 12 else ""
        L.append("| %s | %d | %s%s |" % (STATUS_ZH.get(s, s), len(ts), "<br>".join(items), more))
    held = [t["id"] for t in q if t.get("hold") and t.get("status") not in ("done", "vetoed")]
    if held:
        L += ["", "暂停中（等你放行，`bin/tm queue release`）：%s" % ", ".join("`%s`" % h for h in held)]
    L.append("")
    # ---- recent steps
    L += ["## 最近 10 个步骤", "", "| 时间 | 任务 | 角色 | 模型 | 结果 | 用时 | tokens 输入/缓存/输出 |",
          "|---|---|---|---|---|---|---|"]
    res_zh = {"ok": "✅ 成功", "limited": "⏳ 限额", "error": "❌ 出错"}
    steps = [r for r in ledger if r.get("role") != "probe"][-10:]
    for r in reversed(steps):
        res = res_zh.get(r.get("status"), r.get("status"))
        if r.get("fake"):
            res += "（模拟）"
        L.append("| %s | `%s` | %s | `%s:%s`%s | %s | %ss | %s / %s / %s |" % (
            t_local(r.get("ts")), r.get("task"), ROLE_ZH.get(r.get("role"), r.get("role")), r.get("vendor"),
            r.get("model"), " (%s)" % r["effort"] if r.get("effort") else "", res,
            int(r.get("secs") or 0), _fmt_tokens(r.get("tokens_in")), _fmt_tokens(r.get("tokens_cached")),
            _fmt_tokens(r.get("tokens_out"))))
    if not steps:
        L.append("| - | - | - | - | - | - | - |")
    L.append("")
    # ---- recently completed
    done = [t for t in q if t.get("status") == "done"]
    done.sort(key=lambda t: _iso_epoch(t.get("updated")) or 0, reverse=True)
    L += ["## 最近完成的任务", "", "| 完成时间 | 任务 | 分支 | PR | 编写 → 评审（分数） |", "|---|---|---|---|---|"]
    for t in done[:10]:
        r = t.get("result") or {}
        p = pub.get(t["id"]) or {}
        repo = p.get("repo")
        br = r.get("branch") or "tm/%s" % t["id"]
        if repo and p.get("pushed_sha"):
            brc = "[`%s`](https://github.com/%s/tree/%s)" % (br, repo, br)
        elif t.get("project") in publish_projects:
            brc = "`%s`（尚未推送）" % br
        else:
            brc = "`%s`（本地项目，不发布）" % br
        pr = "[#%s 草稿](%s)" % (p["pr_number"], p["pr_url"]) if p.get("pr_url") else (
            "推送失败：%s" % _cell(p.get("error"), 60) if p.get("error") else "-")
        if p.get("pr_base") and p.get("pr_url"):
            pr += " → `%s`" % p["pr_base"]
        sc = (r.get("verdict") or {}).get("scores") or {}
        L.append("| %s | `%s` %s | %s | %s | `%s` → `%s`（%s） |" % (
            t_local(_iso_epoch(t.get("updated"))), t["id"], _cell(t.get("title"), 50), brc, pr, r.get("writer"),
            r.get("reviewer"), "/".join(str(sc.get(k, "-")) for k in ("correctness", "tests", "goal_alignment", "waste"))))
    if not done:
        L.append("| - | - | - | - | - |")
    L += ["", "分数顺序：正确性/测试/目标契合/无浪费（满分 5）。PR 均为草稿，机器人永不合并，等你审阅。", ""]
    # ---- blockers
    L += ["## 阻塞 / 需要你处理", ""]
    blk = [t for t in q if t.get("status") in ("blocked", "needs_review", "handoff")]
    for t in blk:
        p = pub.get(t["id"]) or {}
        br = ""
        if p.get("pushed_sha") and p.get("repo"):
            b = (t.get("result") or {}).get("branch") or "tm/%s" % t["id"]
            br = "（分支已推送、未开 PR：[`%s`](https://github.com/%s/tree/%s)）" % (b, p["repo"], b)
        L.append("- `%s` %s：%s%s" % (t["id"], STATUS_ZH.get(t["status"], t["status"]), _cell(t.get("status_reason"), 220), br))
    props = [t for t in q if t.get("status") == "proposed"]
    if props:
        L.append("- %d 个提案等你批准后才会运行：%s" % (len(props), ", ".join("`%s`" % t["id"] for t in props)))
    errs = [(k, v) for k, v in pub.items() if v.get("error")]
    for k, v in errs:
        L.append("- 发布 `%s` 到 GitHub 未完成：%s" % (k, _cell(v["error"], 160)))
    if not (blk or props or errs):
        L.append("- （无）")
    L += ["", "---", "", "_由 `bin/tm status --write` 自动生成（[TM-AM2](https://github.com/%s)）。"
          "晨报在 `reports/daily/`，任务队列在 `queue/tasks.yaml`。_" % am2_repo(), ""]
    return redact("\n".join(L))


def status_write(tm):
    text = build_status(tm)
    out = _repo() / "STATUS.md"
    tmp = str(out) + ".tmp%d" % os.getpid()
    Path(tmp).write_text(text)
    os.replace(tmp, out)
    return out


def _push_now(tm, reason):
    repo = _repo()
    with open(_home() / "status-push.lock", "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        status_write(tm)  # regenerate under the lock so the latest state is what gets pushed
        if _git(["rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip() != "main":
            _log("status push skipped: tm-am2 not on main")
            return False
        _git(["add", "STATUS.md"], repo)
        if _git(["diff", "--cached", "--quiet", "HEAD", "--", "STATUS.md"], repo).returncode == 0:
            pass  # nothing new; still push in case an earlier status commit is unpushed
        else:
            msg = "status: %s (%s)" % (reason, dt.datetime.now(TZ).strftime("%m-%d %H:%M MDT"))
            p = _git(["commit", "-q", "--no-verify", "-m", msg, "--", "STATUS.md"], repo)
            if p.returncode:
                _log("status commit failed: %s" % p.stderr.strip()[:300])
                return False
        p = _git(["push", "-q", "--no-follow-tags", "origin", "HEAD:refs/heads/main"], repo, timeout=60)
        st = _load_json(_home() / "status-push.json", {})
        st["last_try"] = time.time()
        if p.returncode:
            st["last_error"] = redact(p.stderr.strip())[:300]
            _log("status push failed (will retry later): %s" % st["last_error"])
            _save_json(_home() / "status-push.json", st)
            return False
        st.update(last_push=time.time(), last_error=None, last_reason=reason)
        _save_json(_home() / "status-push.json", st)
        return True


def status_refresh(tm, push=True, reason="update"):
    """Write STATUS.md; push if the debounce window allows, else make sure a delayed push is scheduled."""
    try:
        status_write(tm)
        if not push:
            return True
        st = _load_json(_home() / "status-push.json", {})
        wait = PUSH_EVERY - (time.time() - max(st.get("last_push") or 0, st.get("last_try") or 0))
        if wait <= 0:
            return _push_now(tm, reason)
        _schedule(wait, reason)
        return True
    except Exception as e:  # noqa: BLE001
        _log("status_refresh failed: %r" % e)
        return False


def _schedule(wait, reason):
    pidf = _home() / "status-deferred.pid"
    try:
        pid = int(pidf.read_text().strip())
        if _pid_alive(pid):
            return
    except (OSError, ValueError):
        pass
    tm_py = str(_repo() / "lib" / "tm.py")
    with open(_home() / "visibility.log", "a") as out:
        p = subprocess.Popen([sys.executable, tm_py, "status", "--write", "--push", "--deferred", str(int(wait) + 2),
                              "--reason", reason], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                             start_new_session=True, close_fds=True)
    pidf.write_text(str(p.pid))


def status_deferred(tm, wait, reason):
    pidf = _home() / "status-deferred.pid"
    try:
        time.sleep(max(0, wait))
        for _ in range(3):
            st = _load_json(_home() / "status-push.json", {})
            left = PUSH_EVERY - (time.time() - max(st.get("last_push") or 0, st.get("last_try") or 0))
            if left <= 0:
                break
            time.sleep(left + 1)
        _push_now(tm, reason)
    except Exception as e:  # noqa: BLE001
        _log("deferred status push failed: %r" % e)
    finally:
        try:
            if pidf.read_text().strip() == str(os.getpid()):
                pidf.unlink()
        except OSError:
            pass


# --------------------------------------------------------------- publishing
def _gh(args, timeout=60, input_=None):
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=timeout, env=env, input=input_)


def _find_pr(repo, head):
    p = _gh(["pr", "list", "--repo", repo, "--head", head, "--state", "all", "--json",
             "number,url,state,isDraft,baseRefName,mergedAt"])
    if p.returncode:
        raise RuntimeError("gh pr list: %s" % redact(p.stderr.strip())[:200])
    prs = json.loads(p.stdout or "[]")
    prs.sort(key=lambda x: (x.get("state") != "OPEN", -x["number"]))
    return prs[0] if prs else None


def _remote_has(workdir, branch):
    p = _git(["ls-remote", "--exit-code", "--heads", "origin", branch], workdir, timeout=60)
    return p.returncode == 0, (p.stdout.split()[0] if p.returncode == 0 and p.stdout.strip() else None)


def _test_summary(task, rec):
    r = task.get("result") or {}
    tests = r.get("tests") or {}
    lines = []
    rc = tests.get("rc")
    if rc is None and rec:
        rounds = [x for x in rec.get("rounds") or [] if "tests" in x]
        rc = rounds[-1]["tests"] if rounds else None
    lines.append("- `test_cmd` exit code: **%s** (run by the pipeline outside any sandbox, on the final diff)" %
                 ("-" if rc is None else rc))
    lines.append("- Command: `%s`" % (task.get("test_cmd") or "(none)"))
    for ln in (tests.get("summary") or []):
        lines.append("- `%s`" % ln.replace("`", "'"))
    lines.append("- CI (`.github/workflows/ci.yml`) re-runs the same checks on this PR.")
    return "\n".join(lines)


def summarize_test_output(out):
    keep = []
    for ln in (out or "").splitlines():
        s = re.sub(r"\x1b\[[0-9;]*m", "", ln).strip()
        if re.search(r"(\d+ (passed|failed|errors?|skipped)|All checks passed|files? already formatted|"
                     r"Success: no issues|Found \d+ errors?|^# (pass|fail|tests) \d+)", s):
            keep.append(s[:160])
    return keep[-8:]


def _pr_body(task, rec, base, base_task):
    r = task.get("result") or {}
    v = r.get("verdict") or {}
    sc = v.get("scores") or {}
    crit = "\n".join("- [ ] %s" % c for c in task.get("acceptance") or []) or "- (none)"
    stack = ""
    if base_task:
        stack = ("\n> **Stacked PR:** this branch builds on `%s` (task %s), so it targets that branch while its PR is "
                 "unreviewed; the diff here shows only this task. Merge the parent first (GitHub then retargets this "
                 "PR to `develop`).\n" % (base, base_task))
    body = """> 🤖 **Bot work (TM-AM2 autonomous pipeline), awaiting the owner's review.** Opened as a draft. The bot never
> merges, never pushes to `develop`/`main`, and never force-pushes. 机器人产出，等待你审阅；不会自动合并。
{stack}
## Task `{id}`: {title}

**Goal:** {goal}

<details><summary>Full task spec (as given to the writer; the "no commit/push/PR" rules there bind the writer model,
the pipeline itself commits and opens this draft)</summary>

{details}

</details>

## Acceptance criteria
{crit}

## Models
- Writer: `{writer}`
- Reviewer (different vendor, adversarial): `{reviewer}`, verdict **{verdict}** after {rounds} round(s)
- Scores (0-5): correctness {c}, tests {t}, goal_alignment {g}, waste {w}

> {summary}

## Test result
{tests}

## Still missing / for the owner
- Review the diff; CHANGELOG.md was intentionally not edited by the bot (TM-AM2 rule).
- Evidence type: synthetic tests only unless stated otherwise in the module docstrings.

_Cycle `{cycle}`, commit `{commit}`. Status page: https://github.com/{am2}/blob/main/STATUS.md_
""".format(stack=stack, id=task["id"], title=task.get("title", ""), goal=task.get("goal", "-"),
           details=redact(task.get("details") or ""), crit=crit, writer=r.get("writer"), reviewer=r.get("reviewer"),
           verdict=v.get("verdict"), rounds=r.get("rounds"), c=sc.get("correctness", "-"), t=sc.get("tests", "-"),
           g=sc.get("goal_alignment", "-"), w=sc.get("waste", "-"), summary=redact(v.get("summary") or "-"),
           tests=_test_summary(task, rec), cycle=(rec or {}).get("cycle", "-"), commit=(r.get("commit") or "")[:12],
           am2=am2_repo())
    return redact(body)


def _last_cycle(tm, task_id):
    recs = [c for c in tm.read_jsonl(tm.CYCLES) if c.get("task") == task_id]
    return recs[-1] if recs else None


def publish_task(tm, task, q, cfg=None):
    """Push tm/<id> (done or blocked) and open a draft PR for done tasks. Idempotent. Returns record."""
    cfg = cfg or tm.load_cfg()
    pcfg = (cfg.get("publish") or {}).get(task.get("project"))
    if not pcfg or task.get("status") not in ("done", "blocked"):
        return None
    home = _home()
    with open(home / "publish.lock", "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        pub = _load_json(home / "publish.json", {})
        rec = pub.get(task["id"]) or {}
        try:
            rec = _publish(tm, task, q, pcfg, rec, pub)
            rec.pop("error", None)
        except Exception as e:  # noqa: BLE001
            rec["error"] = redact(str(e))[:300]
            _log("publish %s failed: %s" % (task["id"], rec["error"]))
        rec["updated"] = time.time()
        pub[task["id"]] = rec
        _save_json(home / "publish.json", pub)
        return rec


def _publish(tm, task, q, pcfg, rec, pub):
    repo, default_base = pcfg["repo"], pcfg.get("base", "develop")
    workdir = task["workdir"]
    branch = (task.get("result") or {}).get("branch") or "tm/%s" % task["id"]
    protected = {"develop", "main", "master", default_base}
    if not branch.startswith("tm/") or branch in protected:
        raise RuntimeError("refusing to push non-bot branch %s" % branch)
    sha = _git(["rev-parse", "--verify", "refs/heads/" + branch], workdir, check=True).stdout.strip()
    rec.update(repo=repo, branch=branch, status=task["status"])
    if rec.get("pushed_sha") != sha:
        # plain fast-forward push of the bot branch only: never --force, never tags, never develop/main
        p = _git(["push", "--porcelain", "--no-follow-tags", "origin", "refs/heads/%s:refs/heads/%s" % (branch, branch)],
                 workdir, timeout=120)
        if p.returncode:
            err = redact((p.stderr + p.stdout).strip())[-300:]
            if "rejected" in err or "non-fast-forward" in err or "fetch first" in err:
                raise RuntimeError("push of %s rejected (remote branch diverged; bot never force-pushes): %s" % (branch, err))
            raise RuntimeError("push of %s failed: %s" % (branch, err))
        rec.update(pushed_sha=sha, pushed_at=time.time())
        _log("pushed %s %s to %s" % (branch, sha[:10], repo))
    if task["status"] != "done":
        return rec
    existing = _find_pr(repo, branch)
    if existing:
        rec.update(pr_url=existing["url"], pr_number=existing["number"], pr_base=existing["baseRefName"],
                   pr_state=existing["state"])
        return rec
    # stacked PRs: target the parent task's branch while the parent PR is not merged
    base, base_task = default_base, None
    parent = task.get("base")
    if parent and parent.startswith("tm/"):
        ptask = next((t for t in q if (t.get("result") or {}).get("branch") == parent or "tm/%s" % t["id"] == parent), None)
        ppr = _find_pr(repo, parent)
        on_remote, _ = _remote_has(workdir, parent)
        if ppr and ppr.get("mergedAt"):
            base = default_base
        elif on_remote:
            base, base_task = parent, (ptask or {}).get("id", parent)
        else:
            rec["note"] = "parent %s not on origin; PR targets %s (diff includes parent commits)" % (parent, default_base)
    title = "[TM-AM2] %s" % task.get("title", task["id"])
    body = _pr_body(task, _last_cycle(tm, task["id"]), base, base_task)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(body)
        bodyf = f.name
    try:
        p = _gh(["pr", "create", "--repo", repo, "--draft", "--base", base, "--head", branch, "--title", title,
                 "--body-file", bodyf], timeout=90)
    finally:
        os.unlink(bodyf)
    if p.returncode:
        raise RuntimeError("gh pr create: %s" % redact(p.stderr.strip())[:300])
    url = p.stdout.strip().splitlines()[-1]
    m = re.search(r"/pull/(\d+)", url)
    rec.update(pr_url=url, pr_number=int(m.group(1)) if m else None, pr_base=base, pr_state="OPEN")
    _log("opened draft PR %s (%s -> %s)" % (url, branch, base))
    return rec


def publish_pending(tm, q=None, cfg=None):
    """Publish every done/blocked task of a publishable project that is not yet (fully) published."""
    cfg = cfg or tm.load_cfg()
    q = q if q is not None else tm.load_queue()
    projects = set((cfg.get("publish") or {}).keys())
    pub = _load_json(_home() / "publish.json", {})
    out = []
    for t in q:
        if t.get("project") not in projects or t.get("status") not in ("done", "blocked"):
            continue
        r = pub.get(t["id"]) or {}
        branch = (t.get("result") or {}).get("branch") or "tm/%s" % t["id"]
        try:
            sha = _git(["rev-parse", "--verify", "refs/heads/" + branch], t["workdir"]).stdout.strip()
        except Exception:  # noqa: BLE001
            sha = None
        if not sha:
            continue
        need = r.get("pushed_sha") != sha or (t["status"] == "done" and not r.get("pr_url")) or r.get("error")
        if need:
            out.append((t["id"], publish_task(tm, t, q, cfg)))
    return out
