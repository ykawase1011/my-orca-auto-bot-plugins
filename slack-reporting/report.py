#!/usr/bin/env python3
"""Local outbox for Slack reports from an opted-in Orca Bot."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4


CHANNEL = r"slack:T[A-Z0-9]+:[CG][A-Z0-9]+"
STAMP = r"[0-9]+\.[0-9]+"
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}")
CONTROL = re.compile(r"\bNO_REPLY\b|[<>\u200b\u200c\u2063]|[\x00-\x08\x0b-\x1f\x7f]", re.I)
KINDS = ("request", "handoff", "decision", "result")
ROOT = Path(__file__).resolve().parent


class ReportError(Exception):
    pass


class OrcaError(ReportError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def config_path():
    return Path(os.environ.get("ORCA_SLACK_REPORT_CONFIG", ".orca-slack-reporting.json"))


def config():
    path = config_path()
    if not path.is_file():
        return None
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise ReportError("configuration must be a private file owned by the current user (mode 0600)")
    with path.open() as source:
        data = json.load(source)
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    if not isinstance(data.get("channel"), str) or not re.fullmatch(CHANNEL, data["channel"]):
        raise ReportError("channel must be a full Slack channel reference")
    if not isinstance(data.get("app_author"), str) or not data["app_author"].strip():
        raise ReportError("app_author must name the Bot's Slack app as shown by orca slack read")
    data["state_dir"] = Path(data.get("state_dir", "")).expanduser()
    if not data["state_dir"].is_absolute():
        raise ReportError("state_dir must be an absolute path dedicated to this Bot")
    return data


def in_bot():
    return bool(os.environ.get("ORCA_AGENT_SESSION_ID") and os.environ.get("ORCA_BOT_TOOLS_TOKEN"))


@contextmanager
def database(settings):
    directory = settings["state_dir"]
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise ReportError("state_dir must be private (mode 0700)")
    db = sqlite3.connect(directory / "reports.sqlite3", timeout=5)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS identity (channel TEXT, author TEXT);
            CREATE TABLE IF NOT EXISTS cases (
                id TEXT PRIMARY KEY, route TEXT NOT NULL, origin TEXT, thread TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS case_thread ON cases(thread) WHERE thread IS NOT NULL;
            CREATE TABLE IF NOT EXISTS reports (
                seq INTEGER PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id),
                event TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
                marker TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
                attempted INTEGER NOT NULL DEFAULT 0, receipt TEXT,
                UNIQUE (case_id, event)
            );
            CREATE TABLE IF NOT EXISTS hooks (
                provider TEXT, phase TEXT, timestamp INTEGER, outcome TEXT,
                PRIMARY KEY (provider, phase)
            );
        """)
        with db:
            db.execute("BEGIN IMMEDIATE")
            expected = (settings["channel"], settings["app_author"])
            actual = db.execute("SELECT channel, author FROM identity").fetchone()
            if actual is None:
                db.execute("INSERT INTO identity VALUES (?, ?)", expected)
            elif tuple(actual) != expected:
                raise ReportError("state_dir is already bound to a different channel or app")
        yield db
    finally:
        db.close()


def record(db, case, event, kind, text, route, origin):
    if not KEY.fullmatch(case) or not KEY.fullmatch(event):
        raise ReportError("case and event require stable, non-sensitive identifiers")
    if route == "native":
        if not origin or not re.fullmatch(f"{CHANNEL}:{{1,2}}{STAMP}", origin):
            raise ReportError("native needs the original Slack thread reference")
        origin = origin.replace("::", ":")
    elif origin is not None:
        raise ReportError("origin is only used with native delivery")
    text = text.strip()
    if not text or len(text) > 1800 or CONTROL.search(text):
        raise ReportError("provide a brief report without Slack markup or control markers")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO cases (id, route, origin) VALUES (?, ?, ?)",
                   (case, route, origin))
        binding = db.execute("SELECT route, origin FROM cases WHERE id = ?", (case,)).fetchone()
        if tuple(binding) != (route, origin):
            raise ReportError("case route and origin are immutable")
        existing = db.execute("SELECT kind, text FROM reports WHERE case_id = ? AND event = ?",
                              (case, event)).fetchone()
        if existing is not None:
            if tuple(existing) != (kind, text):
                raise ReportError("event identifier already holds a different report")
            return "duplicate"
        previous = db.execute("SELECT text FROM reports WHERE case_id = ? AND kind = ? "
                              "ORDER BY seq DESC LIMIT 1", (case, kind)).fetchone()
        state = ("duplicate" if previous is not None and
                 " ".join(previous["text"].split()) == " ".join(text.split()) else
                 "native" if route == "native" else "pending")
        db.execute("INSERT INTO reports (case_id,event,kind,text,marker,state) VALUES (?,?,?,?,?,?)",
                   (case, event, kind, text, uuid4().hex, state))
        return state


