"""Owner-directed CLI runs. No enrollment, remote grant, general ADB commands or primary screenshots."""
from __future__ import annotations

import hashlib
import json
import re
import time

from .artifact import read_apk
from .common import LabError, json_read, json_write
from .device import DeviceSession
from .platform import EMU_SERIAL

# Numeric, app-specific fields only. No paths, ROM titles, log text, URIs or identifiers.
FIELDS = frozenset("""
speedFactor playbackMode hintActive stepP99us gapP99us stretchFrames completed fresh posted reused skipped lockP95us drawAndPostP95us unavailable canvasFailed
guestCycles wallNanos discardedWallNanos stream queuedFrames underrunCallbacks underrunFrames
overflowEvents droppedFrames trimEvents trimmedFrames callbackCount maxCallbackNanos bufferFrames
unavailableAudioFrames disconnected queued_frames_discarded overflow_dropped_frames trimmed_frames
underrun_callbacks first_enqueue_ns leading_silent_frames first_signal_callback_ns signal_seen
""".split())
FLOWFRAME = "com.gba.emulator.shell.debug"
QA_ACTIONS = {"exercise", "probe", "assert_metric", "assert_progress", "assert_display", "relaunch"}


def numeric_audio(raw):
    rows = []
    for line in raw.splitlines():
        match = re.match(r"(gameplay completed=|audio stream stopped: |audio startup: )", line)
        if not match:
            continue
        numbers = {k: int(v) for k, v in re.findall(r"\b([a-zA-Z_][a-zA-Z_0-9]*)=(-?\d{1,18})\b", line) if k in FIELDS}
        if numbers:
            rows.append(numbers)
    return rows[-32:]


def player_state(work, uid):
    """Return process counts and Android scheduling state only, never PIDs or UID."""
    status, pids = work.shell("pidof", FLOWFRAME, check=False)
    processes = None
    if status == 1 and not pids.strip():
        processes = 0
    elif not status and re.fullmatch(r"\d+(?:\s+\d+)*", pids.strip()):
        processes = len(pids.split())
    code, state = work.shell("cmd", "activity", "get-uid-state", uid, check=False)
    match = re.fullmatch(r"(\d{1,2}) \((?:PROCESS_STATE_)?([A-Z_]+)\)", state.strip())
    cached = ("CACHED_EMPTY", "CACHED_ACTIVITY", "CACHED_ACTIVITY_CLIENT", "CACHED_RECENT")
    label = match[2] if not code and match else None
    return {"processes": processes,
            "uid_state": int(match[1]) if label else None,
            "cached": label in cached if label else None,
            "stopped": label == "NONEXISTENT" if label else None}


def idle_player(work, uid):
    state = player_state(work, uid)
    # A cached Activity can stay resident long after a user leaves the
    # player. Only allow an unambiguous cached or fully stopped process.
    return ((state["processes"] == 0 and state["stopped"] is True)
            or (state["processes"] == 1 and state["cached"] is True))


def inspect_app(work, foreground):
    """Existing install is never added to the broker's cleanup ledger."""
    work.assert_bound()
    if foreground:
        work.placement()
    if work.package != FLOWFRAME:
        raise LabError("unsupported_profile", "No numeric observer for this package")
    uid = work.isolated_uid()
    work.check_owner()
    code, result = work.shell("run-as", work.package, "test", "-s", "cache/rom-smoke.gba", check=False)
    cached = True if code == 0 else False if code == 1 and not result.strip() else None
    work.check_owner()
    player = player_state(work, uid)
    raw = work.shell("logcat", "-b", "main", "-d", "-t", "5000", "--uid=" + uid,
                     "-v", "raw", "-s", "FlowframeEmu:I", "GbaApuAudio:D")
    work.assert_bound()
    if foreground:
        work.placement()
    return {"player": player, "cache_probe_present": cached, "recent_audio": numeric_audio(raw)}


def select(broker, alias):
    platform = broker.platform
    matches = [d for d in platform.devices(strict=True) if d["id"] == alias and d["state"] == "device"
               and not EMU_SERIAL.fullmatch(d["serial"])]
    if len(matches) != 1:
        raise LabError("device_unavailable", "Select exactly one connected physical phone")
    device = matches[0]
    identity = platform.identity(device, "supervised")
    if identity["api"] < 30 or platform.adb("shell", "am", "get-current-user", device=device).strip() != "0":
        raise LabError("unsupported_user", "Supervision requires Android 11+ and user zero")
    if not platform.health(device, {"min_battery": 25, "max_thermal": 1}):
        raise LabError("device_health", "Battery or thermal state cannot safely admit the trial")
    return device | {"identity": identity, "api": identity["api"], "kind": "supervised",
                     "resources": ["physical:" + identity["device_identity"]]}


