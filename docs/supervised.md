# Testing a connected phone

The owner asks to use the phone for a particular app and test. That request is sufficient for routine in-scope actions, including reconnecting to the same verified phone and repeating a run. Stop when the task ends, the owner withdraws access, the device is uncertain or the scope changes. Android still controls pairing and unlocking. A trusted local agent can do the following without another owner prompt.

1. Build and review a debuggable, standalone `.lab` or `.qa` APK with its own package. Keep real player data and permissions separate. Use `android-lab devices list` to identify the connected phone. The primary display will be in use.
2. In the project directory plan the run. Replace `ALIAS` and `qa` with the phone alias and suite name.

```powershell
android-lab supervise --device ALIAS --project . --suite qa
```

3. Check the package, APK hash, actions, display and readiness. Keep the first `phone_tag` private for this task. On reconnect compare the tag with the first plan, even if the alias looks the same. A different tag means a different or unverified phone. Pass the returned `plan_id` locally with the same arguments. Never publish a plan ID. It expires in three minutes. A new proposal replaces the previous one. A changed connection, reboot, artifact or workflow requires a fresh plan.

```powershell
android-lab supervise --device ALIAS --project . --suite qa --confirm PLAN_ID
android-lab report --last
```

4. Check execution, assertions, safety and cleanup separately. An installed QA package blocks replacement. Only the newly installed test app is eligible for removal. Use `sessions list`, `sessions cancel SESSION` and `sessions recover` for interruptions. Use `devices revoke ALIAS` to cancel and invalidate proposals. Preserve unresolved leases for recovery. No command grants ongoing unattended control.

## A reusable probe

Declare a prebuilt device suite in `android-lab.json`. Its workflow may use `assert_display`, `relaunch` and the following measurements. At least one metric or progress assertion is required. The supervisor limits probe-only runs to 150 seconds.

```json
{"suites":{"qa":{"variant":"lab","prebuilt":true,"timeout":120,"workflow":"qa.json"}}}
```

```json
{"steps":[
  {"op":"probe"},
  {"op":"assert_metric","name":"ready","min":1,"timeout":20},
  {"op":"assert_progress","names":["frames","callbacks"],"timeout":15}
]}
```

For each launch, read the `android_lab_run` string extra. While resumed, atomically replace `files/android-lab.json` in app-private storage. Use the actual window display ID. Start the sequence at one and increase it with every sample. Example payload with a placeholder run value follows.

```json
{"run":"LAUNCH_VALUE","display":0,"seq":1,"metrics":{"ready":1,"frames":10,"callbacks":35}}
```

Publish at most 4 KiB with 1–48 named signed integers within the exact JSON integer range (absolute value below 2^53). Use lowercase names matching `[a-z][a-z0-9_]{0,39}`. Never include identifiers or private content. A fresh snapshot is required for each operation. Progress checks every selected counter against the first fresh sample. Metric bounds are inclusive. Assertion timeouts are 1–60 seconds. The same three operations work via `lab_step` for an eligible probe-enabled session. Session checks cover placement, package and freshness. The app itself supplies the values.

## Existing Flowframe debug install

`android-lab supervise --device ALIAS --observe-apk PATH` plans a read of the cache-presence flag and recent numeric audio history for a byte-matched Flowframe debug APK. Add `--launch --seconds 20` to bring it forward and collect a second sample. Use the same options with `--confirm PLAN_ID`. It never replaces, clears, force-stops or removes that install. App launch can start gameplay and cause normal app writes. Compare before and after counters because the log window can include older sessions. Missing logs are inconclusive. The result is diagnostic and functional status remains unverified. There is no microphone capture or speaker waveform.

## Exercising a QA app

An instrumented QA app can implement the [in-app protocol](exercise.md). A suite declares at least one metric or progress assertion and one `exercise` step. The timeout is capped at 300 seconds when exercising the app. The broker sends typed actions to the app's private mailbox and checks the launch, display, UID and APK. This path exposes no arbitrary shell or global touch injection. The app can capture its own windows and audio. Trust and review its implementation before running it.

Use `--live` to stream samples during action batches to stderr. With `--interactive`, the local CLI reads one JSON action, array of actions or `{"op":"probe"}` per line after the scripted steps. Enter `close` or end input for cleanup. The original session deadline still applies. Use these options in both commands. Example input follows.

```jsonl
{"action":"pause"}
{"action":"shot"}
{"action":"resume"}
[{"action":"configure","speed":2,"mode":2},{"action":"wait","ms":1500},{"action":"record","ms":3000}]
```

Keep local `replay.json` and the private `trace-N` subdirectories. To repeat, add `--replay PATH` to both plan and confirmation with a compatible suite for the same package. Inspect the entire replacement workflow before running it. `android-lab compare BEFORE_SESSION AFTER_SESSION` checks that scripts, window counts and modes match, then compares diagnostics. Review routes, sample counts and timing before attributing a difference to a code change.

Playback mix requires `--allow-mix` and Android's permission screens. A local flag never accepts the system prompts. A silent system tap with a healthy game callback is inconclusive. No microphone fallback is part of this protocol.

## Updating the installed debug player

When the owner requests an in-place update of Flowframe, use a separate, local command with the exact known installed APK and reviewed replacement. Leave the player first. The broker checks the process count and Android UID state twice. It accepts a stopped player or one cached process. An active or unrecognized state at either check blocks the update. Repeat the reviewed command with its single-use confirmation. This persists after the test and replaces the app code while preserving the app data directory.

```powershell
android-lab supervise --device ALIAS --from-apk OLD_DEBUG_APK --update-apk NEW_DEBUG_APK
```

The operation is limited to Flowframe debug. It requires matching signers, launcher, no additional permissions, an idle player and byte verification before and after install. Android enforces version and signature checks. An interrupted update can have an uncertain result. Check the installed identity before retrying. The player never enters the cleanup ledger. A verified install does not prove gameplay. Use the separate observer to test a launch.
