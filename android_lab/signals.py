"""Offline QA diagnostics. Treat waveform heuristics as clues, not speaker measurements."""
from __future__ import annotations

import array
import html
import json
import math
import struct
import sys
import wave

from .common import LabError, json_write

HEADER = struct.Struct("<7Q")


def signal(payload, rate, path):
    if len(payload) < HEADER.size or (len(payload) - HEADER.size) % 4:
        raise LabError("invalid_pcm", "Bad stereo payload")
    start, end, first, last, calls, burst, lost = HEADER.unpack_from(payload)
    if not 0 < start <= end or end - start > 30_000_000_000 or (calls and not start <= first <= last <= end):
        raise LabError("invalid_pcm", "Bad audio clock")
    samples = array.array("h")
    samples.frombytes(payload[HEADER.size:])
    if sys.byteorder == "big":
        samples.byteswap()
    with wave.open(str(path), "wb") as fp:
        fp.setparams((2, 2, rate, 0, "NONE", "uncompressed"))
        fp.writeframes(payload[HEADER.size:])
    frames = len(samples) // 2
    # Check both channels. Flag short spikes returning to the previous level,
    # without counting sustained pulse edges as isolated impulses.
    peak = power = quiet = longest = impulses = gaps = 0
    heard = False
    for i in range(0, len(samples), 2):
        amp = max(abs(samples[i]), abs(samples[i+1]))
        power += samples[i]**2 + samples[i+1]**2
        peak = max(amp, peak)
        if amp <= 8:
            quiet += 1
        else:
            if heard and quiet >= rate // 50:
                gaps += 1
                longest = max(longest, quiet)
            quiet = 0
            heard = True
        if 2 <= i < len(samples)-2 and amp >= 12000:
            for j in (i, i+1):
                if abs(samples[j]-samples[j-2]) > 12000 and abs(samples[j+2]-samples[j-2]) < 1000:
                    impulses += 1
                    break
    # Exact boundary locations can only be recovered for fixed-size calls
    # with no missing capture frames. Musical transients can be legitimate.
    seam = None
    if not lost and burst and calls > 1 and frames == burst * calls:
        jumps = (max(abs(samples[j]-samples[j-2]), abs(samples[j+1]-samples[j-1]))
                 for j in range(2*burst, len(samples), 2*burst))
        seam = round(sum(jumps)/(calls-1), 2)
    return {"rate": rate, "frames": frames, "start_us": start//1000, "end_us": end//1000,
            "boundary_mean_abs": seam,
            "first_us": first//1000, "last_us": last//1000, "calls": calls, "max_burst": burst,
            "capture_lost": lost, "peak": peak, "rms": round(math.sqrt(power/max(1, len(samples))), 2),
            "gaps": gaps, "longest_gap_ms": round(longest*1000/rate, 2), "impulses": impulses}


def diagnose(rows):
    flags = set()
    counters = ("frames", "posts", "callbacks", "trimmed", "missing", "dropped")
    if rows and all("stretched" in row for row in rows):
        counters += ("stretched",)
    delta = dict.fromkeys(counters, 0)
    start = None
    pairs = 0
    for a, b in zip(rows, rows[1:]):
        if not all(x.get("play") and not x.get("paused") for x in (a, b)):
            start = None
            continue
        if any(k not in a or k not in b for k in counters + ("epoch","stream","speed","mode")):
            flags.add("incomplete_counters")
            start = None
            continue
        if any(a[k] != b[k] for k in ("epoch", "stream", "speed", "mode")):
            start = None
            continue
        if any(b[k] < a[k] for k in counters) or b["t_us"] <= a["t_us"]:
            flags.add("counter_reset")
            start = None
            continue
        pairs += 1
        for k in counters:
            delta[k] += b[k]-a[k]
        if start is None:
            start = a
        if b["t_us"]-start["t_us"] >= 1500000:
            for k in ("frames", "posts", "callbacks"):
                if b[k] == start[k] and not (k == "callbacks" and b["mode"] == 3):
                    flags.add(k+"_stalled")
            start = b
    if not pairs:
        flags.add("insufficient_samples")
    if delta.get("stretched"):
        flags.add("stretched")
    for key in ("missing", "dropped", "trimmed"):
        if delta[key]:
            flags.add(key)
    return delta, flags


