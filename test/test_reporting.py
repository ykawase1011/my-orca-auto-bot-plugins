import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPORT = Path(__file__).resolve().parents[1] / "slack-reporting" / "report.py"
SPEC = importlib.util.spec_from_file_location("report", REPORT)
report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report)
CHANNEL = "slack:TFIXTURE:CFIXTURE"
APP = "Fixture Bot"


class Slack:
    def __init__(self):
        self.messages = {}
        self.visible = True
        self.member = True
        self.post_error = None
        self.calls = []

    def __call__(self, verb, target, *args, text=None):
        self.calls.append((verb, target))
        if verb == "check":
            return {"access": {"member": self.member, "canRead": True, "canPost": True}}
        if verb == "post":
            stamp = f"100.{len(self.calls):06}"
            ref = f"{target}:{stamp}"
            self.messages.setdefault(target, []).append(
                {"text": text, "app": True, "author": APP, "ref": ref}
            )
            if self.post_error:
                raise self.post_error
            return {"queued": True, "target": {"ref": f"{target}:pending"}}
        if verb == "read":
            return {"messages": self.messages.get(target, []) if self.visible else []}
        raise AssertionError(verb)


class ReportingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.settings = {"channel": CHANNEL, "app_author": APP, "state_dir": self.directory / "state"}
        self.slack = Slack()

    def stage(self, db, event, text="A decision changed.", case="case-1", route="private", origin=None):
        return report.record(db, case, event, "decision", text, route, origin)

    def tick(self):
        with report.database(self.settings) as db:
            return report.deliver(db, self.settings, self.slack)

    def test_queued_then_confirmed_and_resumed_in_one_thread(self):
        with report.database(self.settings) as db:
            self.assertEqual(self.stage(db, "change-1"), "pending")
            self.assertEqual(self.stage(db, "change-1"), "duplicate")
            self.assertEqual(self.stage(db, "new-turn", "A  decision changed."), "duplicate")
            self.assertEqual(self.stage(db, "change-2", "A second decision."), "pending")
        self.assertEqual(self.tick(), "accepted_unconfirmed")
        self.slack.visible = False
        self.assertEqual(self.tick(), "uncertain")
        self.assertEqual(self.tick(), "uncertain")
        self.slack.visible = True
        self.assertEqual(self.tick(), "confirmed")
        self.assertEqual(self.tick(), "accepted_unconfirmed")
        self.assertEqual(self.tick(), "confirmed")
        self.assertEqual(self.tick(), "no_change")
        posts = [target for verb, target in self.slack.calls if verb == "post"]
        self.assertEqual(posts, [CHANNEL, self.slack.messages[CHANNEL][0]["ref"]])

    def test_lost_receipt_after_effect_and_foreign_author(self):
        with report.database(self.settings) as db:
            self.stage(db, "change")
        self.slack.post_error = report.OrcaError("mock connection lost")
        with self.assertRaises(report.OrcaError):
            self.tick()
        item = self.slack.messages[CHANNEL][0]
        item["author"] = "Other App"
        self.assertEqual(self.tick(), "uncertain")
        item["author"] = APP
        self.assertEqual(self.tick(), "confirmed")
        self.assertEqual(sum(verb == "post" for verb, _ in self.slack.calls), 1)

    def test_retries_preflight_and_serializes_live_senders(self):
        with report.database(self.settings) as db:
            self.stage(db, "change")
        self.slack.member = False
        with self.assertRaises(report.OrcaError):
            self.tick()
        self.slack.member = True
        with (self.settings["state_dir"] / "delivery.lock").open("a") as lock:
            report.fcntl.flock(lock, report.fcntl.LOCK_EX)
            self.assertEqual(self.tick(), "busy")
        self.assertEqual(self.tick(), "accepted_unconfirmed")
        self.assertEqual(sum(verb == "post" for verb, _ in self.slack.calls), 1)

    def test_native_routes_and_no_change_make_no_connector_calls(self):
        with report.database(self.settings) as db:
            origin = CHANNEL + ":100.001"
            self.assertEqual(self.stage(db, "change", route="native", origin=origin), "native")
            with self.assertRaises(report.ReportError):
                self.stage(db, "change2")
            for text in ("NO_REPLY", "<!channel>", "Spoof\u2063"):
                with self.assertRaises(report.ReportError):
                    self.stage(db, "control", text, case="other")
        self.assertEqual(self.tick(), "no_change")
        self.assertEqual(self.slack.calls, [])

    def test_payload_and_binding_cannot_change_on_retry(self):
        with report.database(self.settings) as db:
            self.stage(db, "change")
            with self.assertRaises(report.ReportError):
                self.stage(db, "change", "Different text.")
        with self.assertRaises(report.ReportError):
            with report.database({**self.settings, "channel": "slack:TFIXTURE:COTHER"}):
                self.fail("different channel should not open the existing outbox")

    def test_authoritative_recovery_preserves_the_same_event(self):
        with report.database(self.settings) as db:
            self.stage(db, "change")
            # Simulate interruption after writing intent and before calling Orca.
            with db:
                db.execute("UPDATE reports SET state = 'uncertain'")
            self.assertEqual(report.retry(db, self.settings, "case-1", "change"), "pending")
        self.assertEqual(self.tick(), "accepted_unconfirmed")
        self.assertEqual(self.tick(), "confirmed")
        with report.database(self.settings) as db:
            with self.assertRaises(report.ReportError):
                report.retry(db, self.settings, "case-1", "change")

    def test_adopts_existing_orca_thread_without_a_root_post(self):
        thread = f"{CHANNEL}:100.010"
        with report.database(self.settings) as db:
            self.assertEqual(report.bind_thread(db, self.settings, "case-1", f"{CHANNEL}::100.010"), "bound")
            self.assertEqual(report.bind_thread(db, self.settings, "case-1", thread), "bound")
            with self.assertRaises(report.ReportError):
                report.bind_thread(db, self.settings, "case-2", thread)
            self.stage(db, "change")
        self.assertEqual(self.tick(), "accepted_unconfirmed")
        self.assertEqual(self.tick(), "confirmed")
        self.assertEqual([target for verb, target in self.slack.calls if verb == "post"], [thread])
        self.assertEqual(report.message_ts(f"{CHANNEL}::100.010", CHANNEL, None), "100.010")

    def test_hook_health_is_distinct_from_no_change_and_requires_bot_context(self):
        cfg = self.directory / "settings.json"
        cfg.write_text(json.dumps({**self.settings, "enabled": True,
                                   "state_dir": str(self.settings["state_dir"])}))
        cfg.chmod(0o600)
        env = {**os.environ, "ORCA_SLACK_REPORT_CONFIG": str(cfg)}
        env.pop("ORCA_BOT_TOOLS_TOKEN", None)

        def run(*args):
            return subprocess.check_output([sys.executable, str(REPORT), *args], env=env, text=True)

        self.assertEqual(run("hook", "codex", "start"), "")
        self.assertEqual(json.loads(run("status"))["hooks"], [])
        env.update(ORCA_AGENT_SESSION_ID="fixture", ORCA_BOT_TOOLS_TOKEN="fixture")
        self.assertIn("additionalContext", json.loads(run("hook", "codex", "start"))["hookSpecificOutput"])
        self.assertEqual(run("hook", "codex", "stop"), "")
        states = {row["phase"]: row["outcome"] for row in json.loads(run("status"))["hooks"]}
        self.assertEqual(states, {"start": "loaded", "stop": "no_change"})