def check_update(old, new):
    """Only the named debug player can receive a persistent, in-place update."""
    for app in (old, new):
        if (app["package"] != FLOWFRAME or app["instrumentation"] or not app["activity"]
                or not app["signers"]):
            raise LabError("owner_scope", "Expected two signed Flowframe debug builds")
    if (old["signers"] != new["signers"] or old["activity"] != new["activity"]
            or set(new["permissions"]) - set(old["permissions"]) or old["sha256"] == new["sha256"]):
        raise LabError("incompatible_update", "Signer, launcher or permissions changed, or identical APK")


def update_player(work, old, new, staged):
    # Never enter the install/cleanup ledger. No downgrade, clear, uninstall,
    # automatic permission grant, test-only flag or unsigned replacement.
    from .common import digest
    check_update(old, new)
    work.check_owner()
    if not work.installed_bytes_match(old) or digest(staged) != new["sha256"]:
        raise LabError("artifact_changed", "Expected source or replacement APK changed")
    uid = work.isolated_uid()
    if not idle_player(work, uid):
        raise LabError("player_running", "Exit Flowframe before updating the installed app")
    work.data.update(update_state="pending", update_uid=uid)
    work.save()
    work.state.event(work.session, "update_started")
    # Journal writes can block. Recheck identity, idle player and revocation
    # after these writes, immediately before dispatch.
    try:
        work.check_owner()
        if not work.installed_bytes_match(old) or work.isolated_uid() != uid or digest(staged) != new["sha256"]:
            raise LabError("artifact_changed", "Player or replacement changed before dispatch")
        if not idle_player(work, uid):
            raise LabError("player_running", "Exit Flowframe before updating the installed app")
        if work.cancelled():
            raise LabError("cancelled", "Update cancelled before install")
    except (Exception, KeyboardInterrupt):
        work.data["update_state"] = "not_dispatched"
        work.save()
        raise
    try:
        code, output = work.adb("install", "-r", "--user", "0", "--no-streaming", staged, timeout=75, check=False)
        work.check_transport()
        if not work.installed_bytes_match(new) or work.isolated_uid() != uid:
            raise ValueError()
    except (Exception, KeyboardInterrupt):
        raise LabError("update_unverified", "Interrupted or unverified replacement. Check installed bytes first.",
                       uncertain=True) from None
    work.data["update_state"] = "verified"
    work.save()
    work.state.event(work.session, "update_verified", same_uid=True)
    if code or "Success" not in output.splitlines():
        raise LabError("install_result", "Verified new bytes but installer reported a failure", uncertain=True)


def reconcile_update(work):
    """Resolve a lost installer response without retrying or owning either APK."""
    data = work.data
    work.rebind_cleanup_transport()
    if work.isolated_uid() != data["update_uid"]:
        raise LabError("update_unverified", "Player UID changed. Check device before continuing")
    if work.installed_bytes_match(data["artifact"]):
        state = "verified"
    elif work.installed_bytes_match(data["plan"]["previous_artifact"]):
        state = "original_present"
    else:
        raise LabError("update_unverified", "Installed APK is still unrecognized")
    work.check_transport()
    data["update_state"] = state
    work.state.event(work.session, "update_reconciled", status=state)
    work.save()