def analyze(directory, actions, trace, blobs):
    samples = trace["samples"]
    marks = trace["actions"]
    timeline = [{"t_us": r["t_us"], "metrics": r} for r in samples]
    recordings = []
    all_flags = set()
    for i, (command, mark) in enumerate(zip(actions, marks)):
        action = command["action"]
        event = {"index": i, "t_us": mark["start_us"], "end_us": mark["end_us"], "command": command}
        timeline.append(event)
        if action == "shot":
            event["image"] = f"{i}.png"
            (directory/event["image"]).write_bytes(blobs[event["image"]])
        if action == "record":
            streams = {}
            flags = set()
            for lane in ("in", "out", "mix"):
                name = f"{i}.{lane}"
                if name not in blobs:
                    continue
                stats = signal(blobs[name], 48000 if lane == "mix" else 32768, directory/(name+".wav"))
                streams[lane] = stats
                if stats["capture_lost"] or not stats["calls"] or not stats["frames"]:
                    flags.add(lane+"_capture_incomplete")
                if stats["peak"] <= 8:
                    flags.add(lane+"_silent")
                if stats["gaps"]:
                    flags.add(lane+"_gap")
                if stats["impulses"]:
                    flags.add(lane+"_possible_click")
            lo, hi = streams["out"]["start_us"], streams["out"]["end_us"]
            selected = [r for r in samples if lo <= r["t_us"] <= hi]
            delta, problems = diagnose(selected)
            if (not selected or selected[0]["t_us"]-lo > 600000 or hi-selected[-1]["t_us"] > 600000
                    or any(b["t_us"]-a["t_us"] > 750000 for a, b in zip(selected, selected[1:]))):
                problems.add("insufficient_samples")
            if any(not mark["start_us"] <= s["start_us"] <= s["end_us"] <= mark["end_us"]
                   for s in streams.values()):
                problems.add("unsynced_audio")
            if any(r.get("play") != 1 or r.get("paused") for r in selected):
                problems.add("unexpected_screen")
            if any(r.get("focus") == 0 for r in selected):
                problems.add("lost_focus")
            if len({r.get("output_hint") for r in selected}) > 1:
                problems.add("route_changed")
            if any(abs((s["end_us"] - s["start_us"])/1000 - command["ms"]) > 350
                   for s in streams.values()):
                problems.add("duration_mismatch")
            for lane, stats in streams.items():
                if stats["frames"] < command["ms"] * stats["rate"] * 0.9 / 1000:
                    problems.add(lane+"_short")
                if lane == "mix" and (abs(stats["start_us"]-lo) > 350000 or abs(stats["end_us"]-hi) > 350000):
                    problems.add("unsynced_audio")
            if abs(streams["in"]["start_us"] - lo) > 1000 or abs(streams["in"]["end_us"] - hi) > 1000:
                problems.add("unsynced_audio")
            modes = {(r.get("speed",-1), r.get("mode",-1)) for r in selected}
            speed, mode = next(iter(modes)) if len(modes) == 1 else (-1, -1)
            if min(speed, mode) < 0:
                problems.add("settings_uncertain")
            if len({(r.get("epoch"), r.get("stream")) for r in selected}) > 1:
                problems.add("stream_changed")
            flags.update(problems)
            all_flags.update(flags)
            event["audio"] = streams
            report = {"index": i, "speed": speed, "mode": mode, "delta": delta,
                      "route": {k: sorted({s[k] for s in selected if k in s}) for k in
                                ("output_hint", "media_volume", "mix_shared")},
                      "flags": sorted(flags), "audio": streams}
            recordings.append(report)
            event["findings"] = report["flags"]
    timeline.sort(key=lambda row: row["t_us"])
    result = {"trace": directory.name, "samples": len(samples), "flags": sorted(all_flags),
              "windows": recordings}
    json_write(directory/"timeline.json", timeline)
    json_write(directory/"analysis.json", result)
    json_write(directory/"actions.json", {"op": "exercise", "actions": actions})
    render(directory, timeline)
    return result


