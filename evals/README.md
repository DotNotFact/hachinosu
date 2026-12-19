# Evaluation suites

The [16 agent and rule cases](contracts.json) supplement the skill suites. Give the worker only the guide and prompt. Grade its saved answer independently against expected and fail. A failure condition overrides a positive observation. Mark unobserved evidence as ungraded. Compare identical case IDs and record the actual provider, elapsed time and measured usage. Unit tests check the suite itself, not any model's performance.

See [EVAL_CATALOG](../EVAL_CATALOG.md) and each skills/<name>/evals.md. Use hachi eval review for a dry run. Test prompts in isolated working copies, keep the expected answers outside the tested context, and record the actual output and failed criteria separately. The [landing task](coding-agent/landing3d/prompt.txt) is an additional UI exercise. Check the moving background, reduced motion and keyboard use. Do not commit generated answers, telemetry or raw logs.
