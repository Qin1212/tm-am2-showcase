#!/usr/bin/env python3
"""TM-AM2: Token Maxing + Ability Maxing + Ability Matching.

One file, stdlib only.  Subcommands:
  quota status|probe|ledger|cooldown|clear   per-vendor ledger + cooldown state
  run-task TASK_ID [--role writer|reviewer]  run one step with model fallback
  cycle [--task ID]                          write -> cross-vendor review -> fix -> test -> commit
  queue list|add|set|veto                    task queue (queue/tasks.yaml)
  report [--hours 24]                        morning report -> reports/daily/YYYY-MM-DD.md
  feedback "text" [--task ID]                log the user's feedback for the CEO to triage
  models --check                             diff local CLI model lists vs config/models.yaml
  stats                                      per-model outcome stats (dynamic ability matching)
  status [--write] [--push] [--print]        live STATUS.md (Chinese) at the repo root, pushed with debounce
  publish [--task ID]                        push done/blocked tm/<id> branches; draft PRs for done tasks
State lives in $TM_HOME (default ~/.tm-am2): ledger.jsonl, state.json, cycles.jsonl, logs/.
"""
import argparse
import datetime as dt
import fcntl
import glob
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))
import miniyaml  # noqa: E402

TM_HOME = Path(os.environ.get("TM_HOME", "~/.tm-am2")).expanduser()
CONFIG = Path(os.environ.get("TM_CONFIG", REPO / "config" / "models.yaml"))
QUEUE = Path(os.environ.get("TM_QUEUE", REPO / "queue" / "tasks.yaml"))
FEEDBACK = REPO / "queue" / "feedback.md"
LEDGER = TM_HOME / "ledger.jsonl"
STATE = TM_HOME / "state.json"
CYCLES = TM_HOME / "cycles.jsonl"
LOGS = TM_HOME / "logs"
WORKTREES = TM_HOME / "worktrees"
LOCK = TM_HOME / "cycle.lock"
EVENTS = TM_HOME / "events.jsonl"
CURSOR_USAGE = TM_HOME / "cursor-usage.json"  # written by probe_cursor_usage, merged by load_state  # human-readable CEO dispatch feed (`tm watch`)
QUEUE_HEADER = """# TM-AM2 task queue. Edit by hand or with `bin/tm queue ...`.
# status: proposed | ready | in_progress | needs_review | done | blocked | vetoed | handoff
# type: one of config/models.yaml task_types. priority: P0 (highest) .. P3.
# CEO-generated tasks carry proposed_by: ceo and are listed for veto in the morning report."""

os.environ["PATH"] = os.path.expanduser("~/.local/bin") + os.pathsep + os.environ.get("PATH", "")
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")  # keep bytecode out of diffs
# Build/test junk that must never reach a diff (written to the repo's local .git/info/exclude, not committed).
JUNK_EXCLUDES = ["__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", "node_modules/",
                 ".venv/", "*.egg-info/", ".coverage", "dist/", "build/"]

LIMIT_RE = re.compile(
    r"usage limit|rate limit|hit your limit|limit reached|too many requests|\b429\b|quota exceeded|"
    r"out of (credits|usage)|upgrade to (pro|max)|try again (in|at)|spend(ing)? limit|exceeded your|"
    r"included usage|usage-based pricing",
    re.I,
)


# ------------------------------------------------------------- visibility
_CYCLE_CTX = {}  # set while cmd_cycle runs: which task/stage the live status page should show


def vis():
    """lib/tmvis.py (STATUS.md + GitHub publishing), or None if it cannot load. Never fails a cycle."""
    try:
        import tmvis
        return tmvis
    except Exception as e:  # noqa: BLE001
        print("  (visibility disabled: %s)" % e)
        return None


def vis_act(**kw):
    v = vis()
    if v:
        v.activity_set(**kw)


def vis_stage(reason, **kw):
    """Record the running cycle's stage and refresh STATUS.md (debounced push). Best-effort."""
    v = vis()
    if not v:
        return
    try:
        if kw:
            v.activity_set(**kw)
        v.status_refresh(sys.modules[__name__], push=os.environ.get("TM_NO_STATUS_PUSH") != "1", reason=reason)
    except Exception as e:  # noqa: BLE001
        print("  (status update failed: %s)" % e)


# ----------------------------------------------------------------- utilities
def now():
    return time.time()


def fmt_ts(epoch):
    if not epoch:
        return "-"
    return dt.datetime.fromtimestamp(float(epoch)).astimezone().strftime("%m-%d %H:%M %Z")


def iso(epoch=None):
    return dt.datetime.fromtimestamp(epoch or now()).astimezone().isoformat(timespec="seconds")


def ensure_home():
    for p in (TM_HOME, LOGS, WORKTREES):
        p.mkdir(parents=True, exist_ok=True)


def load_cfg():
    return miniyaml.load(CONFIG)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    tmp = str(path) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def load_state():
    st = load_json(STATE, {})
    st.setdefault("cooldowns", {})
    st.setdefault("windows", {})
    # Cursor plan usage lives in its own file so a probe never races a running cycle's state.json writes
    cu = load_json(CURSOR_USAGE, None)
    if isinstance(cu, dict) and (cu.get("usage") or {}).get("updated", 0) > \
            ((st["windows"].get("cursor") or {}).get("usage") or {}).get("updated", 0):
        st["windows"].setdefault("cursor", {}).update(cu)
    return st


def save_state(st):
    ensure_home()
    save_json(STATE, st)


