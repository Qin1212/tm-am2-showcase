# Project card: example

A template card. Copy to `projects/<name>.md` and fill in your own repo. TM-AM2
reads this before working in a project checkout.

| Field | Value |
|---|---|
| Repo | your-org/your-repo (set `publish:` in `config/models.yaml` to match if you want draft PRs) |
| Default branch | `main` |
| Workdir | `$TM_PROJECTS/example` (default `~/tm-projects/example`) — TM-AM2's own clone, never another agent's checkout |
| Test command | `pytest -q` (override per task with `test_cmd`) |
| Rules | Work only on `tm/<task>` branches. Never merge, force-push, or deploy. Do not commit secrets, credentials, or local state. |

## Notes

- Point `workdir` in the task queue at the clone TM-AM2 should use.
- Confirm CI ignores `tm/*` branches and draft PRs before enabling `publish:`.
