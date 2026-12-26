"""Bounded, opt-in in-app automation. Never inject events into Android's global input queue."""
from __future__ import annotations

import base64
import io
import json
import secrets
import time
import zipfile
import zlib

from .common import LabError, json_write
from .probes import NAME, decode, number, unique
from .signals import analyze

# Each argument is a bounded integer. No shell fragments, paths or arbitrary text.
POINT = (0, 10000)
TOUCH = {"x": POINT, "y": POINT, "ms": (10, 3000)}
SCHEMA = {
    "play": {}, "pause": {}, "resume": {}, "shot": {}, "authorize_mix": {},
    "wait": {"ms": (10, 30000)}, "configure": {"speed": (1, 4), "mode": (1, 2)},
    "button": {"mask": (1, 1023), "ms": (10, 3000)},
    "tap": TOUCH, "swipe": {**TOUCH, "x2": POINT, "y2": POINT},
    "record": {"ms": (500, 10000)},
}
LIMIT = 32 * 1024 * 1024


def validate(step):
    if not isinstance(step, dict) or set(step) != {"op", "actions"} or step["op"] != "exercise":
        raise LabError("invalid_exercise", "Expected a list of in-app actions")
    actions = step["actions"]
    if not isinstance(actions, list) or not 1 <= len(actions) <= 48:
        raise LabError("invalid_exercise", "Use 1 to 48 typed actions")
    duration = recording = shots = 0
    for i, action in enumerate(actions):
        key = action.get("action") if isinstance(action, dict) else None
        if not isinstance(key, str) or key not in SCHEMA:
            raise LabError("invalid_exercise", "Unknown application action")
        fields = SCHEMA[key]
        if key == "authorize_mix" and "shared" in action:
            fields = {"shared": (1, 1)}
        if key == "record":
            fields = {**fields, **{k: (1, 1) for k in ("mix", "require_signal") if k in action}}
        if (set(action) != set(fields) | {"action"}
                or any(not number(action[k]) or not lo <= action[k] <= hi for k, (lo, hi) in fields.items())):
            raise LabError("invalid_exercise", f"Invalid fields for {key}")
        if key == "authorize_mix" and i != 0:
            raise LabError("invalid_exercise", "Android playback consent must come first")
        if key == "record":
            if action.get("mix") and actions[0]["action"] != "authorize_mix":
                raise LabError("invalid_exercise", "Request mix permission in the same batch")
            recording += action["ms"]
        duration += action.get("ms", 0)
        shots += key == "shot"
    if duration + 45000 * (actions[0]["action"] == "authorize_mix") > 75000 or recording > 24000 or shots > 6:
        raise LabError("invalid_exercise", "Exceeds 75 s, 24 s recording or six screenshots")


def needs_mix(actions):
    return any(a["action"] == "authorize_mix" or a.get("mix") for a in actions)


def parse(raw, run, display, ticket, actions):
    """No extractall. Bound both archive size and expanded data, reject extra files."""
    names = {"trace.json"}
    for i, a in enumerate(actions):
        if a["action"] == "record":
            names.update((f"{i}.in", f"{i}.out"))
            if a.get("mix"):
                names.add(f"{i}.mix")
        if a["action"] == "shot":
            names.add(f"{i}.png")
    try:
        if len(raw) > LIMIT:
            raise ValueError()
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            items = archive.infolist()
            if (set(archive.namelist()) != names or len(items) != len(names)
                    or sum(item.file_size for item in items) > LIMIT
                    or archive.getinfo("trace.json").file_size > 512000
                    or any(it.compress_type not in (0, 8) or it.flag_bits & 1 for it in items)):
                raise ValueError()
            blobs = {name: archive.read(name) for name in names}
        trace = json.loads(blobs.pop("trace.json"), object_pairs_hook=unique)
        if (set(trace) != {"run", "id", "display", "actions", "samples"}
                or trace["run"] != run or trace["id"] != ticket or trace["display"] != display
                or not number(trace["display"]) or len(trace["actions"]) != len(actions)
                or not isinstance(trace["samples"], list) or len(trace["samples"]) > 600):
            raise ValueError()
        end = 0
        for i, mark in enumerate(trace["actions"]):
            if (set(mark) != {"index", "start_us", "end_us"} or not all(map(number, mark.values()))
                    or mark["index"] != i or not end <= mark["start_us"] <= mark["end_us"]):
                raise ValueError()
            end = mark["end_us"]
        previous = 0
        for row in trace["samples"]:
            if (not isinstance(row, dict) or not 1 <= len(row) <= 48 or not all(
                    NAME.fullmatch(k) and number(v) for k, v in row.items()) or row["t_us"] <= previous):
                raise ValueError()
            previous = row["t_us"]
        for name, data in blobs.items():
            if name.endswith(".png") and (len(data) < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n")
                    or any(not 0 < int.from_bytes(data[k:k+4], "big") <= 1080 for k in (16, 20))):
                raise ValueError()
        return trace, blobs
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, zipfile.BadZipFile, RuntimeError, zlib.error, EOFError):
        raise LabError("invalid_evidence", "Missing, mismatched or malformed app evidence") from None