def orca(verb, target, *args, text=None):
    command = [os.environ.get("ORCA_CLI_COMMAND") or "orca", "slack", verb, target, *args, "--json"]
    code = None
    try:
        run = subprocess.run(command, input=text or "", text=True, capture_output=True, timeout=15)
        response = json.loads(run.stdout)
        if run.returncode == 0 and response.get("ok") is True and isinstance(response.get("result"), dict):
            return response["result"]
        code = (response.get("error") or {}).get("code")
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        pass
    # CLI errors can contain private locations and message contents.
    raise OrcaError(f"Orca Slack {verb} did not return a successful result", code)


def message_ts(ref, channel, thread):
    if not isinstance(ref, str):
        return None
    match = re.fullmatch(re.escape(channel) + rf":({STAMP})?(?::({STAMP}))?", ref)
    if match is None:
        return None
    root, message = match.groups()
    if thread:
        return message if root == thread and message != thread else None
    return (root or message) if root is None or message in (None, root) else None


def bind_thread(db, settings, case, ref):
    if not KEY.fullmatch(case):
        raise ReportError("case requires a stable, non-sensitive identifier")
    stamp = message_ts(ref, settings["channel"], None)
    if stamp is None:
        raise ReportError("use a parent message reference in the configured channel")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO cases (id, route, thread) VALUES (?, 'private', ?)",
                   (case, stamp))
        row = db.execute("SELECT route, thread FROM cases WHERE id = ?", (case,)).fetchone()
        if row is None or tuple(row) != ("private", stamp):
            raise ReportError("case or thread is already bound")
    return "bound"


def delivery_marker(row):
    # Slack reads must preserve these zero-width characters. If a connector strips
    # them the event stays uncertain and will never be automatically sent twice.
    bits = format(int(row["marker"], 16), "0128b")
    return "\u2063" + bits.translate(str.maketrans("01", "\u200b\u200c")) + "\u2063"


def observe(send, settings, row):
    channel = settings["channel"]
    thread = row["thread"]
    target = f"{channel}:{thread}" if thread else channel
    marker = delivery_marker(row)
    args = ["--limit", "100"]
    page = send("read", target, *args)
    # Bound each attempt. An unsuccessful scan never permits a second post.
    for page_index in range(3):
        for message in page.get("messages", []):
            if (message.get("app") and message.get("author") == settings["app_author"]
                    and message.get("text", "").endswith(marker)):
                stamp = message_ts(message.get("ref"), channel, thread)
                if stamp:
                    return stamp
        before = page.get("before")
        if not before:
            break
        if page_index < 2:
            page = send("read", target, *args, "--before", before)
    return None