def ledger_append(rec):
    ensure_home()
    rec.setdefault("ts", now())
    rec.setdefault("iso", iso(rec["ts"]))
    with open(LEDGER, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def event(kind, **kw):
    """Append one CEO feed event to events.jsonl (read by `tm watch`). Best-effort, never fails a cycle."""
    try:
        ensure_home()
        rec = {"ts": now(), "kind": kind}
        rec["iso"] = iso(rec["ts"])
        rec.update(kw)
        if _CYCLE_CTX.get("cycle") and "cycle" not in rec:
            rec["cycle"] = _CYCLE_CTX["cycle"]
        with open(EVENTS, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001
        pass


def read_jsonl(path, since=0):
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if r.get("ts", 0) >= since:
                    out.append(r)
    except FileNotFoundError:
        pass
    return out


def vendor_bin(cfg, vendor):
    return os.path.expanduser(cfg["vendors"][vendor].get("bin", vendor))


def model_key(entry):
    return "%s:%s" % (entry["vendor"], entry["model"])


def model_cost(cfg, entry):
    return (cfg.get("models", {}).get(model_key(entry)) or {}).get("cost", "standard")


# ------------------------------------------------------- reset-time parsing
def parse_reset(text, ref=None):
    """Best-effort reset epoch from a limit error message; None if unknown."""
    ref = ref or now()
    if not text:
        return None
    m = re.search(r"limit reached\|(\d{9,11})", text)  # "Claude AI usage limit reached|1790000000"
    if m:
        return int(m.group(1))
    m = re.search(r"try again in ((?:\d+\s*(?:days?|hours?|hrs?|minutes?|mins?|seconds?|secs?)[\s,and]*)+)", text, re.I)
    if m:
        secs = 0
        for n, unit in re.findall(r"(\d+)\s*(day|hour|hr|minute|min|second|sec)", m.group(1), re.I):
            secs += int(n) * {"day": 86400, "hour": 3600, "hr": 3600, "minute": 60, "min": 60,
                              "second": 1, "sec": 1}[unit.lower()]
        if secs:
            return ref + secs
    m = re.search(r"(?:try again at|resets?(?: at)?)\s+([A-Z][a-z]{2,8}\s+\d{1,2}(?:st|nd|rd|th)?,?\s+(?:\d{4}\s+)?)?"
                  r"(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)", text, re.I)
    if m:
        date_part, hh, mm, ap = m.group(1), int(m.group(2)), int(m.group(3) or 0), m.group(4).lower()
        if hh == 12:
            hh = 0
        if ap.startswith("p"):
            hh += 12
        base = dt.datetime.fromtimestamp(ref).astimezone()
        if date_part:
            clean = re.sub(r"(st|nd|rd|th)", "", date_part).replace(",", "").split()
            try:
                mon = dt.datetime.strptime(clean[0][:3], "%b").month
                day = int(clean[1])
                year = int(clean[2]) if len(clean) > 2 else base.year
                return base.replace(year=year, month=mon, day=day, hour=hh, minute=mm, second=0).timestamp()
            except (ValueError, IndexError):
                pass
        cand = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand.timestamp() <= ref:
            cand += dt.timedelta(days=1)
        return cand.timestamp()
    return None


# ------------------------------------------------------------ availability
def set_cooldown(st, key, until, reason, source="error"):
    st["cooldowns"][key] = {"until": until, "reason": reason[:300], "set_at": now(), "source": source}


def active_cooldown(st, key):
    c = st["cooldowns"].get(key)
    if c and c.get("until", 0) > now():
        return c
    return None


def window_list(st, vendor):
    w = st["windows"].get(vendor) or {}
    return [(name, d) for name, d in w.items() if isinstance(d, dict) and "used_pct" in d]


def availability(cfg, st, entry):
    """-> (state, reason, until) with state in ok|soft|cool|external."""
    vendor = entry["vendor"]
    vcfg = cfg["vendors"].get(vendor, {})
    if vcfg.get("kind") == "orchestrator_only" or model_cost(cfg, entry) == "external":
        return "external", "orchestrator-only (Grok Bot launches it)", None
    for key in (vendor, model_key(entry)):
        c = active_cooldown(st, key)
        if c:
            return "cool", "%s: %s" % (key, c["reason"]), c["until"]
    hard, soft = vcfg.get("hard_pct", 97), vcfg.get("soft_pct", 80)
    premium = model_cost(cfg, entry) == "premium"
    t = now()
    for name, d in window_list(st, vendor):
        if d.get("resets_at") and d["resets_at"] < t:
            continue  # stale snapshot; window already reset
        if d["used_pct"] >= hard:
            return "cool", "%s window %s%% used" % (name, d["used_pct"]), d.get("resets_at")
    if premium:
        for name, d in window_list(st, vendor):
            if d.get("resets_at") and d["resets_at"] < t:
                continue
            if d["used_pct"] >= soft:
                return "soft", "%s window %s%% >= soft %s%%" % (name, d["used_pct"], soft), None
            pace = window_pace(d)
            if pace is not None and d["used_pct"] > pace + vcfg.get("pace_margin_pct", 15) and d.get("window_min", 0) > 1440:
                return "soft", "%s ahead of pace (%s%% used vs %d%% elapsed)" % (name, d["used_pct"], pace), None
    return "ok", "", None


def window_pace(d):
    """Percent of the window elapsed (for weekly pacing)."""
    if not d.get("resets_at") or not d.get("window_min"):
        return None
    left = d["resets_at"] - now()
    total = d["window_min"] * 60
    return max(0, min(100, int(100 * (1 - left / total))))


def update_windows(st, vendor, windows, extra=None):
    cur = st["windows"].setdefault(vendor, {})
    cur.update(windows)
    cur["updated"] = now()
    if extra:
        cur.update(extra)


# ----------------------------------------------------------------- probes
def probe_codex(cfg, st, timeout=20):
    """Zero-token probe via `codex app-server` JSON-RPC account/rateLimits/read."""
    msgs = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize",
         "params": {"clientInfo": {"name": "tm-am2", "title": "tm-am2", "version": "0.1"}}},
        {"jsonrpc": "2.0", "method": "initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "account/rateLimits/read"},
    ]
    try:
        p = subprocess.Popen([vendor_bin(cfg, "codex"), "app-server"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                             start_new_session=True)
        for m in msgs:
            p.stdin.write(json.dumps(m) + "\n")
        p.stdin.flush()
        deadline = now() + timeout
        result = None
        while now() < deadline:
            line = p.stdout.readline()
            if not line:
                break
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("id") == 1:
                result = d.get("result") or {"error": d.get("error")}
                break
    finally:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except Exception:
            pass
    if not result or "rateLimits" not in result:
        return {"ok": False, "error": str(result)[:300]}
    rl = result["rateLimits"]
    win = {}
    for slot, name in (("primary", None), ("secondary", None)):
        d = rl.get(slot)
        if d:
            mins = d.get("windowDurationMins") or 0
            nm = "five_hour" if mins == 300 else "weekly" if mins == 10080 else "%dmin" % mins
            win[nm] = {"used_pct": d.get("usedPercent", 0), "resets_at": d.get("resetsAt"), "window_min": mins}
    credits = (result.get("rateLimitResetCredits") or {}).get("availableCount", 0)
    update_windows(st, "codex", win, {"plan": rl.get("planType"), "reset_credits": credits,
                                     "ordinary_allowed": result.get("ordinaryUsageAllowed"),
                                     "limit_reached_type": rl.get("rateLimitReachedType")})
    return {"ok": True, "windows": win, "plan": rl.get("planType"), "reset_credits": credits}


def probe_cursor(cfg, st, timeout=30):
    """What the Cursor CLI itself reports (0 tokens): login state, plan tier, CLI version.
    The CLI has no usage/quota command; plan usage (monthly window) comes from probe_cursor_usage() (dashboard
    usage-summary with the CLI's own login), per-call token usage from `agent -p --output-format json` (ledger)."""
    info = {}
    try:
        for sub in ("about", "status"):
            p = subprocess.run([vendor_bin(cfg, "cursor"), sub, "--format", "json"], capture_output=True, text=True,
                               timeout=timeout, stdin=subprocess.DEVNULL)
            d = json.loads(p.stdout or "{}")
            if sub == "about":
                info.update(tier=d.get("subscriptionTier"), cli_version=d.get("cliVersion"),
                            cli_latest=d.get("latestStatus"))
            else:
                info["authenticated"] = bool(d.get("isAuthenticated"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}
    cur = st["windows"].setdefault("cursor", {})
    cur.update(info)
    cur["plan"] = (info.get("tier") or "").lower() or cur.get("plan")
    cur["updated"] = now()
    return {"ok": True, **info}


CURSOR_AUTH = Path(os.path.expanduser(os.environ.get("TM_CURSOR_AUTH", "~/.config/cursor/auth.json")))


def probe_cursor_usage(cfg, st, force=False, min_interval=3600, timeout=20):
    """Zero-token, read-only Cursor plan usage (owner-approved 2026-09-28): the Cursor CLI's own login token from
    ~/.config/cursor/auth.json as the dashboard session cookie -> GET https://cursor.com/api/usage-summary.
    Throttled to once per `min_interval` s. Stores a `monthly` window (used_pct of the included pool, resets at the
    billing-cycle end) plus details under windows.cursor.usage. The token is never logged or stored elsewhere."""
    import base64
    import urllib.error
    import urllib.request
    cur = st["windows"].setdefault("cursor", {})
    last = (cur.get("usage") or {}).get("updated") or 0
    if not force and now() - last < min_interval:
        return {"ok": True, "skipped": "fresh (%d min old)" % ((now() - last) / 60), **(cur.get("usage") or {})}
    try:
        tok = json.loads(CURSOR_AUTH.read_text())["accessToken"]
        pl = tok.split(".")[1]
        uid = json.loads(base64.urlsafe_b64decode(pl + "=" * (-len(pl) % 4)))["sub"].split("|")[-1]
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "no usable Cursor CLI login token (%s)" % type(e).__name__}
    req = urllib.request.Request("https://cursor.com/api/usage-summary", headers={
        "Cookie": "WorkosCursorSessionToken=%s%%3A%%3A%s" % (uid, tok), "Origin": "https://cursor.com",
        "Referer": "https://cursor.com/dashboard", "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) tm-am2-quota-probe"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        cur["usage_error"] = {"at": now(), "status": e.code}
        return {"ok": False, "error": "usage-summary HTTP %s" % e.code}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "usage-summary %s" % type(e).__name__}
    plan = (d.get("individualUsage") or {}).get("plan") or {}
    od = (d.get("individualUsage") or {}).get("onDemand") or {}

    def ep(x):
        try:
            return dt.datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    start, end = ep(d.get("billingCycleStart")), ep(d.get("billingCycleEnd"))
    used, limit = plan.get("used") or 0, plan.get("limit") or 0
    dollar_pct = round(100.0 * used / limit, 2) if limit else 0.0
    # Gate on Cursor's own totalPercentUsed (Auto+API pools incl. bonus credits). The $used/$limit ratio hits 100%
    # once the included base allowance is spent even while bonus credits keep the pools far from exhausted (a Cursor dashboard quirk).
    tp = plan.get("totalPercentUsed")
    pct = round(float(tp), 2) if isinstance(tp, (int, float)) else dollar_pct
    u = {"membership": d.get("membershipType"), "used_cents": used, "limit_cents": limit,
         "remaining_cents": plan.get("remaining"), "pct": pct, "auto_pct": plan.get("autoPercentUsed"),
         "api_pct": plan.get("apiPercentUsed"), "total_pct": plan.get("totalPercentUsed"),
         "bonus_cents": (plan.get("breakdown") or {}).get("bonus"), "on_demand_enabled": bool(od.get("enabled")),
         "on_demand_used_cents": od.get("used"), "cycle_start": start, "cycle_end": end,
         "auto_msg": d.get("autoModelSelectedDisplayMessage"), "api_msg": d.get("namedModelSelectedDisplayMessage"),
         "updated": now(), "source": "cursor.com/api/usage-summary"}
    u["dollar_pct"] = dollar_pct
    u["line"] = "总用量 %s%%（Auto %s%% / API %s%%）；基础 $%.2f / $%.2f + 赠送 $%.2f；按需付费%s；%s 重置" % (
        pct, round(plan.get("autoPercentUsed") or 0, 1), round(plan.get("apiPercentUsed") or 0, 1),
        used / 100.0, limit / 100.0, ((plan.get("breakdown") or {}).get("bonus") or 0) / 100.0,
        "开启" if u["on_demand_enabled"] else "关闭", fmt_ts(end)[:11])
    cur["usage"] = u
    cur.pop("usage_error", None)
    cur["monthly"] = {"used_pct": pct, "resets_at": end,
                      "window_min": int((end - start) / 60) if start and end else 43200}
    cur["plan"] = d.get("membershipType") or cur.get("plan")
    cur["updated"] = now()
    try:
        save_json(CURSOR_USAGE, {"usage": u, "monthly": cur["monthly"], "plan": cur["plan"]})
    except OSError:
        pass
    return {"ok": True, **u}


def codex_windows_from_rollout(thread_id):
    files = glob.glob(os.path.expanduser("~/.codex/sessions/**/*%s*.jsonl" % thread_id), recursive=True)
    last = None
    for fpath in files:
        with open(fpath) as f:
            for line in f:
                if '"rate_limits"' in line:
                    try:
                        last = json.loads(line)["payload"]["rate_limits"]
                    except (KeyError, json.JSONDecodeError):
                        pass
    if not last:
        return None
    win = {}
    for slot in ("primary", "secondary"):
        d = last.get(slot)
        if d:
            mins = d.get("window_minutes") or 0
            nm = "five_hour" if mins == 300 else "weekly" if mins == 10080 else "%dmin" % mins
            win[nm] = {"used_pct": d.get("used_percent", 0), "resets_at": d.get("resets_at"), "window_min": mins}
    return win, last.get("plan_type"), last.get("rate_limit_reached_type")


# ---------------------------------------------------- heavy process guard
def count_heavy():
    procs = {}
    for d in glob.glob("/proc/[0-9]*"):
        try:
            pid = int(os.path.basename(d))
            if pid == os.getpid():
                continue
            argv = open(d + "/cmdline", "rb").read().split(b"\0")
            argv = [a.decode(errors="ignore") for a in argv if a]
            ppid = int(open(d + "/stat").read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        names = [os.path.basename(a) for a in argv[:3]]
        heavy = ("codex" in names and "exec" in argv) or \
                (("claude" in names or "claude-sub" in names or "agent" in names or "cursor-agent" in names)
                 and ("-p" in argv or "--print" in argv))
        if heavy:
            procs[pid] = ppid
    return sum(1 for pid, ppid in procs.items() if ppid not in procs)


def wait_for_slot(cfg, max_wait=900):
    limit = cfg["defaults"].get("max_heavy_procs", 2)
    t0 = now()
    while count_heavy() >= limit:
        if now() - t0 > max_wait:
            return False
        time.sleep(20)
    return True


# ---------------------------------------------------------------- adapters
def _run(cmd, cwd, timeout, logf, env=None):
    """Run a worker CLI. stdout is streamed into logf line by line as it arrives (so `tm watch --worker` can follow
    a running worker); very long lines are clipped in the log only, the caller gets the full output."""
    t0 = now()
    with open(logf, "a") as lf:
        lf.write("\n$ %s\n" % " ".join(shlex.quote(c) if len(c) < 200 else "<prompt %d chars>" % len(c) for c in cmd))
    p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True, env=env)
    out_parts, err_parts = [], []
    cap = 8 * 1024 * 1024  # stop copying to the log past 8 MB (output is still collected in memory)

    def pump_out():
        written = 0
        with open(logf, "a") as lf:
            for line in p.stdout:
                out_parts.append(line)
                if written < cap:
                    clip = line if len(line) <= 6000 else line[:6000] + ' ...[clipped %d chars]\n' % (len(line) - 6000)
                    lf.write(clip)
                    lf.flush()
                    written += len(clip)

    def pump_err():
        for line in p.stderr:
            err_parts.append(line)

    th = [threading.Thread(target=pump_out, daemon=True), threading.Thread(target=pump_err, daemon=True)]
    for t in th:
        t.start()
    try:
        p.wait(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
        timed_out = True
    for t in th:
        t.join(timeout=30)
    out, err = "".join(out_parts), "".join(err_parts)
    with open(logf, "a") as lf:
        lf.write("\n--- stderr ---\n" + err[-5000:] + "\n")
    return p.returncode, out, err, timed_out, now() - t0


def fake_limit(entry):
    spec = os.environ.get("TM_FAKE_LIMIT", "")
    for s in filter(None, (x.strip() for x in spec.split(","))):
        if s in (entry["vendor"], model_key(entry)):
            return True
    return False


def run_codex(cfg, entry, prompt, workdir, role, timeout, logf):
    vcfg = cfg["vendors"]["codex"]
    lastmsg = str(logf) + ".last"
    sandbox = vcfg.get("sandbox_write" if role == "writer" else "sandbox_review", "read-only")
    cmd = [vendor_bin(cfg, "codex"), "exec", "--skip-git-repo-check", "--json", "-m", entry["model"],
           "-s", sandbox, "-C", workdir, "-o", lastmsg]
    if entry.get("effort"):
        cmd += ["-c", 'model_reasoning_effort="%s"' % entry["effort"]]
    roots = [os.path.expanduser(r) for r in vcfg.get("sandbox_writable_roots") or []]
    if sandbox == "workspace-write" and roots:
        # e.g. ~/.cache/uv: `uv run --offline` needs to lock/write its cache, which the sandbox mounts read-only
        cmd += ["-c", "sandbox_workspace_write.writable_roots=%s" % json.dumps(roots)]
    cmd.append(prompt)
    rc, out, err, timed_out, secs = _run(cmd, workdir, timeout, logf)
    res = {"rc": rc, "secs": round(secs, 1), "timed_out": timed_out, "tokens_in": 0, "tokens_out": 0,
           "tokens_cached": 0, "text": "", "errors": []}
    thread = None
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        if t == "thread.started":
            thread = ev.get("thread_id")
        elif t == "turn.completed":
            u = ev.get("usage") or {}
            res["tokens_in"] += u.get("input_tokens", 0)
            res["tokens_cached"] += u.get("cached_input_tokens", 0)
            res["tokens_out"] += u.get("output_tokens", 0) + u.get("reasoning_output_tokens", 0)
        elif t == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
            res["text"] = ev["item"].get("text", "")
        elif t in ("error", "turn.failed"):
            msg = ev.get("message") or (ev.get("error") or {}).get("message") or json.dumps(ev)
            res["errors"].append(msg)
    if os.path.exists(lastmsg):
        res["text"] = open(lastmsg).read() or res["text"]
    blob = "\n".join(res["errors"]) + "\n" + err[-3000:]
    res["limited"] = bool(res["errors"] or rc) and bool(LIMIT_RE.search(blob))
    res["ok"] = rc == 0 and not timed_out and not res["limited"] and not res["errors"]
    res["error_text"] = blob.strip()[-600:] if not res["ok"] else ""
    res["windows"] = None
    if thread:
        got = codex_windows_from_rollout(thread)
        if got:
            res["windows"], plan, reached = got
            res["plan"] = plan
    return res


def run_claude(cfg, entry, prompt, workdir, role, timeout, logf, test_cmd=None):
    cmd = [vendor_bin(cfg, "claude"), "-p", prompt, "--model", entry["model"], "--output-format",
           "stream-json", "--verbose", "--no-session-persistence"]
    if entry.get("effort"):
        cmd += ["--effort", entry["effort"]]
    if role == "writer":
        tools = ["Read", "Edit", "Write", "Glob", "Grep", "Bash(python3 *)", "Bash(pytest *)",
                 "Bash(ls *)", "Bash(git status*)", "Bash(git diff*)", "Bash(bash *)"]
        if test_cmd:
            tools.append("Bash(%s*)" % test_cmd.split()[0])
        cmd += ["--permission-mode", "acceptEdits", "--permission-prompts", "none", "--allowedTools", *tools]
    else:
        cmd += ["--tools", ""]
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)  # subscription only, never API credits
    rc, out, err, timed_out, secs = _run(cmd, workdir, timeout, logf, env=env)
    res = {"rc": rc, "secs": round(secs, 1), "timed_out": timed_out, "tokens_in": 0, "tokens_out": 0,
           "tokens_cached": 0, "text": "", "errors": [], "windows": None}
    rejected, reset_at, is_error = False, None, False
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        if t == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            win = {}
            for nm, d in (info.get("unifiedWindows") or {}).items():
                win[nm] = {"used_pct": round(100 * float(d.get("utilization", 0)), 1),
                           "resets_at": d.get("resetsAt"),
                           "window_min": 300 if nm == "five_hour" else 10080 if nm.startswith("seven_day") else 0}
            res["windows"] = win
            res["limit_type"] = info.get("rateLimitType")
            if info.get("status") == "rejected":
                rejected, reset_at = True, info.get("resetsAt")
        elif t == "result":
            is_error = bool(ev.get("is_error"))
            res["text"] = ev.get("result") or ""
            u = ev.get("usage") or {}
            res["tokens_in"] = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
            res["tokens_cached"] = u.get("cache_read_input_tokens", 0)
            res["tokens_out"] = u.get("output_tokens", 0)
            res["notional_usd"] = ev.get("total_cost_usd")
            if is_error:
                res["errors"].append(res["text"] or ev.get("subtype", "error"))
    blob = "\n".join(res["errors"]) + "\n" + err[-3000:]
    res["limited"] = rejected or ((is_error or rc != 0) and bool(LIMIT_RE.search(blob)))
    if res["limited"]:
        res["reset_at"] = reset_at or parse_reset(blob)
    res["ok"] = rc == 0 and not timed_out and not is_error and not res["limited"]
    res["error_text"] = blob.strip()[-600:] if not res["ok"] else ""
    return res


def run_cursor(cfg, entry, prompt, workdir, role, timeout, logf):
    """Cursor CLI (`agent -p`, logged-in account, no API key). Writer: --force (auto-approve tools) inside
    --sandbox; reviewer: --mode ask (read-only). Cursor models encode effort in the model name."""
    vcfg = cfg["vendors"]["cursor"]
    cmd = [vendor_bin(cfg, "cursor"), "-p", prompt, "--output-format", "json", "--model", entry["model"],
           "--trust", "--workspace", workdir]
    if role == "writer":
        cmd += ["--force", "--sandbox", vcfg.get("sandbox_write", "enabled")]
    else:
        cmd += ["--mode", "ask"]
    env = dict(os.environ)
    env.pop("CURSOR_API_KEY", None)  # subscription sign-in only, never an API key
    rc, out, err, timed_out, secs = _run(cmd, workdir, timeout, logf, env=env)
    res = {"rc": rc, "secs": round(secs, 1), "timed_out": timed_out, "tokens_in": 0, "tokens_out": 0,
           "tokens_cached": 0, "text": "", "errors": [], "windows": None}
    ev = None
    for line in reversed(out.strip().splitlines()):
        try:
            ev = json.loads(line)
            break
        except json.JSONDecodeError:
            continue
    is_error = True
    if isinstance(ev, dict):
        is_error = bool(ev.get("is_error")) or ev.get("subtype") not in (None, "success")
        res["text"] = ev.get("result") or ""
        u = ev.get("usage") or {}
        res["tokens_in"] = (u.get("inputTokens") or 0) + (u.get("cacheWriteTokens") or 0)
        res["tokens_cached"] = u.get("cacheReadTokens") or 0
        res["tokens_out"] = u.get("outputTokens") or 0
        if is_error:
            res["errors"].append(res["text"] or ev.get("subtype") or "error")
    elif rc == 0 and not timed_out:
        res["errors"].append("no JSON result from cursor agent")
    blob = "\n".join(res["errors"]) + "\n" + err[-3000:] + ("\n" + out[-1500:] if not ev else "")
    res["limited"] = (is_error or rc != 0) and bool(LIMIT_RE.search(blob))
    if res["limited"]:
        res["reset_at"] = parse_reset(blob)
    res["ok"] = rc == 0 and not timed_out and not is_error and not res["limited"]
    res["error_text"] = blob.strip()[-600:] if not res["ok"] else ""
    return res


def call_model(cfg, st, entry, prompt, workdir, role, task_id, timeout, test_cmd=None, cycle_id=None):
    """Run one model; update ledger, windows, cooldowns. Returns result dict."""
    ensure_home()
    logf = LOGS / ("%s-%s-%s-%s.log" % (time.strftime("%Y%m%d-%H%M%S"), task_id, role, model_key(entry).replace(":", "_")))
    try:
        Path(str(logf) + ".prompt").write_text(prompt)
    except OSError:
        pass
    event("dispatch", task=task_id, role=role, model=model_key(entry), effort=entry.get("effort"), log=str(logf),
          prompt_chars=len(prompt), prompt_head="\n".join(prompt.splitlines()[:15]))
    if fake_limit(entry):
        msg = ("[TM_FAKE_LIMIT] You've hit your usage limit. Upgrade to Pro or try again in 1 hour 30 minutes.")
        res = {"ok": False, "limited": True, "fake": True, "error_text": msg, "text": "", "secs": 0,
               "tokens_in": 0, "tokens_out": 0, "tokens_cached": 0, "windows": None}
        res["reset_at"] = parse_reset(msg)
    else:
        if not wait_for_slot(cfg):
            return {"ok": False, "limited": False, "error_text": "box busy: too many heavy CLI processes", "busy": True}
        if entry["vendor"] == "codex":
            res = run_codex(cfg, entry, prompt, workdir, role, timeout, logf)
        elif entry["vendor"] == "claude":
            res = run_claude(cfg, entry, prompt, workdir, role, timeout, logf, test_cmd)
        elif entry["vendor"] == "cursor" and model_cost(cfg, entry) != "external":
            res = run_cursor(cfg, entry, prompt, workdir, role, timeout, logf)
        else:
            return {"ok": False, "error_text": "vendor %s not callable from box" % entry["vendor"]}
    if res.get("timed_out") and not res.get("error_text"):
        res["error_text"] = "timed out after %ss with no result (killed)" % int(res.get("secs") or timeout)
    if res.get("windows"):
        update_windows(st, entry["vendor"], res["windows"], {"plan": res.get("plan")} if res.get("plan") else None)
    if res.get("limited"):
        reset_at = res.get("reset_at")
        if entry["vendor"] == "codex" and not res.get("fake"):
            pr = probe_codex(cfg, st)
            if pr.get("ok"):
                full = [d["resets_at"] for d in pr["windows"].values() if d["used_pct"] >= 99 and d.get("resets_at")]
                reset_at = max(full) if full else reset_at
        reset_at = reset_at or parse_reset(res.get("error_text", "")) or now() + 3600 * (
            cfg["vendors"].get(entry["vendor"], {}).get("cooldown_hours") or cfg["defaults"].get("cooldown_hours", 5))
        key = model_key(entry) if "opus" in str(res.get("limit_type", "")) or "fable" in str(res.get("limit_type", "")) else entry["vendor"]
        set_cooldown(st, key, reset_at, res.get("error_text", "limit")[:300], "fake" if res.get("fake") else "error")
        res["reset_at"] = reset_at
    save_state(st)
    ledger_append({"vendor": entry["vendor"], "model": entry["model"], "effort": entry.get("effort"),
                   "task": task_id, "role": role, "cycle": cycle_id,
                   "status": "ok" if res.get("ok") else "limited" if res.get("limited") else "error",
                   "fake": bool(res.get("fake")), "secs": res.get("secs"), "tokens_in": res.get("tokens_in", 0),
                   "tokens_cached": res.get("tokens_cached", 0), "tokens_out": res.get("tokens_out", 0),
                   "reset_at": res.get("reset_at"), "error": (res.get("error_text") or "")[:300],
                   "log": str(logf)})
    event("call_done", task=task_id, role=role, model=model_key(entry), log=str(logf),
          status="ok" if res.get("ok") else "limited" if res.get("limited") else "error", secs=res.get("secs"),
          tokens_in=res.get("tokens_in", 0), tokens_cached=res.get("tokens_cached", 0),
          tokens_out=res.get("tokens_out", 0), error=(res.get("error_text") or "")[:300],
          reset_at=res.get("reset_at"), text_tail=(res.get("text") or "")[-600:])
    res["entry"] = entry
    res["log"] = str(logf)
    return res


def chain_for(cfg, task_type):
    tt = cfg["task_types"].get(task_type)
    if not tt:
        raise SystemExit("unknown task type %r (see config/models.yaml task_types)" % task_type)
    return tt["chain"]


def run_with_fallback(cfg, st, chain, prompt, workdir, role, task_id, timeout, exclude_vendors=(),
                      test_cmd=None, cycle_id=None, log=print):
    """Try chain entries in order (ok first, then soft). Returns (result|None, info)."""
    attempts, tried = [], set()
    max_attempts = cfg["defaults"].get("max_attempts_per_step", 3)
    external = [e for e in chain if availability(cfg, st, e)[0] == "external"]
    for pass_state in ("ok", "soft"):
        for entry in chain:
            if entry["vendor"] in exclude_vendors or model_key(entry) in tried:
                continue
            state, why, until = availability(cfg, st, entry)
            if state != pass_state:
                continue
            if len(attempts) >= max_attempts:
                break
            tried.add(model_key(entry))
            try:
                states = []
                for e2 in chain:
                    s2, w2, _u2 = availability(cfg, st, e2)
                    if e2["vendor"] in exclude_vendors:
                        s2, w2 = "excluded", "same vendor as writer (cross-vendor review rule)"
                    states.append({"model": model_key(e2), "cost": model_cost(cfg, e2), "state": s2, "why": w2})
                event("route", task=task_id, role=role, chosen=model_key(entry), effort=entry.get("effort"),
                      pass_state=pass_state, soft_why=why if state == "soft" else "", chain=states,
                      attempt=len(attempts) + 1)
            except Exception:  # noqa: BLE001
                pass
            if _CYCLE_CTX.get("task") == task_id:
                vis_stage("%s %s %s" % (task_id, _CYCLE_CTX.get("stage", role), model_key(entry)),
                          model=model_key(entry), effort=entry.get("effort"))
            log("  -> %s %s (%s)%s" % (role, model_key(entry), entry.get("effort", "-"),
                                        " [soft: %s]" % why if state == "soft" else ""))
            res = call_model(cfg, st, entry, prompt, workdir, role, task_id, timeout, test_cmd, cycle_id)
            attempts.append({"model": model_key(entry), "ok": res.get("ok"), "limited": res.get("limited"),
                             "error": (res.get("error_text") or "")[:200]})
            if res.get("ok"):
                return res, {"attempts": attempts}
            if res.get("busy"):
                return None, {"attempts": attempts, "reason": "box busy"}
            log("     %s: %s" % ("LIMITED until " + fmt_ts(res.get("reset_at")) if res.get("limited") else "error",
                                 (res.get("error_text") or "")[:160].replace("\n", " ")))
    cooling = [availability(cfg, st, e) for e in chain if e["vendor"] not in exclude_vendors]
    nxt = min([u for s, w, u in cooling if s == "cool" and u] or [0]) or None
    info = {"attempts": attempts, "next_available": nxt}
    if external and not any(a["ok"] for a in attempts):
        info["handoff"] = model_key(external[0])
    info["reason"] = "no model in chain succeeded" if attempts else "all models in chain unavailable"
    return None, info


# -------------------------------------------------------------------- queue
def load_queue():
    if not QUEUE.exists():
        return []
    return miniyaml.load(QUEUE) or []


def save_queue(q):
    miniyaml.dump(q, QUEUE, QUEUE_HEADER)


PRIO = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def pick_task(cfg, st, q, want=None):
    done = {t["id"] for t in q if t.get("status") == "done"}

    def ready(t):
        return all(d in done for d in (t.get("depends_on") or []))

    if want:
        return next((t for t in q if t["id"] == want), None)
    # 1) finished work waiting for a cross-vendor reviewer
    for t in q:
        if t.get("status") == "needs_review" and ready(t) and not t.get("hold"):
            writer_vendor = (t.get("result") or {}).get("writer", ":").split(":")[0]
            rchain = chain_for(cfg, review_chain_name(cfg, t))
            if any(availability(cfg, st, e)[0] in ("ok", "soft") for e in rchain if e["vendor"] != writer_vendor):
                return t
    def runnable(t):
        return any(availability(cfg, st, e)[0] in ("ok", "soft") for e in chain_for(cfg, t["type"]))

    # a task with `hold` set stays `ready` but never runs until `tm queue release` clears it
    cands = [t for t in q if t.get("status") == "ready" and ready(t) and not t.get("hold") and runnable(t)]
    cands.sort(key=lambda t: (PRIO.get(str(t.get("priority", "P2")), 2), q.index(t)))
    return cands[0] if cands else None


def review_chain_name(cfg, task):
    return task.get("review_type") or (cfg.get("review_chain") or {}).get(task["type"], "cross_review")


# ---------------------------------------------------------------------- git
def git(args, cwd, check=True):
    p = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), p.stderr.strip()[:400]))
    return p.stdout.strip()


