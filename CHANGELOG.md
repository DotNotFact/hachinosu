# Changes

## Unreleased

- Added `hachi check --tier 0/1/2 [--base SHA] [--json]` with `tiers.toml`, affected test selection (`tools/affected.py`) and timeout/SLO handling (`tools/tier_runner.py`).
- Added `hachi verify --json` and `hachi verify --affected`: all 13 gate checks in a JSON report (`{schema, mode, reason, changed_files, checks[], summary}`), text output unchanged.
- Added task/evidence schema validation in `tools/task_gate.py` (`validate`, `evidence`, `run`) and `skills.lock.json` quarantine in `tools/skill_lock.py` (`hachi skill ...`).
- Added `/context` inspection (`tools/context_inspect.py`, `hachi context`), cache/usd resource accounting in `eval-run.py`/perpetual rounds, and `tools/loop_control.py`, `tools/sync_core.py`, `tools/triage_draft.py`, `tools/eval_errors.py`, `tools/loop_worktree.py`, `tools/gpu_lease.py`.
- Added `tools/inventory.py` (filesystem inventory checked against README and skill registry), `tools/eval_contours.py` (fast/full local eval contours), `tools/loop_config.py` (`loop.json`, `--loop-control`), `tools/event_log.py` (append-only events with secret redaction), `tools/aux_model.py` (free-only aux model resolution), `tools/handoff.py` (`handoff.json` and context budgets), `tools/mcp_trust.py` (MCP trust registry and schema fingerprints), `tools/skill_search.py` (BM25 search with recall@k), `tools/discovery.py` (unittest/pytest/JUnit/CI/issues adapters).
- Added style gate (`tools/style_gate.py`, wired into `hooks/verify.ps1`) and prompt surface golden check (`tools/prompt_surface.py`).
- Added explicit `wsl` sandbox backend (`tools/sandbox.py`) and `hachi doctor` lines for docker/wsl; added `.devcontainer` runArgs.
- Hardened skill scanning (all text files, injection patterns, URL allowlist, line-hash baseline), exec policy (default audit log, approval-gate `ask`, option allowlist, parent junction checks) and approval-scan rules.
- Exported kits verify `templates/public/manifest.sha256` via `tools/manifest-check.py`; detached perpetual daemon hides console windows on Windows (`CREATE_NO_WINDOW`).

## 0.3.0

- Full portable skills and role registry, with an additional evaluation suite for agents and rules.
- Shared destination checks for init and new. Existing files are preserved.
- Invalid worker receipts fail closed. Local dashboards show elapsed time and measured token coverage. Partial token reports remain unknown.
- Contributor and private reporting instructions. All verification runs locally.

## 0.2.0

Initial portable CLI, project starter, local verification and evaluation catalog.
