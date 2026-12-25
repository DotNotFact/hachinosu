# JetBrains IDEA / Air debugger MCP protocol

Source: JetBrains official docs, checked 25.12.2026:
- https://www.jetbrains.com/help/idea/mcp-server.html.md
- https://www.jetbrains.com/help/idea/agentic-debugging.html.md
- https://www.jetbrains.com/help/air/air-in-ides-extend-agent-capabilities.html.md
- https://www.jetbrains.com/help/air/air-in-ides-manage-agents.html.md

The concrete tool list depends on the IDE, project, plugins, enabled skills and the agent session. Discover the live list; do not invent tool names.

## How tools are exposed
- **Shared MCP server** exposes debugger tools together with analysis, formatting and other IDE tools. In router mode (`execute_tool`, IntelliJ IDEA 2026.2+) all router-only tools are hidden behind the `ij-debugger` skill.
- The skill is bundled in JetBrains Air; in external clients invoke `/ij-debugger` (Claude Code) or `$ij-debugger` (Codex).
- The skill is a recipe: which tool to call, in what order, what evidence to collect and how to clean up.

## Debugger tools (`xdebug_*`)
Provided by the Debugger MCP toolset plugin (bundled in IntelliJ IDEA):
- `xdebug_start_debugger_session` — start by `configurationName` or by `filePath` + `line`; optional `programArguments`, `workingDirectory`, `envs` (allowed names only), `timeout` (default 60000 ms).
- `xdebug_get_debugger_status` — status, `sessions[]`, `activeSessionId`.
- `xdebug_control_session` — `STEP_INTO`, `STEP_OVER`, `STEP_OUT`, `RESUME`, `PAUSE`, `STOP`, `WAIT_FOR_PAUSE`, `DRAIN_EVENTS`; returns `running|paused|stopped`, `breakpointErrorsTail`, `tracepointOutputsTail`.
- `xdebug_list_breakpoints` — breakpoint fields: `id`, `type`, `file`, `line`, `enabled`, `owner`, `condition`, `isLogMessage`, `isLogStack`, `temporary`, `suspendPolicy`, `hitCount`.
- `xdebug_set_breakpoint` — `filePath` + `line` or `breakpointId`; optional `condition`, `isLogMessage`, `isLogStack`, `temporary`, `suspendPolicy` (`ALL`, `THREAD`, `NONE`; default `ALL`), `enabled`.
- `xdebug_remove_breakpoint` — by `breakpointId`, `filePath` + `line`, or `owner` (default `agent`); if only `owner` is provided, removes all breakpoints of that owner.
- `xdebug_get_threads`, `xdebug_get_stack` (`offset`/`limit`, default up to 200 frames), `xdebug_get_frame_values`, `xdebug_get_value_by_path`, `xdebug_evaluate_expression`, `xdebug_set_variable`, `xdebug_run_to_line`.

## Evidence rules
- Prefer **log points**: `isLogMessage` / `isLogStack` with `suspendPolicy: NONE` — the program keeps running while the value and stack are recorded.
- A successful `xdebug_set_breakpoint` does not guarantee that `condition` or tracepoint output fires. Breakpoint error and tracepoint output events are currently reported only by JVM-based debuggers (Java, Kotlin, etc.).
- For concurrency and flaky tests use `suspendPolicy: THREAD`, then collect the stack trace and evaluated values per thread; repeat until the race reproduces.
- For method/interface/exception breakpoints and dependency-style conditions, use the IDE debugger capabilities directly; if a tool is unavailable, say so instead of replacing evidence with a guess.
- UI-only debugger features are NOT exposed through MCP tools: `trace stream chain` (stream debugging), `hot swap`, and UI «calculate and log». Use log points as the MCP equivalent of «calculate and log»; do not promise UI-only features to the agent.
- The debugger is a window into runtime capabilities that are also reachable through a protocol/API, not only through the IDE window; a debugger can be driven without an IDE window when the host exposes the tools.

## Ownership and cleanup
- The `owner` field separates agent breakpoints (`owner=agent`) from the user's (`owner=user`). Remove only breakpoints you created; never delete the user's breakpoints.
- At the end of diagnosis remove all agent log points/breakpoints and keep the captured stack trace and evaluated values in the report.