def supervised_plan(broker, args):
    if bool(args.update_apk) != bool(args.from_apk):
        raise LabError("owner_scope", "Use --update-apk and --from-apk together")
    existing = bool(args.observe_apk or args.update_apk)
    if args.update_apk:
        if args.launch or args.seconds or args.live or args.allow_mix or args.interactive or args.replay:
            raise LabError("owner_scope", "Use a standalone update without run or exercise options")
        path = args.update_apk
        old = read_apk(args.from_apk, broker.config)
        name, required, steps = "update", ["update"], []
    elif args.observe_apk:
        if args.interactive or args.allow_mix or args.replay or args.live:
            raise LabError("owner_scope", "Exercise options apply to temporary QA packages only")
        path = args.observe_apk
        if not 0 <= args.seconds <= 60:
            raise LabError("invalid_duration", "Use 0 to 60 seconds")
        steps = []
        required = ["numeric_audio"] + (["launch"] if args.launch else [])
        name = "observe"
    else:
        if args.launch or args.seconds:
            raise LabError("invalid_suite", "Launch and seconds apply only to observation")
        project = broker.project(args.project)
        suite = project.suite(args.suite)
        if args.replay:
            if "exercise" not in suite["requires"] or args.replay.stat().st_size > 100000:
                raise LabError("invalid_replay", "Replay requires a compatible exercise suite")
            recorded = json_read(args.replay)
            if not isinstance(recorded.get("steps"), list):
                raise LabError("invalid_replay", "Expected saved steps")
            project.manifest["suites"][args.suite] = {
                **{k: v for k, v in suite.items() if k != "workflow"}, "steps": recorded["steps"]}
            suite = project.suite(args.suite)
        steps = suite["steps"]
        required = suite["requires"]
        from .exercise import needs_mix
        if (args.interactive or args.allow_mix) and "exercise" not in required:
            raise LabError("invalid_suite", "Choose an exercise-enabled suite")
        if not args.allow_mix and any(s["op"] == "exercise" and needs_mix(s["actions"]) for s in steps):
            raise LabError("mix_permission", "Use --allow-mix and approve the Android system prompt")
        if (not suite.get("prebuilt") or suite["kind"] != "device"
                or set(required) - {"exercise", "probe", "placement", "launch", "native_arm64"}
                or "probe" not in required or any(s["op"] not in QA_ACTIONS for s in steps)
                or not any(s["op"] in ("assert_metric", "assert_progress") for s in steps)):
            raise LabError("invalid_suite", "Use a prebuilt QA measurement workflow")
        path = project.apk(suite)
        name = args.suite
    artifact = read_apk(path, broker.config)
    if args.update_apk:
        check_update(old, artifact)
    if args.replay and recorded.get("package") != artifact["package"]:
        raise LabError("invalid_replay", "Replay belongs to another package")
    if (artifact["instrumentation"] or not artifact["activity"]
            or (existing and artifact["package"] != FLOWFRAME)
            or (not existing and not artifact["package"].endswith((".lab", ".qa")))):
        raise LabError("owner_scope", "Expected an exact supported install or a standalone QA build")
    device = select(broker, args.device)
    abis = broker.platform.prop(device, "ro.product.cpu.abilist").split(",")
    if (artifact["min_sdk"] > device["api"] or (not existing and suite["min_sdk"] > device["api"]) or (artifact["abis"] and not set(abis).intersection(artifact["abis"]))
            or ("native_arm64" in required and "arm64-v8a" not in abis)):
        raise LabError("incompatible", "App and phone SDK or CPU do not match")
    boot = broker.platform.boot_identity(device)
    plan = {"route": "supervised", "device": device["id"], "suite": name, "artifact": artifact,
            "steps": steps, "required": required, "seconds": args.seconds, "display": 0,
            "existing": existing, "interactive": args.interactive, "live": args.live,
            "allow_mix": args.allow_mix, "timeout": 150 if existing else min(suite["timeout"], 300 if "exercise" in required else 150)}
    if args.update_apk:
        plan["previous_artifact"] = old
        plan["idle_policy"] = "stopped_or_cached"
    # Bind a local confirmation to the exact app, operations, device, connection and boot.
    binding = json.dumps([plan, device["identity"], device["transport_id"], boot], sort_keys=True)
    plan["fingerprint"] = hashlib.sha256(binding.encode()).hexdigest()
    return plan, device, boot, path


