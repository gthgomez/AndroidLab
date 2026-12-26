"""Run only against the broker's disposable AVD. Do not print local evidence."""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from android_lab.broker import Broker
from android_lab.config import Config


def scoped_cleanup(report, packages, count):
    events = report["events"]
    expected = {report[key]["package"] for key in ("artifact", "test_artifact") if report.get(key)}
    installs = [e["package"] for e in events if e["event"] == "operation_finished"
                and e.get("operation") == "install"]
    removed = {p["package"] for p in packages if p["install_state"] == "removed"}
    return (not any(e["event"] == "discarding_emulator" for e in events)
            and len(installs) == len(expected) == len(packages) == count
            and set(installs) == expected == removed)


def main():
    lab = Broker(Config.load())
    root = ROOT / "fixtures"
    for suite in ("ui", "instrumentation", "negative"):
        # A cold SDK install or the preceding AVD boot can saturate a small runner.
        # Wait only for capacity, without changing admission limits or retrying mutations.
        deadline = time.monotonic() + 120
        while True:
            plan = lab.plan(lab.project(root).suite(suite))
            if plan["route"] == "managed_emulator":
                break
            print(suite, plan["route"], plan["host"], flush=True)
            if (not any("host RAM" in reason for reason in plan["reasons"])
                    or time.monotonic() >= deadline):
                raise SystemExit("No eligible disposable AVD")
            time.sleep(10)
        report = lab.start(root, suite, required_route="managed_emulator")
        negative = suite == "negative"
        error = report.get("error", {}).get("code")
        print(suite, report["execution"], report["functional"], report["safety"], report["cleanup"], error, flush=True)
        for event in report["events"]:
            if event["event"] in ("cleanup_failed", "discarding_emulator"):
                print(event["event"], event["reason"], flush=True)
        owned = lab.state.get(report["session"])["data"].get("packages", [])
        if (not scoped_cleanup(report, owned, 2 if suite == "instrumentation" else 1)
                or report["plan"]["route"] != "managed_emulator" or report["state"] != "closed"
                or report["cleanup"] != "complete" or report["safety"] != "isolated_emulator"
                or report["functional"] != ("failed" if negative else "passed")
                or report["execution"] != ("failed" if negative else "finished")
                or error != ("assertion_failed" if negative else None)):
            raise SystemExit("Unexpected fixture outcome")


if __name__ == "__main__":
    main()
