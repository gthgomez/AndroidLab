import json
import tempfile
import unittest

from unittest.mock import Mock, patch

from android_lab.artifact import signer_digests
from android_lab.broker import Broker
from android_lab.cli import execute, parser
from android_lab.common import LabError
from android_lab.config import Config
from android_lab.device import DeviceSession
from android_lab.mcp import invoke
from android_lab.probes import decode, observe, validate
from android_lab.supervised import inspect_app, numeric_audio, supervise


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.b = Broker(Config.load(home.name))
        self.state = self.b.state
        self.data = {"route": "supervised", "planned_device": "phone", "plan": {"fingerprint": "one"}}

    def claim(self, ticket):
        return self.state.acquire(["physical:a"], 30, self.data, plan_id=ticket)[0]

    def test_single_use_revoke_expiry_and_binding(self):
        ticket = self.state.propose("phone", "other")
        with self.assertRaises(LabError):
            self.claim(ticket)
        ticket = self.state.propose("phone", "one")
        sid = self.claim(ticket)
        self.state.release(sid, True)
        with self.assertRaises(LabError):
            self.claim(ticket)
        ticket = self.state.propose("phone", "one")
        execute(self.b, parser().parse_args(["devices", "revoke", "phone"]))
        with self.assertRaises(LabError):
            self.claim(ticket)
        ticket = self.state.propose("phone", "one")
        with patch("android_lab.state.time.time", return_value=10**11), self.assertRaises(LabError):
            self.claim(ticket)
        active = self.claim(self.state.propose("phone", "one"))
        self.state.revoke("phone")
        self.assertTrue(self.state.cancelled(active))

    def test_fixture_route_is_checked_inside_admission(self):
        with patch.object(self.b, "project"), patch.object(self.b, "plan", return_value={"route": "personal"}), \
                patch.object(self.state, "acquire") as acquire, self.assertRaises(LabError) as refused:
            self.b.start(".", "ui", required_route="managed_emulator")
        self.assertEqual("route_changed", refused.exception.code)
        acquire.assert_not_called()

    def test_cancel_during_binding_or_placement_never_restarts_or_launches(self):
        data = self.data | {"artifact": {"package": "com.example.lab", "activity": ".Main"}}
        for restart, checks in ((False, [False, True]), (True, [False, True])):
            work = DeviceSession(Mock(), Mock(), "", data, None)
            with patch.object(work, "assert_bound"), patch.object(work, "placement"), \
                    patch.object(work, "cancelled", side_effect=checks), patch.object(work, "shell") as shell, \
                    self.assertRaises(LabError) as refused:
                work.launch(restart=restart)
            self.assertEqual("cancelled", refused.exception.code)
            shell.assert_not_called()

    def test_tag_is_stable_only_for_the_same_phone_and_omitted_from_reports(self):
        args = parser().parse_args(["supervise", "--device", "phone", "--observe-apk", "old.apk"])
        def propose(alias, identity):
            device = {"id": alias, "identity": {"device_identity": identity}}
            with patch("android_lab.supervised.supervised_plan",
                       return_value=({"fingerprint": alias}, device, "boot", None)), \
                    patch("android_lab.supervised.DeviceSession"):
                return supervise(self.b, args)["phone_tag"]
        tag = propose("first", "a" * 64)
        self.assertEqual(tag, propose("reconnected", "a" * 64))
        self.assertNotEqual(tag, propose("first", "b" * 64))

    def test_emulator_disposal_does_not_prove_scoped_cleanup(self):
        from scripts.test_runtime import scoped_cleanup
        report = {"artifact": {"package": "app"},
                  "events": [{"event": "operation_finished", "operation": "install", "package": "app"}]}
        owned = [{"package": "app", "install_state": "removed"}]
        self.assertTrue(scoped_cleanup(report, owned, 1))
        self.assertFalse(scoped_cleanup(report, owned, 2))
        self.assertFalse(scoped_cleanup(report, [], 1))
        report["events"].append({"event": "discarding_emulator"})
        self.assertFalse(scoped_cleanup(report, owned, 1))

    def test_no_mcp_owner_grant(self):
        with self.assertRaises(LabError):
            invoke(self.b, "lab_supervise", {})

    def test_old_and_sdk_ranged_signer_labels(self):
        a, b = "a" * 64, "b" * 64
        digest = " certificate SHA-256 digest: "
        stamp = "Source Stamp Signer" + digest + b
        old = "Signer #1" + digest + a
        lower = "Signer (minSdkVersion=28, maxSdkVersion=32)" + digest + b
        upper = "Signer (minSdkVersion=33 (dev release=true), maxSdkVersion=2147483647)" + digest + a
        self.assertEqual([a], signer_digests(old + "\n" + stamp))
        self.assertEqual([a, b], signer_digests(lower + "\n" + upper))
        for scheme in ("V1", "V2", "V3.0", "V3.1"):
            self.assertEqual([a], signer_digests(scheme + " Signer:" + digest + a))
        with self.assertRaises(LabError):
            signer_digests(old + "\nVunknown Signer:" + digest + b)
        for text in (stamp, old[:-1], old + "\nSigner (other)" + digest + b, old.replace("certificate", "public key")):
            with self.assertRaises(LabError):
                signer_digests(text)

    def test_reject_malformed_package_and_shared_uid(self):
        work = DeviceSession(Mock(), self.state, "", {"artifact": {"package": "com.test.lab"}}, None)
        work.shell = Mock(return_value="failure")
        with self.assertRaises(LabError):
            work.installed(work.package)
        work.shell = Mock(side_effect=["package:com.test.lab uid:10123", "package:com.test.lab\npackage:com.test"])
        with self.assertRaises(LabError):
            work.isolated_uid()

    def test_no_log_text_or_foreign_keys(self):
        raw = "ignored title\nfoo\n" + "gameplay completed=88 secret=19 path=bogus queuedFrames=345"
        self.assertEqual([{"completed": 88, "queuedFrames": 345}], numeric_audio(raw))
        self.assertEqual([{"stepP99us": 15550, "stretchFrames": 500, "hintActive": 1}],
                         numeric_audio("gameplay completed=not_numeric stepP99us=15550 "
                                       "stretchFrames=500 hintActive=1 unknown7=99"))
        work = Mock(spec=DeviceSession, package="other", assert_bound=Mock())
        with self.assertRaises(LabError):
            inspect_app(work, False)
        work.shell.assert_not_called()

    def test_refuse_replacement_before_read(self):
        work = Mock(package="com.example.lab", display=0, data={"probe_run":"a", "route":"supervised",
                                                              "artifact":{}})
        work.cancelled.return_value = False
        work.installed_bytes_match.return_value = False
        with self.assertRaises(LabError):
            observe(work, {"op":"probe"}, lambda: None)
        work.shell.assert_not_called()

    def test_does_not_own_observed_package(self):
        args = parser().parse_args(["supervise", "--device", "phone", "--observe-apk", "old.apk"])
        plan = {"fingerprint":"one", "existing":True, "artifact":{"package":"com.gba.emulator.shell.debug"},
                "suite":"observe", "required":[], "timeout":60}
        device = {"resources":["physical:a"], "id":"phone", "identity":{"device_identity":"a"}}
        with patch("android_lab.supervised.supervised_plan", return_value=(plan,device,"boot",None)), \
                patch("android_lab.supervised.DeviceSession") as cls:
            args.confirm = supervise(self.b, args)["plan_id"]
            cls.return_value.installed_bytes_match.return_value = False
            report = supervise(self.b, args)
            self.assertNotIn("phone_tag", report["plan"])
            self.assertEqual(report["error"]["code"], "owner_scope")
            self.assertEqual(report["cleanup"], "complete")
            self.assertNotIn("packages", self.state.get(report["session"])["data"])
            cls.return_value.launch.assert_not_called()

    def test_schema_and_isolation(self):
        row = {"run":"a", "display":3, "seq":1, "metrics":{"frames":30}}
        self.assertIsNone(decode(json.dumps(row), "b", 3))
        with self.assertRaises(LabError):
            decode(json.dumps(row), "a", 0)
        for fake in [{"uri":"data"}, {"bad key":3}, {"bool":True}, {"n":float("nan")}, {"n":2**60}]:
            with self.assertRaises(LabError):
                decode(json.dumps(row | {"metrics":fake}), "a", 3)
        for bad in [{"op":"probe", "path":"other"}, {"op":"assert_metric","name":"x","min":False},
                    {"op":"assert_progress","names":[]}, {"op":"assert_metric","name":"x","max":0,"timeout":70}]:
            with self.assertRaises(LabError):
                validate(bad)

    @patch("android_lab.probes.time.sleep")
    def test_progress_requires_two_distinct_fresh_samples(self, sleep):
        work = Mock(package="com.test.lab", display=0,
                    data={"route":"managed_emulator","probe_run":"a","probe_launch":1})
        work.cancelled.return_value = False
        work.shell.side_effect = [(0,json.dumps({"run":"a","seq":s,"display":0,"metrics":{"frames":f,"posts":p}}))
                                  for s,f,p in [(1,1,1),(1,2,2),(2,3,1),(3,4,2)]]
        step = {"op":"assert_progress","names":["frames","posts"]}
        self.assertEqual(3, observe(work,step,lambda:None)["seq"])
        self.assertEqual(3, work.state.event.call_count)
