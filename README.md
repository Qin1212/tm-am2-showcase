# TM-AM2: Token Maxing + Ability Maxing + Ability Matching

A 24/7 multi-vendor coding pipeline supervised by a "CEO" agent. 让多家 AI 订阅（Codex / Claude Code / Cursor）
全天候推进项目：看配额、按任务匹配最合适的模型、限额自动降级换家、跨厂商对抗评审，你每天早上只看成品和给反馈。

**Status:** personal project, shared as a showcase. This public copy contains the orchestrator code and documentation only — no runtime state, task queues, or daily reports.

## 架构 Architecture

```
Scheduled CEO routine (every ~2h, follows SKILL.md)
   │  plans from plans/goal-plan.md → adds tasks to queue/tasks.yaml
   ▼
bin/ceo-tick ── bin/quota probe ──> ~/.tm-am2/state.json (windows, cooldowns)
   │            bin/cycle (lock) ──> pick task → worktree tm/<id>
   │                 writer  : chain from config/models.yaml (codex exec / claude-sub -p / cursor agent -p), fallback on limits
   │                 tests   : task.test_cmd
   │                 review  : DIFFERENT vendor, JSON rubric (correctness/tests/goal/waste)
   │                 fix ≤2 rounds (stops early if not improving) → commit on branch / blocked / needs_review / handoff
   │            bin/tm report ──> reports/daily/YYYY-MM-DD.md (morning report)
   │            bin/tm publish ─────> push tm/<id>, draft PR (projects in config publish:)
   │            bin/tm status --push > STATUS.md (also at every stage inside the cycle; debounced)
   └──────────  bin/backup ─────> git push (queue, plans, reports, state-backup/)
```

| 组件 | 作用 |
|---|---|
| `SKILL.md` | 通用 CEO 技能（任何 agent 可直接加载）: principles, cycle, routing, fallback, review rubric, planning, report, feedback |
| `config/models.yaml` | 能力匹配表: task type → cross-vendor model chain with effort and cost tier. 新模型出来改这里 |
| `bin/quota` | `status` / `probe` (Codex 0-token app-server probe; `--claude` = tiny Haiku call) / `ledger` / `cooldown` / `clear` |
| `bin/run-task` | 单步执行 + 自动降级 (one step with automatic fallback) |
| `bin/cycle` | 一个完整周期 (lock file prevents overlap) |
| `bin/ceo-tick` | 路由任务调用: probe → up to N cycles → report → backup |
| `bin/tm` | everything else: `queue`, `report`, `feedback`, `models --check`, `stats`, `status`, `publish` |
| `STATUS.md` | 实时状态页（运行后自动生成，勿手改；本展示仓库默认不提交该文件） |
| `queue/tasks.yaml` | 任务队列 (id, project, workdir, goal, type, priority, acceptance, test_cmd, status). Start from `queue/tasks.example.yaml` |
| `plans/goal-plan.md` | 目标推进计划 (objective → milestones → this week). Start from `plans/goal-plan.example.md` |
| `reports/` | 晨报模板 (`reports/TEMPLATE.md`) + generated daily reports (gitignored) |

State (ledger/cooldowns/cycle log/logs/worktrees) lives in `$TM_HOME` (default `~/.tm-am2`, outside git).
`bin/backup` can copy ledger/cycles/state (no logs, no secrets) into `state-backup/` so history survives a machine wipe; that directory is gitignored here.

## Quick start
```bash
cp queue/tasks.example.yaml queue/tasks.yaml
cp plans/goal-plan.example.md plans/goal-plan.md   # optional; used when the CEO plans new work
# optional: copy projects/example.md to projects/<your-project>.md and edit

bin/quota probe                       # refresh Codex windows (free) and print availability
bin/quota probe --claude              # also refresh Claude windows (tiny Haiku call)
bin/tm queue add my-001 --project example --workdir /path/to/repo --type bulk_coding --priority P1 \
   --title "..." --criteria "..." --criteria "..." --test-cmd "pytest -q"
bin/cycle                             # one cycle; or bin/ceo-tick for the full routine
bin/tm report --print                 # morning report
bin/tm feedback "the login page change is wrong; keep the old flow" --task my-001
TM_FAKE_LIMIT=codex bin/cycle         # simulate a Codex limit to exercise fallback
bin/tm queue hold ID|--project P --reason "..."   # keep a ready task from running (shows ON HOLD in the report)
bin/tm queue release ID|--project P                # let it run on the next tick
```