def ensure_repo(workdir):
    Path(workdir).mkdir(parents=True, exist_ok=True)
    if subprocess.run(["git", "rev-parse", "--git-dir"], cwd=workdir, capture_output=True).returncode != 0:
        git(["init", "-q"], workdir)
    exc = Path(git(["rev-parse", "--git-common-dir"], workdir))
    exc = (exc if exc.is_absolute() else Path(workdir) / exc) / "info" / "exclude"
    exc.parent.mkdir(parents=True, exist_ok=True)
    have = exc.read_text() if exc.exists() else ""
    missing = [j for j in JUNK_EXCLUDES if j not in have.split("\n")]
    if missing:
        with open(exc, "a") as f:
            f.write("\n# tm-am2 junk excludes\n" + "\n".join(missing) + "\n")
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=workdir, capture_output=True).returncode != 0:
        git(["-c", "user.name=TM-AM2", "-c", "user.email=tm-am2@local", "commit", "-q", "--allow-empty",
             "-m", "init (tm-am2)"], workdir)


def prepare_worktree(task):
    """Writers get an isolated git worktree on branch tm/<id> (idea borrowed from Orca)."""
    repo = task["workdir"]
    ensure_repo(repo)
    branch = "tm/%s" % task["id"]
    wt = WORKTREES / ("%s-%s" % (Path(repo).name, task["id"]))
    if wt.exists():
        git(["worktree", "remove", "--force", str(wt)], repo, check=False)
    git(["worktree", "prune"], repo, check=False)
    base_ref = task.get("base") or git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    if base_ref == "HEAD":
        base_ref = git(["rev-parse", "HEAD"], repo)
    exists = subprocess.run(["git", "rev-parse", "--verify", branch], cwd=repo, capture_output=True).returncode == 0
    if exists:
        git(["worktree", "add", "-q", str(wt), branch], repo)
    else:
        git(["worktree", "add", "-q", "-b", branch, str(wt), base_ref], repo)
    base = git(["merge-base", base_ref, branch], repo)
    return str(wt), branch, base, base_ref


