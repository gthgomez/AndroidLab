"""Owner-directed CLI runs. No enrollment, remote grant, general ADB commands or primary screenshots."""
from __future__ import annotations

import hashlib
import json
import re
import time

from .artifact import read_apk
from .common import LabError
from .device import DeviceSession
from .platform import EMU_SERIAL

# Numeric, app-specific fields only. No paths, ROM titles, log text, URIs or identifiers.
FIELDS = frozenset("""
completed fresh posted reused skipped lockP95us drawAndPostP95us unavailable canvasFailed
guestCycles wallNanos discardedWallNanos stream queuedFrames underrunCallbacks underrunFrames
overflowEvents droppedFrames trimEvents trimmedFrames callbackCount maxCallbackNanos bufferFrames
unavailableAudioFrames disconnected queued_frames_discarded overflow_dropped_frames trimmed_frames
underrun_callbacks first_enqueue_ns leading_silent_frames first_signal_callback_ns signal_seen
""".split())
FLOWFRAME = "com.gba.emulator.shell.debug"
QA_ACTIONS = {"probe", "assert_metric", "assert_progress", "assert_display", "relaunch"}


def numeric_audio(raw):
    rows = []
    for line in raw.splitlines():
        match = re.match(r"(gameplay completed=|audio stream stopped: |audio startup: )", line)
        if not match:
            continue
        numbers = {k: int(v) for k, v in re.findall(r"\b([a-zA-Z_]+)=(-?\d{1,18})\b", line) if k in FIELDS}
        if numbers:
            rows.append(numbers)
    return rows[-32:]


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
    raw = work.shell("logcat", "-b", "main", "-d", "-t", "5000", "--uid=" + uid,
                     "-v", "raw", "-s", "FlowframeEmu:I", "GbaApuAudio:D")
    work.assert_bound()
    if foreground:
        work.placement()
    return {"cache_probe_present": cached, "recent_audio": numeric_audio(raw)}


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


def supervised_plan(broker, args):
    if args.observe_apk:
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
        steps = suite["steps"]
        required = suite["requires"]
        if (not suite.get("prebuilt") or suite["kind"] != "device"
                or set(required) - {"probe", "placement", "launch", "native_arm64"}
                or "probe" not in required or any(s["op"] not in QA_ACTIONS for s in steps)
                or not any(s["op"] in ("assert_metric", "assert_progress") for s in steps)):
            raise LabError("invalid_suite", "Use a prebuilt QA measurement workflow")
        path = project.apk(suite)
        name = args.suite
    artifact = read_apk(path, broker.config)
    if (artifact["instrumentation"] or not artifact["activity"]
            or (args.observe_apk and artifact["package"] != FLOWFRAME)
            or (not args.observe_apk and not artifact["package"].endswith((".lab", ".qa")))):
        raise LabError("owner_scope", "Expected an exact supported install or a standalone QA build")
    device = select(broker, args.device)
    abis = broker.platform.prop(device, "ro.product.cpu.abilist").split(",")
    if (artifact["min_sdk"] > device["api"] or (not args.observe_apk and suite["min_sdk"] > device["api"]) or (artifact["abis"] and not set(abis).intersection(artifact["abis"]))
            or ("native_arm64" in required and "arm64-v8a" not in abis)):
        raise LabError("incompatible", "App and phone SDK or CPU do not match")
    boot = broker.platform.boot_identity(device)
    plan = {"route": "supervised", "device": device["id"], "suite": name, "artifact": artifact,
            "steps": steps, "required": required, "seconds": args.seconds, "display": 0,
            "existing": bool(args.observe_apk), "timeout": 150 if args.observe_apk else min(suite["timeout"], 150)}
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
            "cleanup": "pending", "evidence": "partial"}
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
            if plan["existing"]:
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
                for step in plan["steps"]:
                    broker.step_locked(session, data, step)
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
