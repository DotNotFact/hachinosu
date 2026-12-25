# Local workflow

## Moving a project

After the interview, list confirmed risks in a local JSON file, for example `{"risks":["frontend","film"],"include":["copywriting"],"exclude":["web-design-guidelines"]}`. Choose from frontend, backend, cli, film, motion, ai, devops, performance, security and rust. Both skill overrides are optional. Preview with `hachi pack risks.json`. Use the same input for `hachi new my-store auto risks.json` or `hachi init <empty-directory> auto risks.json`. The lock records the selected resources and reasons. Unknown risks and missing required skills stop creation.

`hachi new my-store` and `hachi init <empty-directory>` include five core skills with their evaluation cases. Append `full` for the complete skill library, roles, rules and domain cards, or `minimal` for the bare starter. Move the entire folder including `.agents` and `.hachi`. Open the project and ask the assistant to read AGENTS.md. Local skill discovery depends on the client. A client can always read the selected SKILL.md directly.

Run `pwsh -NoProfile -File hooks/verify.ps1` from the new root to check the snapshot. Its version and hashes live in `.hachi/lock.json`. These detect changed files, not malicious replacements of the lock itself. There is no background sync. Keep project-specific additions separate and compare against a fresh starter before upgrading. The Hachinosu CLI and model runtimes remain separate installations.

For core and full copies, confirm that both `.agents/skills` and `.hachi/lock.json` arrived. Keep the `Hachinosu profile` line in AGENTS.md so verification can detect the loss of both hidden directories. Open the copy as its own workspace in a fresh chat. Edits stay local to each copy. Chat history and client settings are separate.

The local dashboard reports elapsed time and token coverage. A dash means unknown. A successful response without a judge gets a skipped quality gate. Worker and judge usage are included only when both report valid counters.

Use `pwsh -NoProfile -File tools/hachi.ps1 help` to see the command list. Run from the kit root.

- `verify` prepares skill links and the reader, then checks links, Markdown references, the catalog and tests. The scanner is static. It cannot authorize actions.
- `test` runs the unit tests. `mutate` reports assertion failures separately from runtime errors and timeouts. Its default exit code reflects the integrity of the run. Use the Python mutation script with `--strict` to require every mutant to fail an assertion.
- `eval handoff` previews cases offline. `report` grades saved results. A model run requires an explicit model choice, a separate sandbox, a budget and permission to send each input.
- `dashboard` generates a private HTML summary. Missing measurements stay blank. `compare examples/scores.json` checks the sample candidate. No command merges changes.
- `doctor` expects a Git checkout. Optional Orca and local model commands require their own tools. The basic checks need neither.
- `install.ps1` previews profile links. Use a disposable profile for the first installation. Existing unrelated paths are conflicts.

## Safety

Use one working directory per writer and one reviewer with a clean context. Keep execution logs out of the repository. Never run untrusted tests in a credentialed environment. A workspace directory alone provides no process isolation.

## Checked changes

Press G in the controller or run `pwsh -NoProfile -File tools/hachi.ps1 pipeline develop`. The two bundled text functions already pass their contracts. A second run consumes no model tokens while the contracts pass. Use V to inspect the last applied change and B to undo it while its hash still matches.

For a new local task put a Python file under `tools/transforms/`. The file must contain only simple functions with one argument named s and one return expression. Put the requirements in `local/pipeline/contracts.json`. The following task works with a function that initially returns s.strip().

```json
{"tasks":[{"path":"tools/transforms/labels.py","function":"clean","goal":"Trim both ends and collapse runs of any whitespace (including tabs and newlines) into one ASCII space, preserving letter case.","examples":[["A   B","A B"],[" a ","a"]],"holdout":[["a  b  c","a b c"],["",""],["\tAbC\nd\t","AbC d"]]}]}
```

The supervisor compares two proposals, validates a restricted expression grammar and checks every example in a fresh interpreter. A separate local review must approve the result. The supervisor journals original bytes, replaces the file, checks it again and rolls back a failed post-check. Stop cancels future work. After an interruption use `pipeline recover` before restarting. Tests, the controller and arbitrary code remain outside automatic application. The per-task gate does not run the entire repository suite.

## Optional local rounds

Run `pwsh -NoProfile -File tools/hachi.ps1 pipeline` in a Windows terminal. The panel needs Python 3.11+ and a local OpenAI-compatible Basalt endpoint on 127.0.0.1 port 8090 serving qwen4-35b-a3b. No model is included. Each request asks for max effort with a bounded token budget.

- R starts one round. A runs up to ten rounds, then waits. Press A again to resume. S requests cancellation of this controller's work. Q exits.
- D queues one Python task. Enter a relative path under tools, scripts or tests with the inclusive first and last line numbers. Describe the goal and press R. V shows the last patch. Review it before applying and testing it. D only drafts code. It never applies a free-form patch.
- Without a task, the controller proposes local routing keywords for five skills. A separate model request reviews candidates. Fixed positive and negative cases check for regressions. B undoes the last accepted routing update if unchanged.
- From scripts use `pipeline run 3`, `pipeline status`, `pipeline stop`, or `pipeline route "request"`. After a crash use `pipeline recover` to archive interrupted state. It cannot infer usage for cancelled requests.

The examples in tools/routing.json cover Russian queries. Adapt both splits to your domain. The held-out split tests routing on these examples only. Repeated runs reuse the same examples.