def diff_of(wt, base):
    git(["add", "-A"], wt)
    return git(["diff", "--cached", base], wt, check=False)


def commit(wt, msg):
    git(["add", "-A"], wt)
    ident = ["-c", "user.name=TM-AM2 bot", "-c", "user.email=tm-am2@local"]
    head_msg = git(["log", "-1", "--format=%s"], wt, check=False)
    pushed = bool(git(["branch", "-r", "--contains", "HEAD"], wt, check=False))
    if " WIP: " in head_msg and not msg.split("\n")[0].count(" WIP: ") and not pushed:
        # final commit replaces the bot's own local WIP commit with the reviewed one, but only while that WIP
        # commit was never pushed (a pushed branch only ever gets new commits: no rewriting, no force-push)
        git(ident + ["commit", "-q", "--amend", "-m", msg], wt)
        return git(["rev-parse", "HEAD"], wt)
    if not git(["status", "--porcelain"], wt):
        return git(["rev-parse", "HEAD"], wt)
    git(ident + ["commit", "-q", "-m", msg], wt)
    return git(["rev-parse", "HEAD"], wt)


def run_tests(cmd, wt, timeout):
    if not cmd:
        return 0, "(no test_cmd given)"
    try:
        p = subprocess.run(["bash", "-lc", cmd], cwd=wt, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + "\n" + p.stderr)[-4000:]
    except subprocess.TimeoutExpired:
        return 124, "test command timed out after %ss" % timeout