def exercise(work, step, authorize):
    validate(step)
    actions = step["actions"]
    run = work.data.get("probe_run")
    if (not run or not work.package.endswith((".lab", ".qa"))
            or work.data["route"] not in ("managed_emulator", "emulator", "supervised")
            or (needs_mix(actions) and not work.data.get("plan", {}).get("allow_mix"))):
        raise LabError("exercise_denied", "Use an opted-in standalone QA app. Mix needs local approval.")
    def guard():
        if work.cancelled():
            raise LabError("cancelled", "Session stopped")
        authorize()
        work.placement()
        if work.cancelled() or not work.installed_bytes_match(work.data["artifact"]):
            raise LabError("artifact_changed", "Session or APK changed")
        return work.isolated_uid()

    uid = guard()
    ticket = secrets.token_hex(8)
    request = {"run": run, "display": work.display, "id": ticket, "actions": actions}
    body = base64.b64encode(json.dumps(request, separators=(",", ":")).encode()).decode()
    def local(*args, **opts):
        if work.cancelled():
            raise LabError("cancelled", "Session stopped")
        return work.shell("run-as", work.package, *args, **opts)
    if len(body) > 10000:
        raise LabError("invalid_exercise", "Message too large")
    local("sh", "-c", "touch files/lab-heartbeat && echo " + body +
          " | base64 -d > files/lab-tmp && mv files/lab-tmp files/lab-request")
    deadline = time.monotonic() + 110
    last = work.data.get("probe_seq", 0)
    while True:
        if time.monotonic() >= deadline:
            raise LabError("exercise_timeout", "App did not acknowledge in time", uncertain=True)
        if work.data["route"] == "supervised":
            work.check_owner()
        else:
            work.check_transport()
        # Keep a short lease on the app worker. Only the app can dispatch gestures.
        if uid != work.isolated_uid():
            raise LabError("owner_scope", "App identity changed", uncertain=True)
        raw = local("sh", "-c", "touch files/lab-heartbeat && if test -f files/lab-reply; then head -c 1024 files/lab-reply; fi")
        if raw.strip():
            try:
                reply = json.loads(raw, object_pairs_hook=unique)
                if not isinstance(reply, dict):
                    raise ValueError()
            except (ValueError, RecursionError):
                raise LabError("invalid_evidence", "Malformed app reply") from None
            if reply.get("id") == ticket:
                if (reply.get("run") != run or not number(reply.get("display"))
                        or reply["display"] != work.display):
                    raise LabError("invalid_evidence", "Reply belongs to a different launch")
                if "failed" in reply:
                    index = reply["failed"]
                    reason = reply.get("reason")
                    if reason not in ("IllegalStateException", "IllegalArgumentException", "SecurityException",
                                      "UnsupportedOperationException", "IOException", "TimeoutCancellationException",
                                      "MixConsentDenied", "ProjectionUnavailable"):
                        reason = "timeout or failed precondition"
                    index = index if number(index) and 0 <= index < len(actions) else -1
                    action = actions[index]["action"] if index >= 0 else "unknown"
                    raise LabError("action_failed", f"Action {index} ({action}) failed ({reason})")
                break
        code, sample = local("head", "-c", "4097", "files/android-lab.json", check=False)
        if not code:
            value = decode(sample, run, work.display)
            if value and value["seq"] > last:
                last = work.data["probe_seq"] = value["seq"]
                work.state.event(work.session, "live", **value)
                if work.data.get("live"):
                    import sys
                    print(json.dumps({"live": value["metrics"]}), file=sys.stderr, flush=True)
        time.sleep(0.35)
    size = reply.get("bytes")
    if not number(size) or not 0 < size <= LIMIT or guard() != uid:
        raise LabError("invalid_evidence", "Evidence size or owner changed")
    raw = work.adb("exec-out", "run-as", work.package, "head", "-c", str(size + 1),
                   "files/lab-result.zip", binary=True, timeout=30)
    if len(raw) != size or guard() != uid or work.cancelled():
        raise LabError("invalid_evidence", "Evidence transfer interrupted")
    trace, blobs = parse(raw, run, work.display, ticket, actions)
    index = work.data.get("trace_count", 0) + 1
    directory = work.directory / f"trace-{index}"
    directory.mkdir()
    result = analyze(directory, actions, trace, blobs)
    work.data["trace_count"] = index
    work.data.setdefault("recordings", []).append(result)
    work.save()
    work.state.event(work.session, "timeline", **result)
    require_signal(result, actions)
    return result


def require_signal(result, actions):
    # Intentional guest silence and mode-specific trimming are valid in general.
    # Suites with a known signal can explicitly fail on insufficient evidence.
    for window in result["windows"]:
        if not actions[window["index"]].get("require_signal"):
            continue
        if any(flag.endswith(("_silent", "_stalled", "_capture_incomplete", "_short"))
               or flag in ("unexpected_screen", "insufficient_samples", "settings_uncertain",
                           "incomplete_counters", "duration_mismatch", "unsynced_audio")
               for flag in window["flags"]):
            raise LabError("assertion_failed", "Expected continuous playback and a measured signal on every layer")
