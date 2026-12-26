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

Declare a prebuilt device suite in `android-lab.json`. Its workflow may use `assert_display`, `relaunch` and the following measurements. At least one metric or progress assertion is required. The supervisor limits the run to 150 seconds.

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

These operations have no arbitrary shell, screen capture or coordinate input on the primary display. Use the isolated emulator for exploratory UI input and negative controls.