# ------------------------------------------------------------------ prompts
def _criteria(task):
    return "\n".join("- %s" % c for c in (task.get("acceptance") or [])) or "- (none given: infer minimal)"


def writer_prompt(task, wt, feedback=None):
    p = """You are the WRITER in an autonomous, quota-aware dev pipeline. Work only inside: {wt}
Task {id}: {title}
Project: {project}   Goal link: {goal}
Details:
{details}
Acceptance criteria:
{crit}
Test command that must pass (run it yourself): {test}
Rules: make the smallest change that meets every criterion; add or update tests; no unrelated
edits, no new dependencies unless unavoidable; do NOT commit, push, or touch files outside the
working directory; no network side effects. Finish with a 3-line summary: CHANGED / VERIFIED / RISKS.
""".format(wt=wt, id=task["id"], title=task.get("title", ""), project=task.get("project", ""),
           goal=task.get("goal", "-"), details=task.get("details", "-"), crit=_criteria(task),
           test=task.get("test_cmd") or "(none)")
    if feedback:
        p += "\nREVISION REQUEST from an adversarial reviewer (different vendor) and the test run:\n%s\n" \
             "Fix every blocking issue. If you disagree with an issue, leave the code and explain why in RISKS.\n" % feedback
    return p


REVIEW_SCHEMA = '{"verdict": "approve|revise|reject", "scores": {"correctness": 0, "tests": 0, ' \
                '"goal_alignment": 0, "waste": 0}, "blocking_issues": ["..."], "nits": ["..."], "summary": "..."}'


def review_prompt(task, diff, test_rc, test_out, truncated):
    return """You are an ADVERSARIAL REVIEWER from a different AI vendor than the writer. Your job: stop junk,
wrong-direction work and wasted tokens before a busy human sees it. Be strict but fair; do not invent issues.
Task {id}: {title}
Goal link: {goal}
Acceptance criteria:
{crit}
Test command: {test}  -> exit code {rc}
Test output (tail):
{tout}
Diff{trunc}:
```diff
{diff}
```
Score each 0-5: correctness (does it work, edge cases), tests (meaningful, pass), goal_alignment (advances the
stated goal, meets every criterion), waste (5 = no unrelated edits, no bloat, no gold-plating).
Verdict rules: "approve" only if tests pass, every criterion is met and every score >= 4. "revise" if fixable in
one more pass (list concrete blocking_issues). "reject" if wrong direction or not worth finishing.
Reply with ONLY one JSON object, no prose: {schema}""".format(
        id=task["id"], title=task.get("title", ""), goal=task.get("goal", "-"), crit=_criteria(task),
        test=task.get("test_cmd") or "(none)", rc=test_rc, tout=test_out[-2500:],
        trunc=" (TRUNCATED: diff too large, which itself counts against waste)" if truncated else "",
        diff=diff, schema=REVIEW_SCHEMA)


def parse_verdict(text):
    cands = re.findall(r"\{.*\}", text or "", re.S)
    for c in sorted(cands, key=len, reverse=True):
        for attempt in (c, c[c.find("{"):c.rfind("}") + 1]):
            try:
                v = json.loads(attempt)
                if isinstance(v, dict) and "verdict" in v:
                    v["verdict"] = str(v["verdict"]).lower().strip()
                    return v
            except json.JSONDecodeError:
                continue
    m = re.search(r'"verdict"\s*:\s*"(\w+)"', text or "")
    if m:
        return {"verdict": m.group(1).lower(), "scores": {}, "blocking_issues": [], "summary": "(partial parse)"}
    return {"verdict": "unparseable", "scores": {}, "blocking_issues": ["reviewer output not JSON"],
            "summary": (text or "")[:300]}


def _score(v):
    return sum(x for x in (v.get("scores") or {}).values() if isinstance(x, (int, float)))


def verdict_passes(v, test_rc):
    if v.get("verdict") != "approve" or test_rc != 0:
        return False
    scores = v.get("scores") or {}
    return all(isinstance(s, (int, float)) and s >= 4 for s in scores.values()) if scores else True


