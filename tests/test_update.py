from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from pathlib import Path

from android_lab.cli import parser
from android_lab.common import LabError, digest
from android_lab.supervised import check_update, update_player, supervised_plan, reconcile_update, idle_player, FLOWFRAME


class UpgradeTest(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)/"candidate.apk"
        self.path.write_bytes(b"fixture")
        self.old = dict(package=FLOWFRAME, activity=".Main", instrumentation=[], permissions=[],
                        signers=["original"], sha256="old")
        self.new = self.old | {"sha256": digest(self.path)}
        self.work = Mock(data={})
        self.work.shell.side_effect = self.stopped
        self.work.adb.return_value = (0, "Success\n")
        self.work.isolated_uid.return_value = "10151"
        self.work.cancelled.return_value = False

    @staticmethod
    def stopped(*args, **kwargs):
        return (1, "") if args[0] == "pidof" else (0, "20 (NONEXISTENT)")

    def test_idle_requires_consistent_process_and_uid_state(self):
        for pid, state, expected in [
            ((1, ""), (0, "20 (NONEXISTENT)"), True),
            ((0, "2124"), (0, "16 (CACHED_ACTIVITY)"), True),
            ((0, "2124"), (0, "19 (CACHED_EMPTY)"), True),
            ((0, "2124"), (0, "2 (TOP)"), False),
            ((0, "2124"), (0, "10 (SERVICE)"), False),
            ((0, "2124"), (0, "16 (UNKNOWN)"), False),
            ((0, "12 34"), (0, "16 (CACHED_ACTIVITY)"), False),
            ((0, "2124"), (1, "16 (CACHED_ACTIVITY)"), False),
            ((1, ""), (0, "16 (CACHED_ACTIVITY)"), False),
            ((0, "2124"), (0, "20 (NONEXISTENT)"), False),
            ((1, "bad pid"), (0, "20 (NONEXISTENT)"), False),
        ]:
            self.work.shell.side_effect = [pid, state]
            self.assertEqual(idle_player(self.work, "10151"), expected)

    def test_resumed_after_first_cached_check(self):
        self.work.shell.side_effect = [(0, "21"), (0, "16 (CACHED_ACTIVITY)"), (0, "21"), (0, "2 (TOP)")]
        with self.assertRaises(LabError):
            self.apply()
        self.work.adb.assert_not_called()

    def apply(self):
        update_player(self.work, self.old, self.new, self.path)

    def test_update_is_separate(self):
        for switches in (["--update-apk", "new"], ["--from-apk", "old", "--project", "."],
                         ["--update-apk", "new", "--from-apk", "old", "--launch"]):
            args = parser().parse_args(["supervise", "--device", "phone", *switches])
            with self.assertRaises(LabError):
                supervised_plan(Mock(), args)

    def test_incompatible_replacements(self):
        for change in ({"signers": ["foreign"]}, {"permissions": ["new"]}, {"signers": []},
                       {"activity": ".Other"}, {"package": "com.example.lab"}, {"instrumentation": [{}]},
                       {"sha256": "old"}):
            with self.subTest(change=change), self.assertRaises(LabError):
                check_update(self.old, self.new | change)

    def test_busy_or_changed_source_never_mutates(self):
        self.work.shell.side_effect = [(0, "2124"), (0, "2 (TOP)")]
        with self.assertRaises(LabError):
            self.apply()
        self.work.shell.side_effect = self.stopped
        self.work.installed_bytes_match.return_value = False
        with self.assertRaises(LabError):
            self.apply()
        self.work.installed_bytes_match.return_value = True
        self.work.cancelled.return_value = True
        with self.assertRaises(LabError):
            self.apply()
        self.work.cancelled.return_value = False
        self.path.write_bytes(b"changed")
        with self.assertRaises(LabError):
            self.apply()
        self.work.adb.assert_not_called()

    def test_revoked_during_persistent_intent_record(self):
        def revoke(session, event):
            if event == "update_started":
                self.work.cancelled.return_value = True
        self.work.state.event.side_effect = revoke
        with self.assertRaisesRegex(LabError, "cancelled"):
            self.apply()
        self.work.adb.assert_not_called()
        self.assertEqual(self.work.data["update_state"], "not_dispatched")

    def test_reconcile_never_reinstalls_or_uninstalls(self):
        self.work.data.update(artifact=self.new, plan={"previous_artifact": self.old}, update_uid="10151")
        for matches, expected in (([False, False], "pending"), ([False, True], "original_present"),
                                  ([True], "verified")):
            self.work.data["update_state"] = "pending"
            self.work.installed_bytes_match.side_effect = matches
            if expected == "pending":
                with self.assertRaises(LabError):
                    reconcile_update(self.work)
            else:
                reconcile_update(self.work)
            self.assertEqual(self.work.data["update_state"], expected)
        self.work.isolated_uid.return_value = "10152"
        with self.assertRaises(LabError):
            reconcile_update(self.work)
        self.work.adb.assert_not_called()
        self.work.cleanup.assert_not_called()

    def test_interruption_requires_identity_recheck(self):
        for err in (KeyboardInterrupt(), OSError(), LabError("lost", "disconnected")):
            self.work.adb.side_effect = err
            with self.assertRaises(LabError) as failure:
                self.apply()
            self.assertTrue(failure.exception.uncertain)
            self.assertEqual(self.work.data["update_state"], "pending")

    def test_replacement_is_verified_and_never_owned(self):
        self.apply()
        self.work.adb.assert_called_once_with("install", "-r", "--user", "0", "--no-streaming",
                                              self.path, timeout=75, check=False)
        self.work.installed_bytes_match.assert_called_with(self.new)
        self.assertEqual(self.work.data['update_state'], 'verified')
        self.work.isolated_uid.side_effect = ["10151", "10151", "10152"]
        with self.assertRaises(LabError):
            self.apply()
        self.work.install.assert_not_called()
        self.work.cleanup.assert_not_called()
