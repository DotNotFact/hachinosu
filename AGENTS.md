# Repository guide

Use GUIDE.html for commands. Select the relevant contract from domains/README.md before implementing a feature. Only load a second card for a separate risk.

Follow explicit commands first. For natural language requests, edit the selected project. When asked to create a project without a destination, use `hachi new <slug>` in the root. The default destination is `projects/<slug>`. An absolute HACHI_PROJECTS overrides the parent. Report the path and run the project's own checks. Use domains/film.md for video direction. Load related cards with + when needed. The plan command gives suggestions only.

Read this guide before editing. Inspect the working tree and the relevant directory first. Preserve existing changes. Use only the requested project.

- For an ambiguous product decision, use the grill-me skill.
- For work spanning multiple roles, start with `agents/conductor.md`.
- Check evidence with `skills/claims-check/SKILL.md` and `skills/proof-of-work/SKILL.md`.
- Before delivery use the review skill. Record unresolved items with the handoff skill.
- Use `rules/approvals.md` before an external or irreversible action.
- Run `pwsh -NoProfile -File tools/hachi.ps1 verify` after edits. Keep the skill catalog current with the evals command.
- Leave secrets out of logs, prompts and version control.

## Routing

Start with rules/harness-system-prompt.md. Read only the relevant policy and role. See skills/README.md for the registry, EVAL_CATALOG.md for evaluation scenarios and evals/README.md for isolation. Treat model names as examples, confirm the local configuration. Load rules/visual-loop.md for visual work, rules/approvals.md for side effects, rules/verification-contract.md for delivery and agents/motion-critic.md for animation review. Explicit commands take precedence. Use project-relative paths. Never publish local journals or model outputs.