Projects: each repo TM-AM2 works on gets its own clone under `$TM_PROJECTS` (default `~/tm-projects`; never another
agent's checkout) and a card in `projects/<name>.md` (rules, test command, who else writes there).
`bin/ceo-tick` fast-forwards clean clones before running cycles.

## 如何查看进度

- **实时状态页**：运行 `bin/tm status --write`（或 `--print`）会在仓库根目录生成 `STATUS.md`（中文）。当前在做哪个任务、
  哪个阶段（写代码 / 跑测试 / 评审 / 修改）、用哪个模型、各厂商 5 小时与每周配额、队列、最近 10 个步骤（tokens）、
  最近完成的任务和阻塞项。每个阶段开始和每轮 tick 结束时由 `bin/tm status --push` 自动刷新，只提交 `STATUS.md`
  （提交信息 `status: …`），最多约 2 分钟推送一次；网络出错不会影响周期。本展示仓库默认 gitignore `STATUS.md`，生成的状态页不会被提交。
- **开发过程（GitHub 草稿 PR）**：`config/models.yaml` 的 `publish:` 里列出的项目，任务 `done`
  （跨厂商评审通过 + 测试全绿）后自动推送分支 `tm/<id>` 并开一个 **草稿 PR**，标题 `[TM-AM2] <任务标题>`，正文含目标、
  验收标准、编写/评审模型与分数、测试结果。链式任务的 PR 以前一个任务的分支为 base（堆叠 PR），
  前一个合并后 GitHub 会自动改指默认分支。`blocked` 的任务只推分支、不开 PR（在 STATUS.md 里列出）。
  机器人从不合并、不推默认分支、不 force-push；你审阅后自己合并。补推：`bin/tm publish`。
  启用前请确认目标仓库的 CI/部署不会被 `tm/*` 分支或草稿 PR 触发。

## 配额检测 How limits are detected
- **Codex**: `codex app-server` JSON-RPC `account/rateLimits/read` (0 tokens) returns the 5h and weekly used%,
  reset times, plan and banked reset credits. Each `codex exec` rollout file also records `rate_limits`.
  A limit error ("hit your usage limit … try again …") triggers a re-probe to get the exact reset time.
- **Claude Code**: every `-p --output-format stream-json --verbose` call emits `rate_limit_event`
  (`five_hour` / `seven_day` utilization + `resetsAt`; `status: rejected` when limited). There is no free probe.
- **Cursor CLI** (`agent -p --output-format json`, logged-in Pro account, never `CURSOR_API_KEY`): box-side vendor.
  Writer = `--force --sandbox enabled`, reviewer = `--mode ask`. Cursor's own models (Composer, Cursor-hosted Grok) are
  cheap bulk writers; Claude/GPT via Cursor bill the API-priced pool and sit at the end of chains. Per-call tokens come
  from the JSON result (ledger); `agent about`/`status` give tier and login. Plan usage: `bin/quota probe` reads the
  dashboard endpoint `cursor.com/api/usage-summary` with the CLI's own login (owner-approved, read-only, at most hourly;
  `--force` to refresh) → `monthly` window = included-usage % used, resets at billing-cycle end. `cursor:cloud-agent` stays an orchestrator-only `handoff`.
- Rules: ≥97% used = exhausted; premium models become "soft" when a window is ≥80% or weekly usage runs ahead
  of pace; no reset time in an error → 5h cooldown.

## Safety
Bots work only on `tm/<task>` branches in worktrees and never merge, force-push or deploy. The only pushes are
`tm/<task>` branches + draft PRs for `publish:` projects, and `STATUS.md`/backup commits to this repo. Claude runs only via
`claude-sub` (subscription OAuth, `ANTHROPIC_API_KEY` stripped). At most 2 heavy CLI processes at once
(adjust `max_heavy_procs` in `config/models.yaml` for your machine).

## Watching the CEO live

- `bin/tm watch`: live CEO dispatch feed (Chinese labels) showing the task picked and why, routing (model chosen,
  models skipped and why), the instruction sent to each writer/reviewer (first 15 lines; full prompt saved as
  `~/.tm-am2/logs/<log>.prompt`), tests, review scores, fix requests, commits, and draft PRs. Source: `~/.tm-am2/events.jsonl`,
  plus a replay of `cycles.jsonl` for older cycles.
- `bin/tm watch --worker`: live output of the running worker CLI. Worker stdout now streams into its log as it runs.
- `bin/tm watch --panel`: compact queue + quota panel (`watch -c -t -n 30 bin/tm watch --panel`).
- Desktop dashboard: `bin/dashboard` opens tmux session `tm-ceo` (feed | worker | panel) in a terminal;
  reattach with `tmux attach -t tm-ceo`.

## License

MIT. See [LICENSE](LICENSE).
