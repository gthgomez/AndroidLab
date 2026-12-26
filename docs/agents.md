# Coding-agent integration

Set Android Lab as the default for runtime Android testing. Ask the broker for a plan, then run the suite or open a scoped exploratory session. A ready emulator takes precedence when it meets the requirements. A qualified physical device may be an automatic fallback after the owner has confirmed phone use for this task. Honor blocked operations and preserve the difference between device setup and verified behavior. Keep raw ADB away from unsupported or denied operations. An explicit owner request to use the phone for the named app is the first confirmation. Use the local [supervised workflow](supervised.md) on the primary display. Do not ask again for in-scope operations, reconnects to the same verified phone, builds or retries. Recheck the plan on every attempt. Stop on revocation, task end, ambiguous identity or a material scope change.

The MCP entry runs the installed Python executable and passes it the absolute path to `run_lab.py` and the `mcp` command. It shares state and qualification with the CLI. The PowerShell registration script supports the three local clients individually.

```powershell
$runner = Join-Path $env:LOCALAPPDATA 'AndroidLab/install/run_lab.py'
$python = (Get-Command python.exe).Source
codex mcp add android-lab -- $python -B $runner mcp
babel mcp add android-lab python $runner mcp
.\scripts\Register-Agent.ps1 -Agent Cursor
```

For Cursor add one entry at `mcpServers.android-lab` in the user's MCP configuration. Set `command` to the Python executable and `args` to the array described above. Enable that server only. Inspect the entry with `cursor-agent mcp list-tools android-lab`. See the [Cursor MCP guide](https://cursor.com/docs/mcp).

Invoke `lab_doctor` and `lab_plan` in a fresh session as an integration check. `lab_run`, `lab_start`, `lab_step` and `lab_close` return a job ID promptly. Poll `lab_job` for the result. Resume polling with a short pause when it reports `running`. Use `lab_cancel_job` to stop an in-progress operation. Finish exploratory sessions with `lab_close`. The owner can also cancel a session or recover its resources through the CLI.

Remove a registration with `codex mcp remove android-lab`, `babel mcp remove android-lab`, or by removing only the added Cursor entry. Keep unrelated MCP registrations intact.

Host/cloud agents with no personal-device authority can install the runner against their own SDK. The local MCP entry does not bridge cloud agents to personal hardware.
