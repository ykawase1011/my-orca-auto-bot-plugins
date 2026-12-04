import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


REPORT = Path(__file__).resolve().parents[1] / "slack-reporting" / "report.py"
SPEC = importlib.util.spec_from_file_location("report", REPORT)
report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report)
CHANNEL = "slack:TFIXTURE:CFIXTURE"
APP = "Fixture Bot"
SECOND_CHANNEL = "slack:TFIXTURE:CSECOND"


class Slack:
    def __init__(self):
        self.messages = {}
        self.visible = True
        self.member = True
        self.post_error = None
        self.calls = []
        self.author = APP

    def __call__(self, verb, target, *args, text=None):
        self.calls.append((verb, target))
        if verb == "check":
            return {"access": {"member": self.member, "canRead": True, "canPost": True}}
        if verb == "post":
            stamp = f"100.{len(self.calls):06}"
            ref = f"{target}:{stamp}"
            self.messages.setdefault(target, []).append(
                {"text": text, "app": True, "author": self.author, "ref": ref}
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
            self.assertEqual(report.case_thread(db, self.settings, "case-1"),
                             {"case": "case-1", "route": "native", "thread": origin})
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

    def test_handoff_reuses_actual_parent_across_bots_and_channels(self):
        # Bot A creates and confirms the parent in a channel which is secondary for Bot B.
        with report.database(self.settings) as db:
            self.stage(db, "decision-1")
        self.assertEqual(self.tick(), "accepted_unconfirmed")
        self.assertEqual(self.tick(), "confirmed")
        with report.database(self.settings) as db:
            handoff = report.case_thread(db, self.settings, "case-1")
        bot_b = {"channel": SECOND_CHANNEL, "additional_channels": [CHANNEL],
                 "app_author": "Receiving Bot", "state_dir": self.directory / "receiving"}
        self.slack.author = bot_b["app_author"]
        with report.database(bot_b) as db:
            self.assertEqual(report.bind_thread(db, bot_b, handoff["case"], handoff["thread"]), "bound")
            self.stage(db, "decision-2", "The receiving Bot confirmed the decision.")
            self.assertEqual(report.deliver(db, {**bot_b, "additional_channels": []}, self.slack),
                             "destination_not_allowed")
            self.slack.member = False
            with self.assertRaises(report.OrcaError):
                report.deliver(db, bot_b, self.slack)
            self.slack.member = True
            self.assertEqual(report.deliver(db, bot_b, self.slack), "accepted_unconfirmed")
            self.assertEqual(report.deliver(db, bot_b, self.slack), "confirmed")
            self.assertEqual(report.case_thread(db, bot_b, "case-1"), handoff)
            with self.assertRaises(report.ReportError):
                report.bind_thread(db, bot_b, "unapproved", "slack:TFIXTURE:COTHER::100.001")
        self.assertEqual(self.slack.messages[handoff["thread"]][0]["author"], "Receiving Bot")
        self.assertEqual([target for verb, target in self.slack.calls if verb == "post"],
                         [CHANNEL, handoff["thread"]])
        self.assertEqual([target for verb, target in self.slack.calls if verb == "check"],
                         [CHANNEL, CHANNEL, CHANNEL])

    def test_migrates_a_single_channel_outbox_without_moving_the_parent(self):
        directory = self.settings["state_dir"]
        directory.mkdir(mode=0o700)
        with report.sqlite3.connect(directory / "reports.sqlite3") as db:
            db.executescript("""
                CREATE TABLE cases (id TEXT PRIMARY KEY, route TEXT NOT NULL, origin TEXT, thread TEXT);
                CREATE UNIQUE INDEX case_thread ON cases(thread) WHERE thread IS NOT NULL;
                INSERT INTO cases VALUES ('legacy', 'private', NULL, '100.010');
            """)
        with report.database(self.settings) as db:
            self.assertEqual(report.case_thread(db, self.settings, "legacy")["thread"],
                             f"{CHANNEL}:100.010")
            self.stage(db, "next", case="legacy")
        self.assertEqual(self.tick(), "accepted_unconfirmed")
        self.assertEqual([target for verb, target in self.slack.calls if verb == "post"],
                         [f"{CHANNEL}:100.010"])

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

    def test_tokenless_native_hook_requires_orca_to_confirm_bot_context(self):
        env = {"ORCA_AGENT_SESSION_ID": "fixture", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "fixture"}
        with patch.dict(os.environ, env, clear=True), patch.object(report, "orca_call") as probe:
            self.assertTrue(report.in_bot())
            probe.assert_called_once_with("bot", "connectors", timeout=5)
            probe.side_effect = report.OrcaError("not a Bot", "invalid_argument")
            self.assertFalse(report.in_bot())

    def test_local_only_loads_and_preserves_native_record_when_enabled(self):
        cfg = self.directory / "settings.json"
        settings = {"enabled": True, "local_only": True, "app_author": APP,
                    "state_dir": str(self.settings["state_dir"])}
        cfg.write_text(json.dumps(settings))
        cfg.chmod(0o600)
        env = {**os.environ, "ORCA_SLACK_REPORT_CONFIG": str(cfg), "ORCA_AGENT_SESSION_ID": "fixture",
               "ORCA_BOT_TOOLS_TOKEN": "fixture"}

        def run(*args, check=True):
            return subprocess.run([sys.executable, str(REPORT), *args], env=env,
                                  text=True, capture_output=True, check=check)

        self.assertIn("delivery held", run("hook", "codex", "start").stdout)
        event = ("record", "--case", "case", "--event", "request", "--kind", "request", "--text", "A request")
        self.assertIn("private reporting is held", run(*event, "--route", "private", check=False).stderr)
        origin = CHANNEL + ":100.001"
        self.assertEqual(json.loads(run(*event, "--route", "native", "--origin", origin).stdout)["status"],
                         "native")
        run("hook", "codex", "stop")
        status = json.loads(run("status").stdout)
        self.assertEqual(status["outbox"], [])
        self.assertEqual({row["phase"]: row["outcome"] for row in status["hooks"]},
                         {"start": "loaded", "stop": "no_change"})
        cfg.write_text(json.dumps({**settings, "channel": CHANNEL}))
        self.assertIn("all Slack destinations", run("status", check=False).stderr)
        cfg.write_text(json.dumps({**settings, "local_only": False, "channel": CHANNEL}))
        self.assertEqual(json.loads(run("thread", "--case", "case").stdout)["thread"], origin)