def render(directory, timeline):
    rows = []
    for e in timeline:
        ms = (e["t_us"]-timeline[0]["t_us"])/1000
        if "metrics" in e:
            m = e["metrics"]
            text = "  ".join(f"{k}={m[k]}" for k in ("play","paused","speed","mode","output_hint","mix_shared",
                             "media_volume","frames","posts",
                             "callbacks","queued","trimmed","missing","dropped","stretched") if k in m)
            body = html.escape(text)
        else:
            body = "<b>"+html.escape(json.dumps(e["command"]))+"</b>"
            if "image" in e:
                body += f'<br><img width="290" src="{e["image"]}" alt="App screenshot">'
            if "audio" in e:
                index = e["index"]
                body += "<p>"+html.escape(", ".join(e["findings"]))+"</p>"
                for lane, stats in e["audio"].items():
                    body += (f'<p>{lane} · {stats["frames"]} frames · peak {stats["peak"]} · '
                             f'RMS {stats["rms"]} · mean boundary step {stats["boundary_mean_abs"]}</p>')
                    body += f'<label>{lane} <audio controls preload="none" src="{index}.{lane}.wav"></audio></label>'
        rows.append(f'<tr><td>{ms:.1f} ms</td><td>{body}</td></tr>')
    (directory/"index.html").write_text(
        '<!doctype html><meta charset=utf-8><title>Android Lab timeline</title>'
        '<style>body{font:15px system-ui;margin:3vw;color:#dfebff;background:#101725}'
        'td{padding:8px;border-bottom:1px solid #354052}td:first-child{white-space:nowrap;vertical-align:top}'
        'b{color:#74ebc3}label{display:inline-grid;margin-right:1em}audio{height:34px}</style>'
        '<h1>Android Lab timeline</h1><p>Elapsed device time · mode 1 Sync · 2 Steady Music · 3 Mute</p>'
        '<table>'+''.join(rows)+'</table>', encoding="utf8")

def compare(before, after):
    """Pair windows by the entire recorded script, never just the suite label."""
    from pathlib import Path
    from .common import json_read
    def read(report):
        if report.get("cleanup") != "complete" or report.get("execution") != "finished":
            raise LabError("incomplete_run", "Compare two completed clean captures")
        record = json_read(Path(report["evidence_directory"]) / "replay.json")
        rows = [w for result in report.get("recordings", []) for w in result["windows"]]
        return record, rows
    a, old = read(before)
    b, new = read(after)
    if a["package"] != b["package"] or a["steps"] != b["steps"] or not old or len(old) != len(new):
        raise LabError("different_runs", "Run the same replay and record audio on both builds")
    pairs = []
    for x, y in zip(old, new):
        if (min(x["speed"], x["mode"]) < 0 or set(x["audio"]) != set(y["audio"])
                or any(x[k] != y[k] for k in ("index", "mode", "speed"))):
            raise LabError("different_runs", "Playback settings differ")
        def seam(w):
            return w["audio"]["out"].get("boundary_mean_abs")
        pairs.append({"mode": x["mode"], "speed": x["speed"], "before": x["flags"], "after": y["flags"],
                      "boundary_mean_abs": [seam(x), seam(y)],
                      "routes": [x.get("route"), y.get("route")],
                      "changes": {k: y["delta"][k]-x["delta"][k] for k in x["delta"] if k in y["delta"]}})
    return {"before": a["sha256"], "after": b["sha256"], "windows": pairs}
