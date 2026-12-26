"""Protocol and evidence tests using only generated integer samples."""
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import wave
import zipfile
import struct

from android_lab.common import LabError, json_write
from android_lab.exercise import exercise, needs_mix, parse, require_signal, validate
from android_lab.signals import HEADER, signal, analyze, diagnose, compare

RECORD = {"action": "record", "ms": 2000}
MARK = {"index": 0, "start_us": 1000000, "end_us": 3100000}


def batch(*items):
    return {"op": "exercise", "actions": list(items)}


def sample(t=1000000, **kw):
    return dict(dict(play=1, paused=0, epoch=1, stream=2, speed=1, mode=1, frames=7, posts=3,
                     callbacks=10, trimmed=0, missing=0, dropped=0, t_us=t), **kw)


def trace():
    return dict(run="aaa", id="fff", display=0, actions=[MARK],
                samples=[sample(), sample(2600000, frames=80, posts=40, callbacks=320)])


def packed(t, **files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("trace.json", json.dumps(t))
        for k, v in files.items():
            z.writestr(k, v)
    return output.getvalue()


def pcm(data, calls=1, loss=0):
    start, end = 1000000000, 3000000000
    return HEADER.pack(start, end, start+1, end-1, calls, len(data)//4//calls, loss) + data


class ExerciseTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_console_and_subcommands_preserve_piped_input(self):
        from contextlib import redirect_stdout
        from unittest.mock import patch, Mock
        import subprocess
        from android_lab import common, supervised
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=b"", stderr=b"")) as child:
            common.run(["fixture"])
            self.assertEqual(child.call_args.kwargs["stdin"], subprocess.DEVNULL)
        stream = io.StringIO('\ufeff{"action":"pause"}\n{"op":"probe"}\nclose\n')
        work = Mock(directory=self.dir, session="session")
        work.cancelled.return_value = False
        broker = Mock()
        broker.step_locked.return_value = {}
        with patch("sys.stdin", stream), redirect_stdout(io.StringIO()):
            supervised.console(broker, work, {"steps": []})
        self.assertEqual(broker.step_locked.call_count, 2)
        self.assertEqual(json.loads((self.dir/"replay.json").read_text())["steps"],
                         [batch({"action": "pause"}), {"op": "probe"}])

    def test_actions(self):
        validate(batch({"action": "tap", "x": 0, "y": 10000, "ms": 60},
                       {"action": "swipe", "x": 0, "y": 1, "x2": 75, "y2": 65, "ms": 600},
                       {"action": "button", "mask": 3, "ms": 200},
                       {"action": "configure", "speed": 3, "mode": 2}, RECORD))
        self.assertTrue(needs_mix([RECORD | {"mix": 1}]))
        self.assertTrue(needs_mix([{"action": "authorize_mix"}]))
        self.assertFalse(needs_mix([RECORD]))
        validate(batch({"action": "authorize_mix", "shared": 1}, RECORD | {"mix": 1, "require_signal": 1}))
        bad = {"windows": [{"index": 0, "flags": ["mix_silent"]}]}
        require_signal(bad, [RECORD])
        with self.assertRaisesRegex(LabError, "signal"):
            require_signal(bad, [RECORD | {"require_signal": 1}])

    def test_reject_bad_commands(self):
        for actions in ([], [None], [{"action": []}], [{"action": "shell"}],
                        [RECORD | {"mix": 1}], [RECORD | {"path": "a"}], [RECORD | {"mix": True}],
                        [RECORD | {"ms": 500.0}], [RECORD | {"ms": 499}],
                        [{"action": "button", "mask": -1, "ms": 10}],
                        [{"action": "tap", "x": True, "y": 1, "ms": 10}],
                        [{"action": "wait", "ms": 30000}]*3, [{"action": "play"}]*49,
                        [RECORD]*13, [{"action": "shot"}]*7,
                        [RECORD, {"action": "authorize_mix"}]):
            with self.subTest(actions=actions), self.assertRaises(LabError):
                validate(batch(*actions))

    def test_personal_or_existing_or_unapproved_mix(self):
        for package, route, action in (("example.lab", "personal", RECORD),
                                       ("example.debug", "supervised", RECORD),
                                       ("example.lab", "supervised", {"action": "authorize_mix"})):
            work = SimpleNamespace(package=package, data={"route": route, "probe_run": "test"})
            with self.assertRaisesRegex(LabError, "opted-in"):
                exercise(work, batch(action), self.fail)

    def test_validation_binds_trace_to_request(self):
        files = {"0.in": b"x", "0.out": b"y"}
        p = packed(trace(), **files)
        self.assertEqual(parse(p, "aaa", 0, "fff", [RECORD]), (trace(), files))
        for bad in (b"invalid", packed(trace()), packed(trace(), **files, extra="unexpected"),
                    packed(trace() | {"run": "old"}, **files),
                    packed(trace() | {"id": "old"}, **files),
                    packed(trace() | {"display": True}, **files),
                    packed(trace() | {"actions": [MARK | {"end_us": 0}]}, **files),
                    packed(trace() | {"samples": [sample(title="no")]}, **files),
                    packed(trace() | {"samples": [sample(), sample()]}, **files)):
            with self.assertRaises(LabError):
                parse(bad, "aaa", 0, "fff", [RECORD])
        with self.assertRaises(LabError):
            parse(p, "aaa", 0, "fff", [RECORD | {"mix": 1}])

    def test_boundary_stats_stereo_and_capture_loss(self):
        raw = struct.pack("<hhhhhhhh", 0, 7000, 0, 7000, 0, -7000, 0, -7000)
        self.assertEqual(signal(pcm(raw, 2), 32768, self.dir/"x.wav")["boundary_mean_abs"], 14000)
        self.assertIsNone(signal(pcm(raw, 2, 1), 32768, self.dir/"y.wav")["boundary_mean_abs"])
        for invalid in (b"", pcm(b"a"), HEADER.pack(8, 7, 8, 7, 1, 1, 0)):
            with self.assertRaises(LabError):
                signal(invalid, 48000, self.dir/"bad.wav")

    def test_low_queue_compensation_is_distinct_from_underruns(self):
        delta, flags = diagnose([sample(stretched=80), sample(1400000, stretched=230)])
        self.assertEqual((delta["stretched"], delta["missing"]), (150, 0))
        self.assertEqual(flags, {"stretched"})

    def test_gaps_clicks_silence_and_freeze(self):
        spike = struct.pack("<hh", 0, 24000)
        src = b"\0"*4 + spike + b"\0"*4096 + spike
        s = signal(pcm(src), 32768, self.dir/"s.wav")
        self.assertEqual((s["impulses"], s["gaps"]), (1, 1))
        _, issues = diagnose([sample(), sample(2600000, missing=3, trimmed=100)])
        self.assertEqual(issues, {"frames_stalled", "posts_stalled", "callbacks_stalled", "missing", "trimmed"})
        for changed in ({"epoch": 2}, {"stream": 3}, {"speed": 2}, {"paused": 1}, {"play": 0}):
            delta, issues = diagnose([sample(), sample(2600000, **changed, missing=3)])
            self.assertEqual(delta["missing"], 0)
            self.assertEqual(issues, {"insufficient_samples"})

    def test_timeline_has_all_layers_and_screen(self):
        data = pcm(b"\0" * 4000)
        doc = trace()
        doc["samples"][0].update(play=0)
        result = analyze(self.dir, [RECORD | {"mix": 1}], doc,
                         {"0.in": data, "0.out": data, "0.mix": data})
        for flag in ("out_silent", "in_silent", "mix_silent", "unexpected_screen", "out_short"):
            self.assertIn(flag, result["flags"])
        with wave.open(str(self.dir/"0.mix.wav")) as wav:
            self.assertEqual(wav.getparams()[:4], (2, 2, 48000, 1000))
        self.assertIn("0.out.wav", (self.dir/"index.html").read_text(encoding="utf8"))
        self.assertEqual(len(json.loads((self.dir/"timeline.json").read_text())), 3)

    def test_recording_must_belong_to_its_own_action(self):
        data = pcm(bytes(4000))
        doc = trace()
        doc["actions"] = [dict(index=0, start_us=4000000, end_us=6100000)]
        result = analyze(self.dir, [RECORD], doc, {"0.in": data, "0.out": data})
        self.assertIn("unsynced_audio", result["flags"])
        self.assertIn("insufficient_samples", result["flags"])

    def test_compare_only_equivalent_runs(self):
        win = dict(index=0, mode=1, speed=2, flags=[], delta={"trimmed": 44}, audio={"out": {}})
        row = dict(cleanup="complete", execution="finished", recordings=[{"windows": [win]}])
        a = row | {"evidence_directory": str(self.dir/"a")}
        b = row | {"evidence_directory": str(self.dir/"b")}
        record = dict(package="example.lab", sha256="a", steps=[batch(RECORD)])
        json_write(self.dir/"a"/"replay.json", record)
        json_write(self.dir/"b"/"replay.json", record | {"sha256": "b"})
        self.assertEqual(compare(a, b)["windows"][0]["changes"], {"trimmed": 0})
        with self.assertRaises(LabError):
            compare(a, b | {"cleanup": "pending"})
        json_write(self.dir/"b"/"replay.json", record | {"steps": []})
        with self.assertRaises(LabError):
            compare(a, b)
