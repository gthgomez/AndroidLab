# In-app exercise protocol

This optional adapter runs in an owned debuggable QA package on an emulator or on the local supervised route. It builds on the [numeric probe](supervised.md). Use it for in-app interaction and analysis. No device-wide screen, microphone, file picker or general shell command is exposed. Review the app as trusted code. Numeric counters, pixels and audio are app-reported evidence.

## Workflow

```json
{"steps":[
  {"op":"assert_metric","name":"play","max":0},
  {"op":"exercise","actions":[
    {"action":"shot"},
    {"action":"play"},
    {"action":"wait","ms":1500},
    {"action":"record","ms":3000,"require_signal":1}
  ]},
  {"op":"assert_progress","names":["frames","posts","callbacks"]}
]}
```

Use 1–48 actions per batch. The combined delay budget is 75 seconds including 45 seconds for an optional permission prompt. At most six shots and 24 seconds of recordings fit in a batch. The deadline for the suite also includes setup, transfers and cleanup.

| Action | Parameters and behavior |
|---|---|
| `tap`, `swipe` | `x`, `y` in 0–10000 relative to the current app window, plus `x2`, `y2` for swipe. Duration `ms` 10–3000. |
| `button` | Held gamepad `mask` 1–1023 and `ms` 10–3000. Release on cancellation. |
| `play`, `pause`, `resume`, `shot` | App-defined play, menu transitions and an app-window PNG. No arguments. |
| `configure` | Flowframe uses integer `speed` 1–4, `mode` 1 Sync or 2 Steady Music. |
| `wait` | `ms` 10–30000. |
| `authorize_mix` | First action only. Request Android playback consent in the same batch as the mix recording. The app releases consent at batch end or if the broker heartbeat expires. Optional `shared: 1` requests shared output before Play for a mixer experiment. |
| `record` | `ms` 500–10000. Optional `mix: 1` includes Android playback. Add `require_signal: 1` for a synthetic test that must produce a signal on every requested layer. |

The application must check display, focus, lifecycle and the broker heartbeat before actions, release held controls on cancellation and confine gestures to its own windows. Flowframe uses the real game controls and a generated test input. Its optional playback capture selects only its own UID and game usage. Do not intercept Android permission screens.

## Mailbox and files

1. Read the broker launch nonce from `android_lab_run`. Continue writing the existing numeric probe and include `t_us` from the device monotonic clock. The broker delivers a UTF-8 JSON object in private `files/lab-request` by atomic rename. Bind the `run`, integer `display` and 16-character random hex `id`. Consume each request once. Use the `actions` array in order. Stop accepting actions if `files/lab-heartbeat` is stale.
2. Close `files/lab-result.zip` before atomically publishing `files/lab-reply`. Echo the three binding fields in the JSON reply with `bytes` for a successful transfer or `failed` for the zero-based failure index. The broker checks installed identity around transfer. The ZIP and expanded contents are limited to 32 MiB each. No extra members, absolute paths or directory extraction.
3. Include `trace.json` with the same bindings, `actions` containing one object with `index`, `start_us` and `end_us` for each step, plus up to 600 ordered numeric `samples`. Keep it below 512000 bytes. Use one monotonic clock. Save a shot at index N as `N.png` with dimensions at most 1080 each.
4. For each recording supply `N.in` and `N.out` at 32768 Hz. Include `N.mix` at 48000 Hz only if requested. Each file starts with seven little-endian unsigned 64-bit fields containing start, stop, first and last call times in nanoseconds, call count, maximum burst in frames and lost capture count. Append signed 16-bit little-endian interleaved stereo. Preallocate off the audio thread and detach the window before copying it to disk.

## Diagnostics

Open `trace-N/index.html` locally for the timeline. Each trace has `actions.json`, `timeline.json`, `analysis.json` and the requested WAV and PNG files. Compare callback boundaries only for fixed-size complete windows at similar burst sizes. Short impulses, gaps longer than 20 ms and silent lanes are clues. A legitimate pulse can produce a sharp edge. Missing frames, queue trims and producer drops are distinct. When available, stretched frames count extra PCM supplied to a low queue. The existing-app observer includes speed, mode, performance hint status and frame step and gap percentiles. Frame, presentation or callback stalls are measured over at least 1.5 seconds of comparable active samples. Counters are sampled, so their deltas cover less than the full audio window. Use explicit route assertions to detect wrong screens.

Inspect flags even when actions finish. A required signal rejects silent or incomplete lanes, timing mismatches and missing playback evidence after saving the trace. Ordinary guest silence and intentional surplus trimming can be valid. The optional shared route can behave differently from low-latency playback. These measurements cannot establish what reached a speaker or headset.
