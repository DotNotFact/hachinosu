# Contributing to Hachinosu

Use a clean checkout, Python 3.11+, PowerShell 7 and Git. Check the installed tools with `pwsh -NoProfile -File tools/hachi.ps1 doctor`. Read changes to hooks and scripts before running a contributor's branch. No cloud account is required for local checks.

1. Create a topic branch and describe a reproducible failure using synthetic data.
2. Add a failing test, then make the smallest fix. Update documentation with any observable change.
3. For a skill, add positive and negative cases, check its routing boundary and run `pwsh -NoProfile -File tools/hachi.ps1 evals` to refresh the catalog.
4. Run `pwsh -NoProfile -File verify.ps1`. Record OS, versions, pass counts, and skipped checks. For UI include narrow and wide screenshots with private data removed.
5. Inspect `git diff --cached --stat` and the full staged diff. Never submit local traces, provider settings, screenshots of customer projects or personal workspaces. Include attribution and redistribution terms for dependencies.

Changes go through review. Describe rollback, any new external calls, and affected permissions. See [SECURITY.md](SECURITY.md) for private reporting.