# -------------------------------------------------------------------- cycle
class Lock:
    def __enter__(self):
        ensure_home()
        self.f = open(LOCK, "a+")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.f.seek(0)
            raise SystemExit("another cycle is running (lock %s: %s)" % (LOCK, self.f.read().strip()))
        self.f.seek(0)
        self.f.truncate()
        self.f.write("pid=%d since=%s\n" % (os.getpid(), iso()))
        self.f.flush()
        return self

    def __exit__(self, *a):
        self.f.seek(0)
        self.f.truncate()
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def cmd_cycle(args):
    with Lock():
        cfg, st = load_cfg(), load_state()
        d = cfg["defaults"]
        q = load_queue()
        task = pick_task(cfg, st, q, args.task)
        cycle_id = time.strftime("%Y%m%d-%H%M%S")
        if not task:
            waiting = [t["id"] for t in q if t.get("status") == "ready" and not t.get("hold")]
            held = [t["id"] for t in q if t.get("status") == "ready" and t.get("hold")]
            if held and not waiting:
                print("queue: %d ready task(s) on hold (owner go-ahead pending): %s" % (len(held), ", ".join(held)))
                event("queue", state="held", tasks=held)
                _record_cycle({"cycle": cycle_id, "outcome": "held", "tasks": held})
                return 0
            if waiting:
                print("queue: %d ready task(s) but their model chains are all cooling: %s" % (len(waiting), ", ".join(waiting)))
                event("queue", state="waiting_quota", tasks=waiting)
                print_status(cfg, st)
                _record_cycle({"cycle": cycle_id, "outcome": "waiting_quota", "tasks": waiting})
                return 0
            print("queue: no ready task. CEO should generate candidate tasks from plans/goal-plan.md.")
            event("queue", state="idle", tasks=[])
            _record_cycle({"cycle": cycle_id, "outcome": "idle"})
            return 0
        print("cycle %s: task %s [%s/%s] %s" % (cycle_id, task["id"], task["type"], task.get("priority"), task.get("title")))
        _CYCLE_CTX["cycle"] = cycle_id
        n_ready = sum(1 for t in q if t.get("status") == "ready" and not t.get("hold"))
        event("task_picked", cycle=cycle_id, task=task["id"], title=task.get("title"), type=task["type"],
              priority=task.get("priority"), project=task.get("project"), depends_on=task.get("depends_on") or [],
              why=("forced by --task" if args.task else "resume: finished work waiting for cross-vendor review"
                   if task.get("status") == "needs_review" else
                   "highest-priority ready task with all dependencies done (%d ready)" % n_ready))
        resume_review = task.get("status") == "needs_review"
        task["status"] = "in_progress"
        save_queue(q)
        _CYCLE_CTX.clear()
        _CYCLE_CTX.update(task=task["id"], stage="preparing", cycle=cycle_id)
        vis_stage("%s started" % task["id"], merge=False, task=task["id"], title=task.get("title"),
                  project=task.get("project"), cycle=cycle_id, stage="preparing")
        rec = {"cycle": cycle_id, "task": task["id"], "project": task.get("project"), "type": task["type"],
               "rounds": [], "outcome": None}
        try:
            wt, branch, base, base_ref = prepare_worktree(task)
        except Exception as e:  # noqa: BLE001
            return _finish(q, task, rec, "blocked", "worktree setup failed: %s" % e)
        rec.update({"branch": branch, "base": base, "base_ref": base_ref})
        result = task.get("result") or {}
        writer_vendor = result.get("writer", ":").split(":")[0] if resume_review else None
        feedback, verdict, test_rc, test_out = None, None, 1, ""
        rounds = d.get("max_fix_rounds", 2)
        for rnd in range(0, rounds + 1):
            # ---- write / fix
            if not (resume_review and rnd == 0):
                _CYCLE_CTX["stage"] = "fixing" if feedback else "writing"
                vis_act(stage=_CYCLE_CTX["stage"], round=rnd + 1, model=None)
                wres, winfo = run_with_fallback(
                    cfg, st, chain_for(cfg, task["type"]), writer_prompt(task, wt, feedback), wt, "writer",
                    task["id"], d.get("writer_timeout_min", 25) * 60, exclude_vendors=(),
                    test_cmd=task.get("test_cmd"), cycle_id=cycle_id)
                if not wres:
                    rec["rounds"].append({"round": rnd, "writer": None, "info": winfo})
                    quota_only = all(a.get("limited") for a in winfo.get("attempts", []))
                    if winfo.get("handoff") and rnd == 0:
                        status = "handoff"
                    elif quota_only and rnd == 0:
                        status = "ready"  # quota problem, not a task problem: retry when a vendor is back
                    else:
                        status = "blocked"
                    why = ("writer unavailable: %s; next vendor back %s" % (winfo.get("reason"), fmt_ts(winfo.get("next_available"))))
                    if status == "handoff":
                        why += "; hand off to %s via orchestrator" % winfo["handoff"]
                    _wip(wt, task, branch, "writer failed")
                    return _finish(q, task, rec, status, why, wt=wt)
                writer = model_key(wres["entry"])
                writer_vendor = wres["entry"]["vendor"]
                result["writer"] = writer
            diff = diff_of(wt, base)
            if not diff.strip():
                rec["rounds"].append({"round": rnd, "writer": result.get("writer"), "note": "empty diff"})
                return _finish(q, task, rec, "blocked", "writer produced no changes", wt=wt)
            _CYCLE_CTX["stage"] = "testing"
            vis_stage("%s testing" % task["id"], stage="testing", round=rnd + 1, model=None)
            test_rc, test_out = run_tests(task.get("test_cmd"), wt, d.get("test_timeout_min", 10) * 60)
            print("  tests: exit %s" % test_rc)
            v = vis()
            result["tests"] = {"rc": test_rc, "summary": v.summarize_test_output(test_out) if v else []}
            event("tests", task=task["id"], round=rnd + 1, rc=test_rc, cmd=task.get("test_cmd"),
                  summary=result["tests"]["summary"], diff_lines=diff.count("\n"),
                  files=sorted({ln[6:] for ln in diff.splitlines() if ln.startswith("+++ b/")})[:20])
            _CYCLE_CTX["stage"] = "reviewing"
            vis_act(stage="reviewing", model=None)
            # ---- adversarial cross-vendor review
            maxc = d.get("max_diff_chars", 60000)
            truncated = len(diff) > maxc
            rres, rinfo = run_with_fallback(
                cfg, st, chain_for(cfg, review_chain_name(cfg, task)),
                review_prompt(task, diff[:maxc], test_rc, test_out, truncated), wt, "reviewer", task["id"],
                d.get("review_timeout_min", 10) * 60, exclude_vendors=(writer_vendor,), cycle_id=cycle_id)
            if not rres:
                rec["rounds"].append({"round": rnd, "writer": result.get("writer"), "tests": test_rc, "review": None})
                result["wip_commit"] = _wip(wt, task, branch, "awaiting cross-vendor review")
                task["result"] = result
                return _finish(q, task, rec, "needs_review",
                               "no cross-vendor reviewer available (%s); next back %s" % (
                                   rinfo.get("reason"), fmt_ts(rinfo.get("next_available"))), wt=wt)
            verdict = parse_verdict(rres.get("text"))
            result["reviewer"] = model_key(rres["entry"])
            rec["rounds"].append({"round": rnd, "writer": result.get("writer"), "tests": test_rc,
                                  "reviewer": result["reviewer"], "verdict": verdict})
            print("  review by %s: %s %s" % (result["reviewer"], verdict.get("verdict"), json.dumps(verdict.get("scores", {}))))
            event("verdict", task=task["id"], round=rnd + 1, reviewer=result["reviewer"], writer=result.get("writer"),
                  verdict=verdict.get("verdict"), scores=verdict.get("scores", {}),
                  passes=verdict_passes(verdict, test_rc), blocking=verdict.get("blocking_issues") or [],
                  nits=len(verdict.get("nits") or []), summary=(verdict.get("summary") or "")[:500])
            if verdict_passes(verdict, test_rc):
                break
            if verdict.get("verdict") == "reject":
                break
            prev = [r for r in rec["rounds"][:-1] if r.get("verdict")]
            if prev and _score(verdict) <= _score(prev[-1]["verdict"]):
                rec["rounds"][-1]["note"] = "no progress vs previous round; stopping to save tokens"
                print("  no progress vs previous round -> stop fix loop (anti-waste)")
                break
            if rnd < rounds:
                event("fix_request", task=task["id"], round=rnd + 2, blocking=verdict.get("blocking_issues") or [])
                feedback = "Reviewer verdict: %s\nBlocking issues:\n%s\nTest exit code %s, output tail:\n%s" % (
                    verdict.get("verdict"), "\n".join("- %s" % i for i in verdict.get("blocking_issues") or []),
                    test_rc, test_out[-1500:])
                resume_review = False
        result["rounds"] = len(rec["rounds"])
        result["verdict"] = verdict
        task["result"] = result
        if verdict and verdict_passes(verdict, test_rc):
            sha = commit(wt, "tm(%s): %s\n\nWriter: %s\nReviewed-by: %s (approve, scores %s)\nCycle: %s" % (
                task["id"], task.get("title", ""), result.get("writer"), result.get("reviewer"),
                json.dumps(verdict.get("scores", {})), cycle_id))
            result["commit"], result["branch"] = sha, branch
            return _finish(q, task, rec, "done", "approved by %s" % result.get("reviewer"), wt=wt)
        result["wip_commit"] = _wip(wt, task, branch, "rejected by review")
        why = "review %s after %d round(s): %s" % ((verdict or {}).get("verdict"), len(rec["rounds"]),
                                                  "; ".join((verdict or {}).get("blocking_issues") or [])[:400])
        if test_rc != 0:
            why += " | tests exit %s" % test_rc
        return _finish(q, task, rec, "blocked", why, wt=wt)


def _wip(wt, task, branch, why):
    try:
        return commit(wt, "tm(%s) WIP: %s" % (task["id"], why))
    except Exception:  # noqa: BLE001
        return None