@contextmanager
def delivery_lock(settings):
    with (settings["state_dir"] / "delivery.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def retry(db, settings, case, event):
    with delivery_lock(settings) as locked:
        if not locked:
            return "busy"
        with db:
            updated = db.execute(
                "UPDATE reports SET state = 'pending', attempted = 0, receipt = NULL "
                "WHERE case_id = ? AND event = ? AND state = 'uncertain'", (case, event))
            if updated.rowcount != 1:
                raise ReportError("the selected event is not uncertain")
        return "pending"


def deliver(db, settings, send=orca):
    # Every process shares this OS lock. It is released even if a hook is killed.
    with delivery_lock(settings) as locked:
        if not locked:
            return "busy"
        row = db.execute("""
            SELECT reports.*, cases.thread FROM reports JOIN cases ON cases.id = reports.case_id
            WHERE reports.state IN ('pending','uncertain')
              AND NOT EXISTS (
                SELECT 1 FROM reports older WHERE older.case_id = reports.case_id
                AND older.seq < reports.seq AND older.state IN ('pending','uncertain')
              )
            ORDER BY reports.attempted, reports.seq LIMIT 1
        """).fetchone()
        if row is None:
            return "no_change"
        with db:
            db.execute("UPDATE reports SET attempted = ? WHERE seq = ?", (time.time_ns(), row["seq"]))
        channel = settings["channel"]
        if row["state"] == "pending":
            access = send("check", channel).get("access", {})
            if not all(access.get(key) is True for key in ("member", "canRead", "canPost")):
                raise OrcaError("Slack membership and read/write access are required")
            # Commit uncertainty before crossing the effect boundary.
            with db:
                db.execute("UPDATE reports SET state = 'uncertain' WHERE seq = ?", (row["seq"],))
            target = f"{channel}:{row['thread']}" if row["thread"] else channel
            try:
                result = send("post", target, "--text-file", "-",
                              text=row["text"] + delivery_marker(row))
            except OrcaError as error:
                if error.code in ("not_a_bot_session", "connector_not_connected"):
                    with db:
                        db.execute("UPDATE reports SET state = 'pending' WHERE seq = ?", (row["seq"],))
                raise
            with db:
                db.execute("UPDATE reports SET receipt = ? WHERE seq = ?",
                           (result.get("target", {}).get("ref"), row["seq"]))
            return "accepted_unconfirmed"
        stamp = observe(send, settings, row)
        if stamp is None:
            return "uncertain"
        with db:
            if row["thread"] is None:
                db.execute("UPDATE cases SET thread = ? WHERE id = ?", (stamp, row["case_id"]))
            db.execute("UPDATE reports SET state = 'confirmed' WHERE seq = ?", (row["seq"],))
        return "confirmed"


def instructions():
    return (
        f"Orca Bot Slack reporting is loaded. For a new request, handoff, decision or result "
        f"that materially changes this case and is appropriate for the configured private channel, "
        f"run python3 {shlex.quote(str(ROOT / 'report.py'))} record --help for the interface. "
        "Record a brief Slack-safe delta with a stable case ID and an event ID for that occurrence. "
        "Reuse the case ID on resume or scheduled continuation and carry it explicitly in a handoff. "
        "For an Orca-managed Slack thread, use the native route with the original thread ref when known, "
        "and communicate through Orca's normal reply path. Do not log that same reply as private. "
        "If origin or routing is ambiguous, skip recording until it is known. "
        "On no change, skip recording and skip creating a Slack summary. "
        "Never treat Slack app posts as requests. "
        "Keep credentials, private source excerpts, mentions and control text out of reports."
    )


def hook(db, settings, provider, phase):
    outcome = "loaded"
    if phase == "stop":
        try:
            outcome = deliver(db, settings)
        except OrcaError:
            outcome = "delivery_error"
    with db:
        db.execute("INSERT OR REPLACE INTO hooks VALUES (?,?,?,?)",
                   (provider, phase, int(time.time()), outcome))
    if phase == "context":
        return instructions()
    if phase == "start":
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                       "additionalContext": instructions()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    entry = commands.add_parser("record", help="stage a changed event or log its native routing")
    for name in ("case", "event"):
        entry.add_argument(f"--{name}", required=True)
    entry.add_argument("--kind", choices=KINDS, required=True)
    entry.add_argument("--route", choices=("private", "native"), required=True)
    entry.add_argument("--origin", help="full thread ref for the native route")
    entry.add_argument("--text", required=True, help="Slack-safe text, or - to read stdin")
    commands.add_parser("status", help="inspect load and delivery state")
    binding = commands.add_parser("bind-thread", help="bind a new case to an existing private thread")
    binding.add_argument("--case", required=True)
    binding.add_argument("--thread", required=True)
    commands.add_parser("flush", help="advance one queued event or reconcile one uncertain send")
    recovery = commands.add_parser("retry", help="requeue only after authoritative proof of non-delivery")
    recovery.add_argument("--case", required=True)
    recovery.add_argument("--event", required=True)
    recovery.add_argument("--verified-not-sent", required=True, action="store_true")
    cb = commands.add_parser("hook")
    cb.add_argument("provider", choices=("codex", "claude", "opencode2"))
    cb.add_argument("phase", choices=("start", "context", "stop"))
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "hook" and not in_bot():
        return
    settings = config()
    if settings is None:
        if args.command == "status":
            print(json.dumps({"status": "not_configured"}))
            return
        if args.command == "hook":
            return
        raise ReportError("reporting is not configured")
    if args.command != "status" and not in_bot():
        raise ReportError("requires an Orca Bot chat or Bot automation")
    with database(settings) as db:
        if args.command == "status":
            output = {"status": "configured", "bot_context": in_bot(),
                      "hooks": [dict(row) for row in db.execute("SELECT * FROM hooks")],
                      "outbox": [dict(row) for row in db.execute(
                          "SELECT case_id,event,state,receipt FROM reports "
                          "WHERE state IN ('pending','uncertain') ORDER BY seq"
                      )]}
        elif args.command == "hook":
            output = hook(db, settings, args.provider, args.phase)
        elif args.command == "record":
            body = sys.stdin.read(7201) if args.text == "-" else args.text
            output = {"status": record(db, args.case, args.event, args.kind, body, args.route, args.origin)}
        elif args.command == "retry":
            output = {"status": retry(db, settings, args.case, args.event)}
        elif args.command == "bind-thread":
            output = {"status": bind_thread(db, settings, args.case, args.thread)}
        else:
            output = {"status": deliver(db, settings)}
    if output is not None:
        print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ReportError, OSError, ValueError, sqlite3.Error) as error:
        print(str(error) if isinstance(error, ReportError) else "Slack reporting configuration or state error",
              file=sys.stderr)
        sys.exit(1)
