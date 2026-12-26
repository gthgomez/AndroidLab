"""Numeric observations from an opt-in QA package. No logcat, file selector or shell API."""
from __future__ import annotations

import json
import re
import time

from .common import LabError

NAME = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")
MAX_BYTES = 4096
MAX_INT = 2**53 - 1
PROBE = "files/android-lab.json"


def number(n):
    return type(n) is int and -MAX_INT <= n <= MAX_INT


def validate(step):
    allowed = {"op"}
    if step["op"] == "assert_metric":
        allowed.update(("name", "min", "max", "timeout"))
        key = step.get("name")
        lower, upper = step.get("min", -MAX_INT), step.get("max", MAX_INT)
        delay = step.get("timeout", 10)
        if (not isinstance(key, str) or not NAME.fullmatch(key)
                or not {"min", "max"}.intersection(step)
                or not number(lower) or not number(upper) or lower > upper
                or not number(delay) or not 1 <= delay <= 60):
            raise LabError("invalid_metric", "Use an integer range and a timeout of 1 to 60 seconds")
    if step["op"] == "assert_progress":
        allowed.update(("names", "timeout"))
        names, delay = step.get("names"), step.get("timeout", 10)
        if (not isinstance(names, list) or not 1 <= len(names) <= 8
                or not all(isinstance(k, str) and NAME.fullmatch(k) for k in names)
                or not number(delay) or not 1 <= delay <= 60):
            raise LabError("invalid_metric", "Use one to eight counter names and a bounded timeout")
    if set(step) - allowed:
        raise LabError("invalid_metric", "Unsupported probe option")


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError()
    return dict(pairs)


def decode(raw, nonce, display):
    try:
        if len(raw.encode()) > MAX_BYTES:
            raise ValueError()
        doc = json.loads(raw, object_pairs_hook=unique)
        if (not isinstance(doc, dict) or set(doc) != {"run", "display", "seq", "metrics"}
                or not number(doc["display"]) or not number(doc["seq"]) or doc["seq"] < 1):
            raise ValueError()
        if doc["run"] != nonce:
            return None  # Atomic snapshot from before a relaunch.
        if doc["display"] != display:
            raise LabError("wrong_display", "QA probe reported a different display", uncertain=True)
        values = doc["metrics"]
        if (not isinstance(values, dict) or not 1 <= len(values) <= 48
                or not all(NAME.fullmatch(k) and number(v) for k, v in values.items())):
            raise ValueError()
        return {"seq": doc["seq"], "metrics": values}
    except (ValueError, RecursionError):
        raise LabError("invalid_probe", "Invalid or oversized QA snapshot") from None


def observe(work, step, authorize):
    validate(step)
    if not work.package.endswith((".qa", ".lab", ".connectionqa")) or not work.data.get("probe_run"):
        raise LabError("probe_denied", "Use a separate, probe-enabled QA app")
    key = step.get("name")
    deadline = time.monotonic() + step.get("timeout", 10)
    last = baseline = None
    while time.monotonic() < deadline:
        if work.cancelled():
            raise LabError("cancelled", "Observation cancelled")
        authorize()
        work.placement()
        if work.cancelled():
            raise LabError("cancelled", "Observation cancelled")
        if work.data["route"] in ("personal", "supervised", "exclusive"):
            if not work.installed_bytes_match(work.data["artifact"]):
                raise LabError("artifact_changed", "Probe identity changed", uncertain=True)
            uid = work.isolated_uid()
            work.check_owner()
        code, raw = work.shell("run-as", work.package, "head", "-c", str(MAX_BYTES + 1), PROBE,
                               timeout=5, check=False)
        if code and "No such file" not in raw:
            raise LabError("probe_denied", "QA app did not expose the numeric probe")
        result = None if code else decode(raw, work.data["probe_run"], work.display)
        if result and result["seq"] > work.data.get("probe_seq", 0):
            work.placement()
            if work.data["route"] in ("personal", "supervised", "exclusive"):
                if not work.installed_bytes_match(work.data["artifact"]) or uid != work.isolated_uid():
                    raise LabError("artifact_changed", "Probe identity changed", uncertain=True)
            authorize()
            if work.cancelled():
                raise LabError("cancelled", "Observation cancelled")
            work.data["probe_seq"] = result["seq"]
            work.save()
            work.state.event(work.session, "probe", display=work.display,
                             launch=work.data["probe_launch"], **result)
            if step["op"] == "assert_progress":
                values = result["metrics"]
                names = step["names"]
                if all(name in values for name in names):
                    if baseline is None:
                        baseline = values
                    elif all(values[name] > baseline[name] for name in names):
                        return result | {"assertion": True}
            elif key is None:
                return result
            last = result["metrics"].get(key)
            if last is not None and step.get("min", -MAX_INT) <= last <= step.get("max", MAX_INT):
                return result | {"assertion": True}
        time.sleep(0.4)
    if baseline is not None:
        raise LabError("assertion_failed", "Counters did not all advance")
    if key is not None and last is not None:
        raise LabError("assertion_failed", f"{key} outside requested range (last {last})")
    raise LabError("probe_unavailable", "No fresh observation containing the requested measurement")