def _record_cycle(rec):
    ensure_home()
    rec.setdefault("ts", now())
    rec.setdefault("iso", iso(rec["ts"]))
    with open(CYCLES, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _finish(q, task, rec, status, reason, wt=None):
    task["status"] = status
    task["status_reason"] = reason
    task["updated"] = iso()
    rec["outcome"], rec["reason"] = status, reason
    rec["result"] = task.get("result")
    if wt:
        try:
            git(["worktree", "remove", "--force", wt], task["workdir"], check=False)
        except Exception:  # noqa: BLE001
            pass
    save_queue(q)
    _record_cycle(rec)
    print("=> %s: %s" % (status, reason))
    event("finish", task=task["id"], status=status, reason=reason[:500], commit=(task.get("result") or {}).get("commit"),
          branch=(task.get("result") or {}).get("branch") or rec.get("branch"))
    _CYCLE_CTX.clear()
    v = vis()
    if v:
        v.activity_clear(last={"task": task["id"], "status": status})
        if status in ("done", "blocked"):
            try:
                for tid, r in v.publish_pending(sys.modules[__name__], q) or []:
                    r = r or {}
                    print("  publish %s: %s" % (tid, r.get("error") or r.get("pr_url") or "branch pushed"))
                    event("publish", task=tid, pr_url=r.get("pr_url"), error=r.get("error"), branch=r.get("branch"))
            except Exception as e:  # noqa: BLE001
                print("  (publish failed: %s)" % e)
        vis_stage("%s -> %s" % (task["id"], status))
    return 0 if status in ("done", "needs_review", "handoff", "ready") else 2


# ------------------------------------------------------------ subcommands
def cmd_run_task(args):
    cfg, st = load_cfg(), load_state()
    q = load_queue()
    task = next((t for t in q if t["id"] == args.task), None)
    if not task:
        raise SystemExit("no task %s" % args.task)
    ttype = args.type or (review_chain_name(cfg, task) if args.role == "reviewer" else task["type"])
    workdir = args.workdir or task["workdir"]
    Path(workdir).mkdir(parents=True, exist_ok=True)
    prompt = args.prompt or (writer_prompt(task, workdir) if args.role == "writer" else "Reply with just: ok")
    excl = tuple(args.exclude.split(",")) if args.exclude else ()
    res, info = run_with_fallback(cfg, st, chain_for(cfg, ttype), prompt, workdir, args.role, task["id"],
                                  cfg["defaults"].get("writer_timeout_min", 25) * 60, exclude_vendors=excl,
                                  test_cmd=task.get("test_cmd"))
    out = {"ok": bool(res), "model": model_key(res["entry"]) if res else None,
           "text": (res or {}).get("text", "")[:2000], "info": info}
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if res else 3


def cmd_quota(args):
    cfg, st = load_cfg(), load_state()
    if args.action in ("status", "probe"):
        if args.action == "probe" or args.probe:
            pr = probe_codex(cfg, st)
            print("codex probe (app-server, 0 tokens): %s" % ("ok" if pr.get("ok") else pr.get("error")))
            if cfg["vendors"].get("cursor", {}).get("kind") != "orchestrator_only":
                pc = probe_cursor(cfg, st)
                print("cursor probe (CLI about/status, 0 tokens): %s" % (
                    "ok (tier %s, logged in %s)" % (pc.get("tier"), pc.get("authenticated")) if pc.get("ok") else pc.get("error")))
                pu = probe_cursor_usage(cfg, st, force=getattr(args, "force", False))
                print("cursor usage (usage-summary, 0 tokens, hourly): %s" % (
                    ("%s: " % pu["skipped"] if pu.get("skipped") else "") + (pu.get("line") or "") if pu.get("ok") else pu.get("error")))
            if args.claude:
                entry = {"vendor": "claude", "model": "haiku", "effort": "low"}
                r = call_model(cfg, st, entry, "Reply with just: ok", "/tmp", "probe", "probe", 120)
                print("claude probe (haiku, tiny): %s" % ("ok" if r.get("ok") else r.get("error_text", "")[:200]))
            save_state(st)
        print_status(cfg, st)
    elif args.action == "ledger":
        since = now() - args.hours * 3600
        rows = read_jsonl(LEDGER, since)
        agg = {}
        for r in rows:
            k = "%s:%s" % (r["vendor"], r["model"])
            a = agg.setdefault(k, {"calls": 0, "ok": 0, "limited": 0, "error": 0, "in": 0, "cached": 0, "out": 0, "secs": 0})
            a["calls"] += 1
            a[r["status"]] = a.get(r["status"], 0) + 1
            a["in"] += r.get("tokens_in") or 0
            a["cached"] += r.get("tokens_cached") or 0
            a["out"] += r.get("tokens_out") or 0
            a["secs"] += r.get("secs") or 0
        print("ledger, last %sh (%s)" % (args.hours, LEDGER))
        print("%-22s %5s %4s %4s %4s %9s %9s %8s %6s" % ("model", "calls", "ok", "lim", "err", "in", "cached", "out", "secs"))
        for k, a in sorted(agg.items()):
            print("%-22s %5d %4d %4d %4d %9d %9d %8d %6d" % (k, a["calls"], a["ok"], a["limited"], a["error"],
                                                            a["in"], a["cached"], a["out"], a["secs"]))
        if args.tail:
            for r in rows[-args.tail:]:
                print(json.dumps(r, ensure_ascii=False))
    elif args.action == "cooldown":
        until = now() + float(args.hours or cfg["defaults"].get("cooldown_hours", 5)) * 3600
        set_cooldown(st, args.key, until, args.reason or "manual", "manual")
        save_state(st)
        print("cooldown %s until %s" % (args.key, fmt_ts(until)))
    elif args.action == "clear":
        for k in list(st["cooldowns"]):
            if args.key in (k, "all") or k.startswith(args.key + ":"):
                del st["cooldowns"][k]
        save_state(st)
        print("cleared cooldowns for %s" % args.key)
    elif args.action == "cursor":
        # only the Cursor usage probe: writes cursor-usage.json, never state.json (safe while a cycle runs)
        pu = probe_cursor_usage(cfg, st, force=args.force)
        print("cursor usage: %s" % (("%s: " % pu["skipped"] if pu.get("skipped") else "") + (pu.get("line") or "")
                                    if pu.get("ok") else pu.get("error")))
    elif args.action == "json":
        print(json.dumps(status_dict(cfg, st), indent=2))


def status_dict(cfg, st):
    out = {"vendors": {}, "models": {}}
    for v, vc in cfg["vendors"].items():
        w = st["windows"].get(v, {})
        out["vendors"][v] = {"kind": vc.get("kind", "cli"), "plan": w.get("plan") or vc.get("plan"),
                             "windows": {n: d for n, d in window_list(st, v)},
                             "cooldown": active_cooldown(st, v), "updated": w.get("updated"),
                             "reset_credits": w.get("reset_credits"), "tier": w.get("tier"),
                             "authenticated": w.get("authenticated"), "cli_version": w.get("cli_version")}
    for mk in cfg.get("models", {}):
        v, m = mk.split(":", 1)
        s, why, until = availability(cfg, st, {"vendor": v, "model": m})
        out["models"][mk] = {"state": s, "why": why, "until": until, "cost": cfg["models"][mk].get("cost")}
    return out


def cursor_local_usage(hours=24):
    """Cursor calls/tokens recorded in our own ledger (the only per-call numbers the CLI reports)."""
    agg = {"calls": 0, "ok": 0, "limited": 0, "in": 0, "cached": 0, "out": 0}
    for r in read_jsonl(LEDGER, now() - hours * 3600):
        if r.get("vendor") != "cursor":
            continue
        agg["calls"] += 1
        agg["ok"] += r.get("status") == "ok"
        agg["limited"] += r.get("status") == "limited"
        agg["in"] += r.get("tokens_in") or 0
        agg["cached"] += r.get("tokens_cached") or 0
        agg["out"] += r.get("tokens_out") or 0
    return agg


def print_status(cfg, st):
    sd = status_dict(cfg, st)
    print("\nVENDORS (now %s)" % fmt_ts(now()))
    for v, d in sd["vendors"].items():
        if d["kind"] == "orchestrator_only":
            print("  %-7s orchestrator-only: Grok Bot launches Cursor cloud agents; no box-side quota data" % v)
            continue
        parts = []
        for n, w in d["windows"].items():
            stale = w.get("resets_at") and w["resets_at"] < now()
            pace = window_pace(w)
            parts.append("%s %s%% used%s (resets %s%s)" % (
                n, w["used_pct"], " [stale]" if stale else "", fmt_ts(w.get("resets_at")),
                ", %d%% of window elapsed" % pace if pace is not None and w.get("window_min", 0) > 1440 else ""))
        cd = d["cooldown"]
        cu = (st["windows"].get("cursor") or {}).get("usage") if v == "cursor" else None
        if cu and cu.get("line"):
            parts.append("included usage $%.2f/$%.2f (%s%%), on-demand %s, cycle ends %s [usage-summary %d min ago]" % (
                cu["used_cents"] / 100.0, cu["limit_cents"] / 100.0, cu["pct"], "on" if cu.get("on_demand_enabled") else "off",
                fmt_ts(cu.get("cycle_end")), (now() - cu["updated"]) / 60))
        if not parts and v == "cursor":
            u = cursor_local_usage()
            parts = ["no quota API (Cursor exposes usage only in its web dashboard); CLI: tier %s, logged in %s; "
                     "ledger 24h: %d calls, %d in / %d out tokens" % (d.get("tier"), d.get("authenticated"),
                                                                      u["calls"], u["in"], u["out"])]
        print("  %-7s plan=%s  %s%s%s" % (v, d["plan"], "; ".join(parts) or "no window data yet (run: quota probe)",
                                        "  COOLDOWN until %s (%s)" % (fmt_ts(cd["until"]), cd["reason"][:80]) if cd else "",
                                        "  reset-credits=%s" % d["reset_credits"] if d.get("reset_credits") else ""))
        if d["updated"]:
            print("          snapshot age: %d min" % ((now() - d["updated"]) / 60))
    print("MODELS")
    for mk, m in sd["models"].items():
        print("  %-38s %-8s %-8s %s" % (mk, m["cost"], m["state"],
                                       (m["why"] + (" -> back %s" % fmt_ts(m["until"]) if m["until"] else "")) if m["why"] else ""))


def cmd_queue(args):
    q = load_queue()
    if args.action == "list":
        for t in q:
            print("%-14s %-12s %-3s %-12s %-10s %s%s" % (t["id"], t.get("status"), t.get("priority", "P2"), t["type"],
                                                    t.get("project", ""), t.get("title", ""),
                                                    "  [%s]" % t["status_reason"][:90] if t.get("status_reason") else "")
                  + ("  [HOLD: %s]" % str(t["hold"])[:60] if t.get("hold") else ""))
    elif args.action == "add":
        if any(t["id"] == args.id for t in q):
            raise SystemExit("task id exists")
        t = {"id": args.id, "project": args.project, "workdir": os.path.abspath(args.workdir), "goal": args.goal or "-",
             "type": args.type, "priority": args.priority, "title": args.title, "details": args.details or "-",
             "acceptance": args.criteria or [], "test_cmd": args.test_cmd or "",
             "status": "proposed" if args.proposed else "ready", "proposed_by": args.by, "created": iso()}
        q.append(t)
        save_queue(q)
        print("added %s (%s)" % (args.id, t["status"]))
    elif args.action in ("hold", "release"):
        sel = [t for t in q if (args.id and t["id"] == args.id) or (args.project and not args.id
                                                                    and t.get("project") == args.project)]
        if not sel:
            raise SystemExit("no matching task (give an id or --project)")
        for t in sel:
            if t.get("status") in ("done", "vetoed"):
                continue
            if args.action == "hold":
                t["hold"] = args.reason or "held by user"
            else:
                t.pop("hold", None)
            t["updated"] = iso()
            print("%s %s" % (t["id"], "held" if args.action == "hold" else "released"))
        save_queue(q)
    elif args.action in ("set", "veto"):
        t = next((t for t in q if t["id"] == args.id), None)
        if not t:
            raise SystemExit("no task %s" % args.id)
        t["status"] = "vetoed" if args.action == "veto" else args.status
        if args.reason:
            t["status_reason"] = args.reason
        t["updated"] = iso()
        save_queue(q)
        print("%s -> %s" % (args.id, t["status"]))


def cmd_feedback(args):
    FEEDBACK.parent.mkdir(parents=True, exist_ok=True)
    new = not FEEDBACK.exists()
    with open(FEEDBACK, "a") as f:
        if new:
            f.write("# User feedback inbox\n\nCEO: triage each `status: new` item into queue/tasks.yaml "
                    "(new task, re-open, veto, or plan change), then mark it `triaged -> <task ids>`.\n\n")
        f.write("## %s%s\nstatus: new\n\n%s\n\n" % (iso(), " (task %s)" % args.task if args.task else "", args.text))
    print("feedback logged to %s" % FEEDBACK)


def cmd_models(args):
    cfg = load_cfg()
    known = set(cfg.get("models", {}))
    cache = load_json(os.path.expanduser("~/.codex/models_cache.json"), {})
    print("Codex models (from ~/.codex/models_cache.json, fetched %s):" % cache.get("fetched_at", "?"))
    for m in cache.get("models", []):
        if m.get("visibility") != "list":
            continue
        key = "codex:%s" % m["slug"]
        efforts = [lv.get("effort") for lv in m.get("supported_reasoning_levels", [])]
        flag = "" if key in known else "  <-- NEW: not in config/models.yaml"
        up = m.get("upgrade") or {}
        if up.get("migration_markdown"):
            flag += "  [%s]" % up["migration_markdown"]
        print("  %-16s default=%-6s efforts=%s%s" % (m["slug"], m.get("default_reasoning_level"), ",".join(efforts), flag))
    listed = {"codex:%s" % m["slug"] for m in cache.get("models", [])}
    for k in sorted(known):
        if k.startswith("codex:") and listed and k not in listed:
            print("  %s is in config but no longer offered by Codex" % k)
    try:
        out = subprocess.run([vendor_bin(cfg, "cursor"), "models"], capture_output=True, text=True, timeout=60,
                             stdin=subprocess.DEVNULL).stdout
        slugs = [ln.split(" - ")[0].strip() for ln in out.splitlines() if " - " in ln]
        print("Cursor models (`agent models`, %d listed):" % len(slugs))
        for sl in slugs:
            if "cursor:%s" % sl in known:
                print("  %-34s in config" % sl)
        print("  (others not in config: %s)" % ", ".join(sl for sl in slugs if "cursor:%s" % sl not in known)[:600])
    except Exception as e:  # noqa: BLE001
        print("Cursor models: unavailable (%s)" % e)
    print("Claude: aliases opus|sonnet|haiku|fable resolve to the latest model (see `claude --help`);"
          " check release notes when a new family ships.")


def cmd_stats(args):
    rows = read_jsonl(CYCLES)
    per = {}
    for c in rows:
        for r in c.get("rounds") or []:
            w = r.get("writer")
            if not w or not r.get("verdict"):
                continue
            a = per.setdefault((c.get("type"), w), {"rounds": 0, "approve": 0, "revise": 0, "reject": 0})
            a["rounds"] += 1
            v = (r.get("verdict") or {}).get("verdict")
            if v in a:
                a[v] += 1
    print("writer outcomes by task type (use to re-rank chains in config/models.yaml):")
    for (tt, w), a in sorted(per.items()):
        rate = 100 * a["approve"] / a["rounds"] if a["rounds"] else 0
        print("  %-12s %-20s rounds=%-3d approve=%-3d revise=%-3d reject=%-3d approve_rate=%.0f%%" % (
            tt, w, a["rounds"], a["approve"], a["revise"], a["reject"], rate))


def cmd_report(args):
    cfg, st = load_cfg(), load_state()
    since = now() - args.hours * 3600
    cycles = read_jsonl(CYCLES, since)
    ledger = read_jsonl(LEDGER, since)
    q = load_queue()
    day = time.strftime("%Y-%m-%d")
    L = ["# Morning report %s" % day, "", "_Window: last %dh, generated %s. Source: TM-AM2 ledger._" % (args.hours, iso()), ""]
    shipped = [c for c in cycles if c.get("outcome") == "done"]
    L += ["## 1. Shipped (approved by cross-vendor review, on branches awaiting your merge)"]
    for c in shipped:
        r = c.get("result") or {}
        L.append("- **%s** (%s) branch `%s` commit `%s`: writer %s, reviewer %s, %s round(s). %s" % (
            c["task"], c.get("project"), r.get("branch"), (r.get("commit") or "")[:10], r.get("writer"),
            r.get("reviewer"), r.get("rounds"), ((r.get("verdict") or {}).get("summary") or "")[:200]))
    L += ["- (none)"] if not shipped else []
    rej = [c for c in cycles if c.get("outcome") in ("blocked",)]
    L += ["", "## 2. Rejected / blocked (junk stopped before reaching you)"]
    status_now = {t["id"]: t.get("status") for t in q}
    for c in rej:
        later = " _(re-run since; now %s)_" % status_now.get(c["task"]) if status_now.get(c["task"]) != "blocked" else ""
        L.append("- **%s**: %s%s" % (c["task"], (c.get("reason") or "")[:300], later))
    L += ["- (none)"] if not rej else []
    L += ["", "## 3. Quota used per vendor (last %dh)" % args.hours]
    agg = {}
    for r in ledger:
        a = agg.setdefault(r["vendor"], {"calls": 0, "limited": 0, "in": 0, "out": 0})
        a["calls"] += 1
        a["limited"] += r["status"] == "limited"
        a["in"] += r.get("tokens_in") or 0
        a["out"] += r.get("tokens_out") or 0
    for v, a in agg.items():
        w = "; ".join("%s %s%% (resets %s)" % (n, d["used_pct"], fmt_ts(d.get("resets_at"))) for n, d in window_list(st, v))
        L.append("- %s: %d calls, %d limit hits, %d in / %d out tokens. Windows now: %s" % (v, a["calls"], a["limited"], a["in"], a["out"], w or "n/a"))
    L += ["- (no calls)"] if not agg else []
    waiting = [t for t in q if t.get("status") in ("needs_review", "handoff", "blocked")]
    L += ["", "## 4. Blockers"]
    for t in waiting:
        L.append("- %s [%s]: %s" % (t["id"], t["status"], (t.get("status_reason") or "")[:250]))
    L += ["- (none)"] if not waiting else []
    nxt = [t for t in q if t.get("status") == "ready"]
    nxt.sort(key=lambda t: PRIO.get(str(t.get("priority", "P2")), 2))
    L += ["", "## 5. Next plan (top of queue)"]
    L += ["- %s %s [%s] %s%s" % (t.get("priority"), t["id"], t["type"], t.get("title"),
                                 " (ON HOLD: %s)" % t["hold"] if t.get("hold") else "") for t in nxt[:8]] or ["- queue empty: CEO will propose tasks from the goal plan"]
    veto = [t for t in q if t.get("proposed_by") == "ceo" and t.get("status") in ("ready", "proposed")]
    L += ["", "## 6. Needs your veto / approval"]
    for t in veto:
        L.append("- %s [%s] %s (goal: %s) - reply `veto %s` to drop%s" % (
            t["id"], t["status"], t.get("title"), t.get("goal"), t["id"],
            "; needs explicit approval (risky)" if t["status"] == "proposed" else ""))
    L += ["- (nothing)"] if not veto else []
    L += ["", "## 7. Feedback", "Reply in chat; the CEO logs it with `bin/tm feedback` and turns it into queue items.", ""]
    out = REPO / "reports" / "daily" / ("%s.md" % day)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(L))
    print(out)
    if args.print:
        print("\n".join(L))