def supervise(broker, args):
    plan, device, boot, path = supervised_plan(broker, args)
    if not args.confirm:
        try:
            DeviceSession(broker.platform, broker.state, "", {"device": device}, None).check_lock()
            readiness = "awake_unlocked"
        except LabError as err:
            if err.code != "lock_state":
                raise
            readiness = str(err)
        # Private comparison tag for the local operator across wireless alias changes.
        # Keep it out of reports and MCP. A new connection still needs a fresh plan.
        return plan | {"readiness": readiness, "phone_tag": device["identity"]["device_identity"][:24],
                       "plan_id": broker.state.propose(device["id"], plan["fingerprint"])}
    data = {"project": plan["artifact"]["package"], "suite": plan["suite"], "plan": plan,
            "route": "supervised", "planned_device": device["id"], "device": device, "boot": boot,
            "artifact": plan["artifact"], "display": 0, "required": plan["required"],
            "execution": "started", "functional": "unverified", "safety": "unverified",
            "cleanup": "pending", "evidence": "partial", "live": args.live}
    session, _ = broker.state.acquire(device["resources"], plan["timeout"], data, plan_id=args.confirm)
    directory = broker.directory(session)
    work = DeviceSession(broker.platform, broker.state, session, data, directory)
    with broker.state.operation(session):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            wait_end = time.monotonic() + min(60, plan["timeout"] // 3)
            while True:
                try:
                    work.check_owner()
                    break
                except LabError as err:
                    if err.code != "lock_state" or work.cancelled() or time.monotonic() >= wait_end:
                        raise
                    time.sleep(3)
            broker.state.event(session, "owner_directed", fingerprint=plan["fingerprint"])
            if "previous_artifact" in plan:
                staged = directory / "replacement.apk"
                if read_apk(path, broker.config, stage=staged) != data["artifact"]:
                    raise LabError("artifact_changed", "Replacement changed after planning")
                update_player(work, plan["previous_artifact"], data["artifact"], staged)
                data["evidence"] = "complete"
            elif plan["existing"]:
                if not work.installed_bytes_match(data["artifact"]):
                    raise LabError("owner_scope", "The installed package does not match the reviewed APK")
                before = inspect_app(work, False)
                broker.state.event(session, "history", **before)
                if args.launch:
                    work.launch()
                if args.seconds or args.launch:
                    end = time.monotonic() + args.seconds
                    while time.monotonic() < end:
                        work.placement()
                        time.sleep(1)
                    after = inspect_app(work, True)
                    broker.state.event(session, "history_after", **after)
                data["evidence"] = "complete"
            else:
                staged = directory / "app.apk"
                if read_apk(path, broker.config, stage=staged) != data["artifact"]:
                    raise LabError("artifact_changed", "QA artifact changed after planning")
                work.check_lock()
                work.install(data["artifact"], staged)
                work.isolated_uid()
                work.launch()
                replay = {"package": work.package, "sha256": data["artifact"]["sha256"], "steps": []}
                for step in plan["steps"]:
                    replay["steps"].append(step)
                    json_write(directory / "replay.json", replay)
                    broker.step_locked(session, data, step)
                if args.interactive:
                    console(broker, work, replay)
                data.update(functional="passed", evidence="complete")
            data.update(execution="finished", safety="owner_supervised")
        except LabError as err:
            broker.record_error(session, data, err)
        except KeyboardInterrupt:
            broker.record_error(session, data, LabError("cancelled", "Operator cancelled the session"))
        except Exception as err:
            broker.record_error(session, data, LabError("internal_error", type(err).__name__))
        finally:
            broker.state.update(session, data)
            broker.cleanup_locked(session, data)
    return broker.report(session)


def console(broker, work, replay):
    """Stream one typed action or a timed batch at a time until close or lease expiry."""
    import queue
    import sys
    import threading
    from .exercise import validate
    lines = queue.Queue(maxsize=1)

    def read():
        while True:
            line = sys.stdin.readline(12001).removeprefix("\ufeff")  # PowerShell UTF-8 pipeline
            lines.put(line)
            if not line or line.strip() == "close":
                return

    threading.Thread(target=read, daemon=True).start()
    print(json.dumps({"ready": True, "session": work.session}), flush=True)
    while not work.cancelled():
        try:
            line = lines.get(timeout=0.5)
        except queue.Empty:
            continue
        if not line or line.strip() == "close":
            return
        if len(line) > 12000 or len(replay["steps"]) >= 100:
            raise LabError("invalid_exercise", "Input or session limit reached")
        try:
            from .probes import unique
            value = json.loads(line, object_pairs_hook=unique)
        except (ValueError, RecursionError):
            raise LabError("invalid_exercise", "Expected one JSON action or array per line") from None
        if value == {"op": "probe"}:
            step = value
        else:
            step = {"op": "exercise", "actions": value if isinstance(value, list) else [value]}
            validate(step)
        replay["steps"].append(step)
        json_write(work.directory / "replay.json", replay)
        result = broker.step_locked(work.session, work.data, step)
        print(json.dumps(result), flush=True)
    raise LabError("cancelled", "Session cancelled or expired")