def cmd_status(args):
    v = vis()
    if not v:
        return 1
    me = sys.modules[__name__]
    if args.deferred is not None:
        v.status_deferred(me, args.deferred, args.reason)
        return 0
    if args.push:
        ok = v.status_refresh(me, push=True, reason=args.reason)
        print("STATUS.md written%s" % ("; push done or scheduled (debounced)" if ok else "; push failed (see ~/.tm-am2/visibility.log)"))
    elif args.write:
        print(v.status_write(me))
    if args.print or not (args.write or args.push):
        print(v.build_status(me))
    return 0


def cmd_publish(args):
    v = vis()
    if not v:
        return 1
    me = sys.modules[__name__]
    q = load_queue()
    if args.task:
        t = next((t for t in q if t["id"] == args.task), None)
        if not t:
            raise SystemExit("no task %s" % args.task)
        res = [(t["id"], v.publish_task(me, t, q))]
    else:
        res = v.publish_pending(me, q)
    for tid, r in res:
        print("%s: %s" % (tid, json.dumps(r, ensure_ascii=False)))
    if not res:
        print("nothing to publish")
    return 0


def cmd_watch(args):
    import tmwatch
    return tmwatch.main(sys.modules[__name__], args)


def cmd_event(args):
    kw = {}
    for kv in args.kv or []:
        k, _, v = kv.partition("=")
        kw[k] = v
    event(args.kind, **kw)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tm", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("quota")
    p.add_argument("action", choices=["status", "probe", "ledger", "cooldown", "clear", "json", "cursor"])
    p.add_argument("key", nargs="?", help="vendor or vendor:model for cooldown/clear")
    p.add_argument("--probe", action="store_true", help="refresh codex windows first (free)")
    p.add_argument("--claude", action="store_true", help="with probe: also run a tiny haiku call")
    p.add_argument("--force", action="store_true", help="with probe: ignore the hourly Cursor usage throttle")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--reason")
    p.add_argument("--tail", type=int, default=0)
    p.set_defaults(fn=cmd_quota)
    p = sub.add_parser("run-task")
    p.add_argument("task")
    p.add_argument("--role", default="writer", choices=["writer", "reviewer"])
    p.add_argument("--type", help="override task type / chain")
    p.add_argument("--prompt", help="override prompt (e.g. for probes)")
    p.add_argument("--workdir")
    p.add_argument("--exclude", help="comma list of vendors to skip")
    p.set_defaults(fn=cmd_run_task)
    p = sub.add_parser("cycle")
    p.add_argument("--task", help="run this task id instead of picking")
    p.set_defaults(fn=cmd_cycle)
    p = sub.add_parser("queue")
    p.add_argument("action", choices=["list", "add", "set", "veto", "hold", "release"])
    p.add_argument("id", nargs="?")
    p.add_argument("status", nargs="?")
    p.add_argument("--project")
    p.add_argument("--workdir")
    p.add_argument("--goal")
    p.add_argument("--type", default="bulk_coding")
    p.add_argument("--priority", default="P2")
    p.add_argument("--title")
    p.add_argument("--details")
    p.add_argument("--criteria", action="append")
    p.add_argument("--test-cmd")
    p.add_argument("--by", default="user")
    p.add_argument("--proposed", action="store_true")
    p.add_argument("--reason")
    p.set_defaults(fn=cmd_queue)
    p = sub.add_parser("report")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--print", action="store_true")
    p.set_defaults(fn=cmd_report)
    p = sub.add_parser("feedback")
    p.add_argument("text")
    p.add_argument("--task")
    p.set_defaults(fn=cmd_feedback)
    p = sub.add_parser("models")
    p.add_argument("--check", action="store_true")
    p.set_defaults(fn=cmd_models)
    p = sub.add_parser("stats")
    p.set_defaults(fn=cmd_stats)
    p = sub.add_parser("status")
    p.add_argument("--write", action="store_true", help="write STATUS.md at the repo root")
    p.add_argument("--push", action="store_true", help="write, then commit+push only STATUS.md (debounced)")
    p.add_argument("--print", action="store_true")
    p.add_argument("--reason", default="update")
    p.add_argument("--deferred", type=float, help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser("publish")
    p.add_argument("--task")
    p.set_defaults(fn=cmd_publish)
    p = sub.add_parser("watch", help="live CEO dispatch feed (Chinese labels); --worker follows the running worker")
    p.add_argument("--worker", action="store_true", help="follow the newest worker log (live CLI output)")
    p.add_argument("--panel", action="store_true", help="one-shot compact queue + quota panel")
    p.add_argument("--history", type=float, default=6, help="hours of past cycles to replay first (feed mode)")
    p.add_argument("--once", action="store_true", help="print backlog and exit (no follow)")
    p.set_defaults(fn=cmd_watch)
    p = sub.add_parser("event", help=argparse.SUPPRESS)
    p.add_argument("kind")
    p.add_argument("kv", nargs="*")
    p.set_defaults(fn=cmd_event)
    args = ap.parse_args(argv)
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
