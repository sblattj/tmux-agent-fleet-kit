"""Revocable GitHub PR grants and their action receipts."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from uuid import uuid4
from urllib.parse import quote

import fleet_mesh as mesh
import fleet_pr_loop as pr_loop
import fleet_pr_lanes as pr_lanes
import fleet_stale as stale
import fleet_subject_host as subject_host
import fleet_watch_repos as watch_repos
from fleet_revisions import REVISABLE, changed_fields


REPO = r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+"
PR = re.compile(rf"({REPO})#([1-9][0-9]*)")
SHA = re.compile(r"[a-f0-9]{40}")
YES = "Yes, grant standing PR actions"
ACTIONS = ("comment", "reply", "review", "approve", "merge", "push-base")
WRITES_BASE = ("merge", "push-base")
DB_BUSY_TIMEOUT = (float(os.environ["FLEET_PR_GRANT_DB_TIMEOUT"])
                   if os.environ.get("FLEET_PR_GRANT_DB_TIMEOUT") else 5)  # seconds a locked database is waited for; tests shorten it: FLEET_PR_GRANT_DB_TIMEOUT (issue #611)


class Refused(ValueError):
    pass


class HostError(ValueError):
    def __init__(self, message, status=0, rejected=False):
        super().__init__(message)
        self.status = status
        self.rejected = rejected or (400 <= status < 500 and status != 408)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def timestamp(text):
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds") if value.tzinfo else None
    except (AttributeError, ValueError):
        return None


def key_for(text):
    hit = PR.fullmatch(text)
    if not hit or hit[1].split("/")[1] in (".", ".."):
        raise argparse.ArgumentTypeError("expected OWNER/REPO#NUMBER")
    return text.lower()


TRACKED = REVISABLE + ("pr",)  # a revision may also move the PR facts behind a policy prefill (#552)


def without_rec(options):
    # Where the rec sits is advice, not the authorization: a PR facts revise can move it (#762).
    if not isinstance(options, list):
        return options
    return [{k: v for k, v in option.items() if k != "rec"} if isinstance(option, dict) else option
            for option in options]


def verify_call_history(call):
    # Keep the grant question and the meaning of the options fixed across revisions.
    error = "grant call history changed or could not be verified; open a new call"
    rev = call.get("rev", 1)
    history = call.get("revisions", [])
    if type(rev) is not int or rev < 1 or not isinstance(history, list) or len(history) != rev - 1:
        raise Refused(error)
    snapshot = {field: call.get(field) for field in TRACKED}
    for number, entry in zip(range(rev, 1, -1), reversed(history)):
        if not isinstance(entry, dict) or type(entry.get("rev")) is not int or entry["rev"] != number:
            raise Refused(error)
        old, new = entry.get("old"), entry.get("new")
        if (not isinstance(old, dict) or not isinstance(new, dict) or not new
                or old.keys() != new.keys() or new.keys() - snapshot.keys()
                or any(value != snapshot[field] for field, value in new.items())
                or ("question" in new and old["question"] != new["question"])
                or ("options" in new and without_rec(old["options"]) != without_rec(new["options"]))
                or not all(value is None or isinstance(value, list)
                           for value in (old.get("claims"), new.get("claims")))
                or entry.get("changed") != changed_fields(old, new)):
            raise Refused(error)
        snapshot.update(old)


def verify_pick_binding(call, row):
    shown = call.get("shownVersion")
    rev = call.get("answeredRev")
    if (not isinstance(shown, str) or not re.fullmatch(r"[a-f0-9]{32}", shown)
            or shown != row.get("shownVersion") or type(rev) is not int
            or type(row.get("answeredRev")) is not int or rev != row["answeredRev"]
            or call.get("answerKind") != "pick" or row.get("kind") != "pick"):
        raise Refused("decision answer is missing a matching shown version, revision or option pick; "
                      "open a fresh call and pick Yes from the web or terminal UI, or pass --version "
                      "with the displayed version to fleet decisions pick")


def call_question(key):
    return f"Authorize standing PR actions for {key.lower()} until stopped or closed?"


def verify_subject_host(key, subject):
    name = None
    if subject is not None:
        ref = subject.get("ref") if isinstance(subject, dict) else None
        if not isinstance(ref, str) or ref.lower() != key:
            raise Refused(f"grant call subject does not match {key}; open a fresh call")
        name = subject.get("host")
        if name is None:
            raise Refused("grant call subject has no recorded host; open a fresh call with subject.host set to github")
        if not isinstance(name, str) or not name.strip():
            raise Refused("cannot resolve the grant PR host from the subject; open a fresh call")

    # The normal resolver tolerates unreadable files by falling back to GitHub.
    # A grant needs to distinguish that from a box with no host configuration.
    try:
        try:
            config = pr_loop.sweep_config()
        except FileNotFoundError:
            if os.path.lexists(Path(pr_loop.state_dir()) / "watch.json"):
                raise
            config = None
        registry = Path(pr_loop.registry_path())
        if os.path.lexists(registry):
            registry.stat()  # The shared reader treats a missing target as an empty registry.
        loops = pr_loop.load_registry(strict=True)["loops"]
        accepted = Path(watch_repos.paths(pr_loop.state_dir())["accepted"])
        try:
            accepted_text = accepted.read_text(encoding="utf-8")
        except FileNotFoundError:
            if os.path.lexists(accepted):
                raise
        else:
            try:
                if not isinstance(mesh.decode_json(accepted_text), dict):
                    raise ValueError("expected a JSON object")
            except ValueError as exc:
                raise ValueError(f"{accepted}: {exc}") from exc
        hosts = config.get("hosts", []) if isinstance(config, dict) else []
        if ((config is not None and not isinstance(config, dict)) or not isinstance(hosts, list)
                or any(not isinstance(entry, dict) or entry.get("kind") not in subject_host.LABEL
                       for entry in hosts)):
            raise ValueError("invalid prSweep host list")
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise Refused(f"cannot read PR host configuration: {exc}. Repair it and open a fresh call.") from exc

    try:
        if name and name not in subject_host.LABEL and sum(entry.get("name") == name for entry in hosts) > 1:
            raise RuntimeError(f"more than one prSweep host entry is named {name!r}")
        kind, _, _ = subject_host.where(key, name)
    except (RuntimeError, OSError, ValueError, TypeError) as exc:
        raise Refused(f"cannot resolve the grant PR host: {exc}. Open a fresh call for github.com.") from exc
    if kind != "github":
        raise Refused(f"grant call PR {key} resolves to {kind} and does not resolve to github.com; "
                      "open a fresh call for github.com")
    # A subject that names github is believed without a look at the loop. "github" there is also the default of a loop
    # started by hand and proves nothing; any other host contradicts the call.
    for name, loop in loops.items():
        if name.lower() == key:
            host = loop.get("host") if isinstance(loop, dict) else "an unreadable row"
            if host not in (None, "", "github", "github.com"):
                raise Refused(f"the PR loop for {key} is registered on {host}, not github.com; correct it with "
                              "fleet pr-loop rebind if that is wrong, then open a fresh call")


def latest_answer(call):
    """(the pick row, the amendment rows naming this call in log order)."""
    rows, damaged = mesh.read_decision_file(mesh.decisions_log_path(), require_id=False, answer_log=True)
    cid = call["id"]
    identities = set(mesh._decision_identities(call))
    # Delivery can append the original pick after the desk recorded an amendment, so the amendments are
    # collected wherever they sit and judged against the pick in verify_amendments.
    amendments = [row for row in rows if "amend" in row and isinstance(row.get("id"), str) and row["id"] in identities]
    answer_position = next((i for i in range(len(rows), 0, -1)
                            if rows[i - 1].get("id") == cid and "amend" not in rows[i - 1]), 0)
    for item in damaged:
        position, raw, detail = item
        # A decoded object with bad fields can name this call explicitly. Retain
        # the grant rule that even an older explicit amendment blocks the grant.
        named = bool(mesh.damaged_decision_ids([item]) & identities)
        field_damage = detail["issue"] in ("invalid answer log ID", "invalid amendment log fields",
                                          "invalid logged answer identity")
        if field_damage:
            if not named:
                continue
        elif position < answer_position or detail["issue"] == "not a JSON object":
            continue
        # The appenders put the primary ID first. A torn object with no
        # intact primary ID could have superseded this answer.
        primary = re.match(rb'\s*\{\s*"id"\s*:\s*"(Q[1-9][0-9]*)"', raw)
        if primary and primary[1].decode("ascii") in identities:
            named = True
        fields = re.search(rb'"(?:id|amend|amended|verbatim|shownVersion|deliveryId|answeredRev)"\s*:', raw)
        possible = not primary and (fields or raw.lstrip().startswith(b"{"))
        if named or possible:
            raise Refused(f"decisions-log.jsonl line {detail['line']} may affect {cid} ({detail['issue']}). "
                          "Open a fresh call and answer it again.")
    return (rows[answer_position - 1] if answer_position else {}), amendments


def restates_pick(addendum, picked):
    # "<the human's words> = <the picked option>": the desk only recorded what the human typed for the same pick.
    # Anything after the option, another option or free text is a different answer (#762).
    lead, sep, tail = addendum.strip().rpartition(" = ")
    return bool(sep and lead.strip() and tail.strip().lower() == picked.lower())


def verify_amendments(call, pick, amendments):
    """Accept desk amendments that only add the human's words to the same current pick; refuse anything else."""
    cid = call["id"]
    refused = Refused(f"grant call {cid} was amended. Open a fresh call and answer it again.")
    stored = call.get("answerAmendment")
    words = pick.get("verbatim")
    picked = mesh.answer_with_text(call, words) if isinstance(words, str) else None
    if (not isinstance(stored, dict) or not isinstance(picked, str) or not pick.get("deliveryId")
            or stored != amendments[-1] or call.get("answerAmendmentLogged") is not True):
        raise refused
    verbatim = words
    for number, line in enumerate(amendments):
        addendum = line.get("amended")
        verbatim = f"{verbatim} | amended: {addendum}"
        # The first amendment cancels the pick's receipt, so only it names the delivery; the verbatim chain
        # ties each later one to it.
        delivery = (pick["deliveryId"],) if number == 0 else (None, pick["deliveryId"])
        if (line.get("amend") is not True or line.get("id") != cid or not isinstance(addendum, str)
                or not isinstance(line.get("amendmentId"), str) or line.get("amendsDeliveryId") not in delivery
                or "amendsIdentity" in line or line.get("verbatim") != verbatim
                # The store holds the last amendment only, so an earlier one shows its caller label in the log alone.
                or not mesh.answer_signed(line, call if number == len(amendments) - 1 else None)
                or any(field in line for field in ("shownVersion", "answeredRev", "deliveryId", "frontend"))
                or not restates_pick(addendum, picked)):
            raise refused
    if verbatim != call.get("answer"):
        raise refused
    if pick.get("answeredRev") != call.get("rev", 1):
        raise Refused("grant answer was for a previous call revision")
    # The store dropped the pick's binding when the amendment replaced the answer; bind against the logged pick.
    return dict(call, answer=words, shownVersion=pick.get("shownVersion"), answeredRev=pick.get("answeredRev"),
                answerKind=pick.get("kind"), via=pick.get("via"), answerFrontend=pick.get("frontend"),
                answerCaller=pick.get("caller"),
                answerDelivery={"key": pick["deliveryId"], "from": pick.get("by")})


def verify_notes(call, row, answered):
    subject = call.get("subject")
    pinned = isinstance(subject, dict) and bool(subject.get("ref"))
    confirmation = f"subject {mesh.subject_text(subject)} re-checked: unchanged"
    for field in ("warning", "check", "subjectCheck"):
        note = row.get(field)
        if note in (None, "", "subject re-checked: unchanged") or (pinned and note == confirmation):
            continue
        if isinstance(note, str) and note.startswith("answered while STALE:"):
            raise Refused("unpinned grant call was stale when answered; open a fresh call and answer it again")
        if isinstance(note, str) and re.search(r"changed|moved|could not|couldn't|unavailable|not confirmed|wasn't confirmed", note, re.I):
            raise Refused(f"decision subject check did not confirm the call: {note}. Open a fresh call.")
        raise Refused(f"unrecognized decision check note in {field}; open a fresh call")
    if not pinned and stale.age_info(dict(call, status="open"), now=datetime.fromisoformat(answered))["stale"]:
        raise Refused("unpinned grant call was stale when answered; open a fresh call and answer it again")


def decision(key, cid):
    if not re.fullmatch(r"Q[1-9][0-9]*", cid):
        raise Refused("expected DECIDE call Q<number>")
    matches = [row for row in mesh.decisions() if row.get("id") == cid]
    if len(matches) > 1:
        raise Refused("multiple records for the grant call; open a fresh call")
    call = matches[0] if matches else None
    if not call or call.get("id") != cid or call.get("question") != call_question(key) or call.get("status") != "answered":
        raise Refused("no answered standing grant call for this PR")
    if "earlierAnswers" in call:
        raise Refused("grant call was reopened after an answer; open a fresh call")
    if call.get("answeredRev", call.get("rev", 1)) != call.get("rev", 1):
        raise Refused("grant answer was for a previous call revision")
    verify_call_history(call)
    row, amendments = latest_answer(call)
    if amendments:
        call = verify_amendments(call, row, amendments)
    elif "answerAmendment" in call:
        raise Refused(f"grant call {cid} was amended. Open a fresh call and answer it again.")
    verify_pick_binding(call, row)
    via, frontend = row.get("via"), row.get("frontend")
    delivery = call.get("answerDelivery")
    allowed_frontends = {"ui": ("web", "cli", "tui"), "quiet-queue": ("cli",)}
    words = row.get("verbatim", "")
    picks = {f"{o['letter']}: {YES}".lower(): o["letter"] for o in mesh.option_list(call) if o["text"] == YES}
    expanded = mesh.answer_with_text(call, words)
    answered = timestamp(call.get("answeredAt"))
    if (frontend not in allowed_frontends.get(via, ()) or via != call.get("via")
            or frontend != call.get("answerFrontend") or not isinstance(delivery, dict)
            or not delivery.get("key") or row.get("deliveryId") != delivery["key"]
            or row.get("by") != delivery.get("from") or not mesh.answer_signed(row, call)
            or row.get("human") is False or not answered or words != call.get("answer")
            or expanded.strip().lower() not in ({"yes", YES.lower()} | picks.keys())):
        raise Refused("missing an explicit current grant answer from DECIDE; open a fresh call")
    verify_notes(call, row, answered)
    verify_subject_host(key, call.get("subject"))
    return picks.get(words.strip().lower(), words), call["answeredAt"], answered


SCHEMA = """
CREATE TABLE IF NOT EXISTS grants (
    call TEXT PRIMARY KEY, pr TEXT NOT NULL, pr_id INTEGER NOT NULL, words TEXT NOT NULL, answered_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL, state TEXT NOT NULL, ended_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS active_grant ON grants(pr) WHERE state = 'active';
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY, pr TEXT NOT NULL, call TEXT NOT NULL REFERENCES grants(call),
    action TEXT NOT NULL, head TEXT NOT NULL, rulesets TEXT, at TEXT NOT NULL,
    outcome TEXT NOT NULL, finished_at TEXT, host_id TEXT, detail TEXT,
    request_key TEXT, intent_hash TEXT, body_hash TEXT, event TEXT, marker TEXT,
    author_id INTEGER, classic_protection TEXT, base TEXT
);
CREATE INDEX IF NOT EXISTS action_requests ON actions(pr, request_key);
"""


AUTHORITY_SCHEMA = """
CREATE TABLE used_calls (call TEXT PRIMARY KEY, pr TEXT NOT NULL, stopped_at TEXT);
CREATE INDEX used_calls_pr ON used_calls(pr);
CREATE TABLE stops (pr TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE recovery (after TEXT NOT NULL);
"""


def open_database(path, schema, seed=None):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        fd, scratch = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
        os.close(fd)
        try:
            with closing(sqlite3.connect(scratch)) as db:
                db.executescript(schema)
                if seed:
                    db.execute(*seed)
                    db.commit()
            try:
                os.link(scratch, path)
            except FileExistsError:
                pass  # Another process published its complete database first.
        finally:
            os.unlink(scratch)
    if path.stat().st_size == 0:
        raise Refused(f"PR grant database is empty ({path.name})")
    db = sqlite3.connect(f"file:{quote(str(path.absolute()))}?mode=rw", timeout=DB_BUSY_TIMEOUT, uri=True)
    db.row_factory = sqlite3.Row
    return db


def receipt_path():
    return Path(mesh.state_dir()) / "pr-grants.sqlite3"


def database_busy(exc):
    return isinstance(exc, sqlite3.OperationalError) and (
        getattr(exc, "sqlite_errorname", "").startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
        or str(exc) in ("database is locked", "database table is locked", "database schema is locked")
    )


RECEIPTS_BUSY = "PR grant receipts are busy; try again"


def connect():
    db = None
    try:
        db = open_database(receipt_path(), SCHEMA)
        db.execute("PRAGMA foreign_keys = ON")
        with write(db):
            columns = {row["name"] for row in db.execute("PRAGMA table_info(actions)")}
            for name in ("request_key", "intent_hash", "body_hash", "event", "marker", "classic_protection", "base"):
                if name not in columns:
                    db.execute(f"ALTER TABLE actions ADD COLUMN {name} TEXT")
            if "author_id" not in columns:
                db.execute("ALTER TABLE actions ADD COLUMN author_id INTEGER")
            db.execute("CREATE INDEX IF NOT EXISTS action_requests ON actions(pr, request_key)")
    except (sqlite3.Error, Refused) as exc:
        if db is not None:
            db.close()
        if database_busy(exc):
            raise Refused(RECEIPTS_BUSY) from exc
        raise Refused(f"PR grant receipts are damaged or unreadable: {exc}. "
                      "Do not delete it. Preserve the file and restore it from a trusted backup.") from exc
    except OSError:
        if db is not None:
            db.close()
        raise
    return db


AUTHORITY_BUSY = "PR grant authority is busy; try again"
AUTHORITY_RECOVERY = (
    "PR grant authority is damaged or unreadable. Do not delete it. Preserve the file and "
    "restore it from a trusted backup before opening a fresh call."
)


@contextmanager
def connect_authority():
    path = Path(mesh.decisions_log_path()).with_name("pr-grant-authority.sqlite3")
    seed = ("INSERT INTO recovery VALUES (?)", (now(),)) if not path.exists() and receipt_path().exists() else None
    db = None
    try:
        db = open_database(path, AUTHORITY_SCHEMA, seed)
        with write(db):
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise Refused(AUTHORITY_RECOVERY)
            db.execute("SELECT call, pr, stopped_at FROM used_calls LIMIT 0")
            db.execute("SELECT pr, at FROM stops LIMIT 0")
            db.execute("CREATE TABLE IF NOT EXISTS recovery (after TEXT NOT NULL)")
    except (sqlite3.Error, OSError, Refused) as exc:
        if db is not None:
            db.close()
        if database_busy(exc):
            raise Refused(AUTHORITY_BUSY) from exc
        raise Refused(AUTHORITY_RECOVERY) from exc
    with closing(db):
        yield db


@contextmanager
def write(db, *, busy_message=None):
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield
    except sqlite3.Error as exc:
        if busy_message and database_busy(exc):
            raise Refused(busy_message) from exc
        raise


def grant_status(row, authority):
    if row is None:
        return None
    row = dict(row)
    record = authority.execute("SELECT * FROM used_calls WHERE call = ? AND pr = ?",
                               (row["call"], row["pr"])).fetchone()
    if record is None:
        raise Refused("grant authority is missing for this PR. Do not delete it. Open a fresh call.")
    if record["stopped_at"] and row["state"] == "active":
        row.update(state="stopped", ended_at=record["stopped_at"])
    return row


def active(db, authority, key):
    row = db.execute("SELECT * FROM grants WHERE pr = ? AND state = 'active'", (key,)).fetchone()
    row = grant_status(row, authority)
    if row is None or row["state"] != "active":
        raise Refused("no active PR grant")
    return row


def grant(db, authority, key, cid, host):
    if os.environ.get("FLEET_NAME") and not os.environ.get("FLEET_ROLE"):
        raise Refused("named fleet callers must have a role to record a grant")
    words, raw_time, answered = decision(key, cid)
    _, _, pr_id = host.open_pr(key, answered)
    # Commit the one-use record first. A crash can consume a yes without
    # activating it, but never activates a yes whose consumption was lost.
    with write(db, busy_message=RECEIPTS_BUSY):
        with write(authority, busy_message=AUTHORITY_BUSY):
            recovered = authority.execute("SELECT max(after) FROM recovery").fetchone()[0]
            if recovered and answered <= recovered:
                raise Refused("PR grant authority was missing when receipts existed. Do not delete it. "
                              "Open a fresh call and answer it again before importing the grant.")
            stopped = authority.execute("SELECT at FROM stops WHERE pr = ?", (key,)).fetchone()
            if stopped and answered <= stopped["at"]:
                raise Refused("grant predates the stop")
            if (authority.execute("SELECT 1 FROM used_calls WHERE call = ?", (cid,)).fetchone()
                    or db.execute("SELECT 1 FROM grants WHERE call = ?", (cid,)).fetchone()):
                raise Refused("grant call has already been used; open a fresh call")
            row = db.execute("SELECT * FROM grants WHERE pr = ? AND state = 'active'", (key,)).fetchone()
            if row:
                # A fresh answer can replace a pre-authority prototype grant.
                record = authority.execute("SELECT stopped_at FROM used_calls WHERE call = ? AND pr = ?",
                                           (row["call"], key)).fetchone()
                if record and not record["stopped_at"]:
                    raise Refused("PR already has an active grant")
                db.execute("UPDATE grants SET state = 'stopped', ended_at = ? WHERE call = ?",
                           (record["stopped_at"] if record else now(), row["call"]))
            authority.execute("INSERT INTO used_calls VALUES (?, ?, NULL)", (cid, key))
            db.execute("INSERT INTO grants VALUES (?, ?, ?, ?, ?, ?, 'active', NULL)",
                       (cid, key, pr_id, words, raw_time, now()))
        # The authority commit succeeded. A receipt commit failure now consumes the yes.
        try:
            db.commit()
        except sqlite3.Error as exc:
            reason = "receipts are busy" if database_busy(exc) else str(exc)
            raise Refused(f"PR grant was not recorded ({reason}); the yes was used; open a fresh call") from exc
    return {"pr": key, "call": cid, "state": "active"}


def stop(key):
    lane = os.environ.get("FLEET_NAME")
    if ((lane and lane != mesh.desk_name())
            or os.environ.get("FLEET_ROLE", "").lower() not in ("", "decide")):
        raise Refused("stop is for the operator or DECIDE")
    with connect_authority() as authority, write(authority, busy_message=AUTHORITY_BUSY):
        at = now()
        authority.execute("INSERT OR REPLACE INTO stops VALUES (?, ?)", (key, at))
        authority.execute("UPDATE used_calls SET stopped_at = ? WHERE pr = ? AND stopped_at IS NULL", (at, key))
    return {"pr": key, "state": "stopped"}


class Closed(Refused):
    pass


class GitHub:
    hostname = "github.com"

    def gh(self, cmd, data=None, *, cwd=None, checks=False, owner=None):
        # An inherited Git hook environment can redirect an owner-aware gh wrapper
        # to another repository, even when the /user lookup runs from /.
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        env.update(GH_DEBUG="", GH_PROMPT_DISABLED="1", GH_HOST=self.hostname)
        if owner is not None:
            env["GH_OWNER"] = owner
        try:
            result = subprocess.run(["gh", *cmd], input=json.dumps(data) if data is not None else "",
                                    capture_output=True, text=True, timeout=20, env=env, cwd=cwd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HostError(f"GitHub request could not be confirmed ({type(exc).__name__})") from exc
        if result.returncode:
            stderr = result.stderr.rstrip("\n")
            if checks and re.fullmatch(r"no required checks reported(?: on the ['\"].*['\"] branch)?", stderr):
                return "[]"
            try:
                payload = json.loads(result.stdout)
            except ValueError:
                payload = None
            if checks and isinstance(payload, list):
                return result.stdout
            statuses = re.findall(r"\(HTTP ([1-5][0-9]{2})\)(?:\s|$)", stderr)
            parts = [stderr] if stderr else []
            if isinstance(payload, dict) and payload.get("errors"):
                parts.append(json.dumps(payload["errors"], ensure_ascii=False, indent=2))
            raise HostError("\n".join(parts) or "GitHub provided no error detail",
                            status=int(statuses[-1]) if statuses else 0)
        return result.stdout

    def api(self, endpoint, method="GET", data=None, pages=False, *, owner=None):
        cmd = ["api", "--hostname", self.hostname, "--method", method,
               "-H", "X-GitHub-Api-Version: 2026-03-10", endpoint]
        if pages:
            cmd.extend(["--paginate", "--slurp"])
        if data is not None:
            cmd.extend(["--input", "-"])
        # For /user, give owner-aware wrappers the PR owner without a cwd remote taking precedence.
        raw = self.gh(cmd, data, owner=owner, cwd="/" if owner is not None else None)
        try:
            out = json.loads(raw)
            if pages:
                if not isinstance(out, list) or not out or any(not isinstance(page, list) for page in out):
                    raise ValueError("invalid pagination")
                out = [row for page in out for row in page]
            return out
        except ValueError as exc:
            raise HostError("GitHub returned an unreadable response") from exc

    def posting_account(self, key):
        owner = key.split("/", 1)[0]
        try:
            user = self.api("user", owner=owner)
        except HostError as exc:
            raise HostError(f"GitHub could not verify the posting account: {exc}") from exc
        author_id = user.get("id") if isinstance(user, dict) else None
        if type(author_id) is not int or author_id < 1:
            raise HostError("GitHub could not verify the posting account")
        return author_id

    def open_pr(self, key, since):
        repo, number = key.split("#")
        events = self.api(f"repos/{repo}/issues/{number}/events?per_page=100", pages=True)
        for event in events:
            if event.get("event") in ("closed", "merged"):
                at = timestamp(event.get("created_at"))
                if not at:
                    raise HostError("GitHub did not confirm when the PR closed")
                if at >= since:
                    raise Closed("PR closed after the grant answer")
        pr = self.api(f"repos/{repo}/pulls/{number}")
        if pr.get("state") == "closed" or pr.get("merged") is True:
            raise Closed("PR has closed")
        if pr.get("state") != "open" or pr.get("number") != int(number):
            raise HostError("GitHub did not confirm the open PR")
        head = pr["head"]["sha"]
        base = pr["base"]["ref"]
        base_repo = pr["base"]["repo"]["full_name"].lower()
        pr_id = pr["id"]
        if not SHA.fullmatch(head) or not base or base_repo != repo or type(pr_id) is not int or pr_id < 1:
            raise HostError("GitHub did not confirm the PR head and base")
        return head, base, pr_id

    def base_policy(self, repo, base):
        branch = quote(base, safe="")
        active_rules = self.api(f"repos/{repo}/rules/branches/{branch}?per_page=100", pages=True)
        branch_ids = {r["ruleset_id"] for r in active_rules}
        queued = any(r.get("type") == "merge_queue" for r in active_rules)
        repository = self.api(f"repos/{repo}")
        fork = repository.get("fork")
        root = repository.get("source") or {}
        push_repo = root.get("full_name", "").lower() if fork else repo
        if type(fork) is not bool or not re.fullmatch(REPO, push_repo):
            raise HostError("GitHub did not confirm the push ruleset source")
        sets = self.api(f"repos/{push_repo}/rulesets?includes_parents=true&targets=push&per_page=100", pages=True)
        if any(r["enforcement"] not in ("active", "evaluate", "disabled") for r in sets):
            raise HostError("GitHub did not confirm push ruleset enforcement")
        push_ids = {r["id"] for r in sets if r["enforcement"] == "active"}
        details = {(repo, rid) for rid in branch_ids} | {(push_repo, rid) for rid in push_ids}
        if any(type(rid) is not int or rid < 1 for _, rid in details):
            raise HostError("GitHub did not confirm ruleset identities")

        same_account = (push_repo.split("/")[0] == repo.split("/")[0] or bool(os.environ.get("GH_TOKEN")))
        branch_bypass = False
        push_bypass = False
        for source, rid in sorted(details):
            rule = self.api(f"repos/{source}/rulesets/{rid}?includes_parents=true")
            if rule.get("id") != rid or rule.get("enforcement") != "active":
                raise HostError(f"GitHub did not confirm active ruleset {rid}")
            bypass = rule.get("current_user_can_bypass")
            branch_bypass |= source == repo and rid in branch_ids and bypass != "never"
            # An owner-aware gh wrapper can select a different account at a fork's root.
            push_bypass |= source == push_repo and rid in push_ids and (not same_account or bypass != "never")

        endpoint = f"repos/{repo}/branches/{branch}"
        result = self.api(endpoint)
        protected = result.get("protected")
        classic = (result.get("protection") or {}).get("enabled")
        if (result.get("name") != base or type(protected) is not bool
                or (classic is not None and type(classic) is not bool)
                or (not protected and (classic is True or branch_ids))
                or (protected and classic is False and not (branch_ids or push_ids))):
            raise HostError("GitHub did not confirm branch protection")
        classic_bypass = False
        if protected and classic is not False:
            try:
                protection = self.api(f"{endpoint}/protection")
            except HostError as exc:
                if exc.status not in (403, 404):
                    raise
                classic_bypass = True
            else:
                admins = (protection.get("enforce_admins") or {}).get("enabled")
                if type(admins) is not bool:
                    raise HostError("GitHub did not confirm classic branch protection")
                reviews = protection.get("required_pull_request_reviews") or {}
                allowances = reviews.get("bypass_pull_request_allowances") or {}
                classic_bypass = not admins or any(allowances.values())
            classic = True
        return sorted(branch_ids | push_ids), bool(classic), branch_bypass or classic_bypass, push_bypass, queued

    def require_no_queue(self, repo, base):
        owner, name = repo.split("/")
        query = """query($owner: String!, $name: String!, $branch: String!) {
          repository(owner: $owner, name: $name) { mergeQueue(branch: $branch) { id } }
        }"""
        # The owner-aware gh wrapper takes its GraphQL owner from args outside a git checkout.
        try:
            raw = self.gh(["api", "graphql", "--hostname", self.hostname, "-f", f"owner={owner}",
                           "-f", f"name={name}", "-f", f"branch={base}", "-f", f"query={query}"], cwd="/")
            result = json.loads(raw)
            queue = result["data"]["repository"]["mergeQueue"]
            if result.get("errors"):
                raise ValueError("GraphQL errors")
        except (HostError, ValueError, KeyError, TypeError) as exc:
            raise Refused(f"GitHub did not confirm the merge queue for {base}: {exc}") from exc
        if queue is not None:
            raise Refused(f"GitHub merge queue applies to base branch {base}.")

    def require_clean_merge(self, key, head, base):
        repo, number = key.split("#")
        opts = ["--repo", repo]
        result = json.loads(self.gh(["pr", "view", number, *opts, "--json",
                                    "headRefOid,baseRefName,mergeStateStatus,reviewDecision,isDraft,state"]))
        if (result.get("headRefOid") != head or result.get("baseRefName") != base or result.get("state") != "OPEN"):
            raise Refused("GitHub did not confirm merge eligibility at the exact PR head")
        if result.get("isDraft") is not False:
            raise Refused("GitHub reports a draft PR")
        review = result.get("reviewDecision")
        if review not in ("APPROVED", ""):
            raise Refused(f"GitHub review decision prevents merge: {review or 'unknown'}")
        state = result.get("mergeStateStatus")
        if state == "CLEAN":
            return
        if state in ("BLOCKED", "UNSTABLE"):
            checks = json.loads(self.gh(["pr", "checks", number, *opts, "--required", "--json", "name,state"],
                                        checks=True))
            if not isinstance(checks, list):
                raise Refused("GitHub did not confirm required PR checks")
            failing = [f"{check['name']} ({check['state']})" for check in checks
                       if check["state"] not in ("SUCCESS", "NEUTRAL", "SKIPPED")]
            if failing:
                raise Refused("GitHub required checks prevent merge: " + ", ".join(failing))
            if state == "UNSTABLE":
                return
        raise Refused(f"GitHub merge status at the exact PR head: {state or 'unknown'}")

    def merge_receipt(self, key, receipt):
        repo, number = key.split("#")
        pr = self.api(f"repos/{repo}/pulls/{number}")
        if (pr.get("id") != receipt["pr_id"] or pr["head"]["sha"] != receipt["head"]
                or pr["base"]["ref"] != receipt["base"] or pr["base"]["repo"]["full_name"].lower() != repo):
            raise Refused("GitHub did not confirm the PR and head of the ambiguous merge")
        if pr.get("merged") is True and SHA.fullmatch(pr.get("merge_commit_sha") or ""):
            return pr["merge_commit_sha"], False
        return None, pr.get("state") == "open" and pr.get("merged") is False

    def reconcile(self, key, receipt, options):
        repo, number = key.split("#")
        path = f"repos/{repo}/pulls/{number}"
        action = receipt["action"]
        if not receipt["marker"]:
            # A matching base ref, or a closed PR, alone cannot identify who wrote it.
            return None
        expected_author = receipt["author_id"]
        if type(expected_author) is not int or expected_author < 1:
            raise HostError("receipt has no verified posting account; check GitHub and use resolve")
        marker = marked_body(None, receipt["marker"])
        target = {}
        if action in ("review", "approve"):
            rows = self.api(f"{path}/reviews?per_page=100", pages=True)
            state = {"APPROVE": "APPROVED", "COMMENT": "COMMENTED",
                     "REQUEST_CHANGES": "CHANGES_REQUESTED"}[receipt["event"]]
            target = {"commit_id": receipt["head"], "state": state}
        elif action == "reply":
            rows = self.api(f"{path}/comments?per_page=100", pages=True)
            target = {"in_reply_to_id": options.comment_id}
        else:
            rows = self.api(f"repos/{repo}/issues/{number}/comments?per_page=100", pages=True)
        matches = [row for row in rows if marker in (row.get("body") or "")]
        if not matches:
            return None
        if len(matches) != 1:
            raise HostError("GitHub returned an ambiguous match for the action marker")
        match = matches[0]
        user = match.get("user")
        author_id = user.get("id") if isinstance(user, dict) else None
        if type(author_id) is not int or author_id < 1:
            raise HostError("GitHub could not verify the author of the marked post")
        if author_id != expected_author:
            raise HostError("the marked post's author differs from the posting account")
        host_id = match.get("id")
        if type(host_id) is not int or host_id < 1 or any(match.get(k) != v for k, v in target.items()):
            raise HostError("no matching GitHub confirmation for the action marker")
        return host_id

    def submit(self, key, action, head, base, options, marker):
        repo, number = key.split("#")
        path = f"repos/{repo}/pulls/{number}"
        if action == "merge":
            response = self.api(f"{path}/merge", "PUT",
                                {"sha": head, "merge_method": options.method})
            if response.get("merged") is not True:
                message = str(response.get("message") or "GitHub did not confirm the merge")
                raise HostError(message, rejected=response.get("merged") is False)
            return response["sha"]
        if action == "push-base":
            ref = f"refs/heads/{base}"
            response = self.api(f"repos/{repo}/git/refs/heads/{quote(base, safe='/')}", "PATCH",
                                {"sha": head, "force": False})
            if response.get("ref") != ref or response.get("object", {}).get("sha") != head:
                raise HostError("GitHub did not confirm the requested base ref update")
            return head
        if action in ("review", "approve"):
            event = "APPROVE" if action == "approve" else options.event
            data = {"event": event, "commit_id": head}
            data["body"] = marked_body(options.body, marker)
            response = self.api(f"{path}/reviews", "POST", data)
            if response.get("commit_id") != head:
                raise HostError("GitHub did not confirm the reviewed commit")
            return response["id"]
        if action == "reply":
            return self.api(f"{path}/comments/{options.comment_id}/replies", "POST", {"body": marked_body(options.body, marker)})["id"]
        return self.api(f"repos/{repo}/issues/{number}/comments", "POST", {"body": marked_body(options.body, marker)})["id"]


def marked_body(body, marker):
    return (body + "\n\n" if body else "") + f"<!-- fleet-pr-grant:{marker} -->"


def request_intent(options):
    body_hash = sha256(options.body.encode()).hexdigest() if options.body is not None else None
    intent = (options.action, options.event, options.comment_id, options.method, options.head, body_hash)
    return sha256(json.dumps(intent).encode()).hexdigest(), body_hash


def latest_request(db, key, request_id):
    return db.execute(
        """SELECT actions.*, grants.pr_id FROM actions JOIN grants ON actions.call = grants.call
           WHERE actions.pr = ? AND request_key = ? ORDER BY actions.id DESC LIMIT 1""",
        (key, request_id)).fetchone()


def still_sending(row):
    return row["outcome"] == "started" and datetime.now(timezone.utc) < (
        datetime.fromisoformat(row["at"]) + timedelta(seconds=30))


def receipt_result(row):
    return {field: row[field] for field in ("id", "pr", "action", "head", "host_id", "outcome")}


def sent_receipt_busy(receipt, action):
    if action == "resolve-thread":
        return f"PR grant receipts are busy; action {receipt} may have been sent; run the same command again"
    recovery = ("check GitHub and use resolve after the receipt is no longer in progress"
                if action == "push-base" else "retry with the same request ID")
    return f"PR grant receipts are busy; action {receipt} may have been sent; {recovery}"


def finish(db, receipt, host_id, action):
    with write(db, busy_message=sent_receipt_busy(receipt, action)):
        at = now()
        db.execute("UPDATE actions SET outcome = 'succeeded', finished_at = ?, host_id = ?, detail = NULL WHERE id = ?",
                   (at, str(host_id) if host_id is not None else None, receipt))
        row = db.execute("SELECT * FROM actions WHERE id = ?", (receipt,)).fetchone()
        if row["action"] == "merge":
            db.execute("UPDATE grants SET state = 'closed', ended_at = ? WHERE call = ? AND state = 'active'",
                       (at, row["call"]))
    return receipt_result(row)


def resolve(db, key, options):
    name, role = os.environ.get("FLEET_NAME"), os.environ.get("FLEET_ROLE", "").lower()
    if (name and (name != mesh.desk_name() or role != "decide")) or role not in ("", "decide"):
        raise Refused("resolve is for the operator or DECIDE")
    with write(db, busy_message=RECEIPTS_BUSY):
        row = db.execute("SELECT * FROM actions WHERE pr = ? AND id = ?", (key, options.receipt)).fetchone()
        unresolved = row is not None and (row["outcome"] in ("started", "unknown")
                                          or (row["outcome"] == "refused" and row["marker"]))
        if not unresolved or still_sending(row):
            raise Refused("receipt does not have an unresolved outcome")
        outcome = "succeeded" if options.outcome == "posted" else "not-posted"
        at = now()
        db.execute("UPDATE actions SET outcome = ?, finished_at = ?, detail = ? WHERE id = ?",
                   (outcome, at, f"Operator confirmed {options.outcome}", row["id"]))
        if row["action"] == "merge" and outcome == "succeeded":
            db.execute("UPDATE grants SET state = 'closed', ended_at = ? WHERE call = ? AND state = 'active'",
                       (at, row["call"]))
        return receipt_result(db.execute("SELECT * FROM actions WHERE id = ?", (row["id"],)).fetchone())


@contextmanager
def owner_only(key):
    """Issue #496: while pr-lanes is on, only the lane that owns the PR reserves a write, and the PR can't move meanwhile."""
    try:
        with pr_lanes.writing(key):
            yield
    except pr_lanes.NotOwner as exc:
        raise Refused(str(exc)) from exc


def run(db, authority, key, options, host):
    intent, body_hash = request_intent(options)
    previous = latest_request(db, key, options.request_id)
    retry_head = None
    retry_marker = None
    action = options.action
    if previous is not None:
        if previous["intent_hash"] != intent:
            raise Refused("request ID was already used for different action inputs")
        if previous["outcome"] == "succeeded":
            return receipt_result(previous)
        refused_post = action not in WRITES_BASE and previous["outcome"] == "refused"
        if previous["outcome"] in ("started", "unknown") or refused_post:
            if action == "merge":
                host_id, retry = host.merge_receipt(key, previous)
                if host_id:
                    return finish(db, previous["id"], host_id, action)
                if not retry or still_sending(previous):
                    raise Refused(f"action {previous['id']} {previous['outcome']}: merge could not be confirmed")
                retry_head = previous["head"]
            else:
                try:
                    host_id = host.reconcile(key, previous, options)
                except (HostError, AttributeError, KeyError, TypeError) as exc:
                    raise Refused(f"action {previous['id']} {previous['outcome']}: {exc}") from exc
                if host_id is not None:
                    return finish(db, previous["id"], host_id, action)
                if not refused_post or not previous["marker"]:
                    raise Refused(f"action {previous['id']} {previous['outcome']}: no matching GitHub confirmation")
                retry_marker = previous["marker"]

    original = active(db, authority, key)
    since = timestamp(original["answered_at"])
    try:
        head, base, pr_id = host.open_pr(key, since)
        if pr_id != original["pr_id"]:
            raise Closed("GitHub reports a different PR at this address")
        rulesets = None
        classic = None
        if action in WRITES_BASE:
            if (options.head and options.head != head) or (retry_head and retry_head != head):
                raise Refused("PR head differs from the head supplied by the caller or prior merge")
            repo = key.split("#")[0]
            rulesets, classic, branch_bypass, push_bypass, queued = host.base_policy(repo, base)
            if action == "push-base" and (branch_bypass or push_bypass):
                raise Refused("cannot verify this base write without bypass")
            if action == "merge" and (branch_bypass or push_bypass):
                if queued:
                    raise Refused(f"GitHub merge queue applies to base branch {base}.")
                host.require_no_queue(repo, base)
                host.require_clean_merge(key, head, base)
            after_head, after_base, after_id = host.open_pr(key, since)
            if after_id != pr_id:
                raise Closed("GitHub reports a different PR at this address")
            if (after_head, after_base) != (head, base):
                raise Refused("PR head or base changed while checking the rules")
    except Closed:
        with write(db, busy_message=RECEIPTS_BUSY):
            db.execute("UPDATE grants SET state = 'closed', ended_at = ? WHERE call = ? AND state = 'active'",
                       (now(), original["call"]))
        raise

    marker = (retry_marker or uuid4().hex) if action not in WRITES_BASE else None
    author_id = host.posting_account(key) if marker else None
    if retry_marker and author_id != previous["author_id"]:
        receipt_id = previous["id"]
        raise Refused(f"action {receipt_id} refused: GitHub posting account changed. "
                      "Switch back to the earlier GitHub account and retry, or check GitHub and, "
                      f"if nothing was posted, use fleet pr-grant resolve {key} {receipt_id} --outcome not-posted "
                      "and run again with the same request ID.")
    event = "APPROVE" if action == "approve" else options.event
    # Reopen under the receipt lock. A connection from before preflight can still write after chmod.
    with write(db, busy_message=RECEIPTS_BUSY), connect_authority() as current_authority, \
         write(current_authority, busy_message=AUTHORITY_BUSY), owner_only(key):
        if active(db, current_authority, key)["call"] != original["call"]:
            raise Refused("PR grant changed during preflight")
        # SQLite can take the lock on a read-only file. Check that stops are writable.
        try:
            current_authority.execute("UPDATE stops SET at = at WHERE 0")
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorname", "").startswith("SQLITE_READONLY")
                    or str(exc) == "attempt to write a readonly database"):
                raise Refused("PR grant authority is read-only; cannot record a stop") from exc
            raise
        current = latest_request(db, key, options.request_id)
        if (current and current["id"]) != (previous and previous["id"]):
            raise Refused("request already reserved by another invocation")
        if current and current["outcome"] == "succeeded":
            return receipt_result(current)
        if current and current["outcome"] in ("started", "unknown") and retry_head is None:
            raise Refused(f"action {current['id']} {current['outcome']}: request could not be confirmed")
        if options.head and options.head != head:
            raise Refused("PR head differs from the head supplied by the caller")
        receipt = db.execute(
            """INSERT INTO actions (pr, call, action, head, base, rulesets, classic_protection, at, outcome,
                                    request_key, intent_hash, body_hash, event, marker, author_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'started', ?, ?, ?, ?, ?, ?)""",
            (key, original["call"], action, head, base, json.dumps(rulesets), json.dumps(classic),
             now(), options.request_id, intent, body_hash, event, marker, author_id)).lastrowid

    try:
        host_id = host.submit(key, action, head, base, options, marker)
    except (HostError, AttributeError, KeyError, TypeError) as exc:
        outcome = "refused" if isinstance(exc, HostError) and exc.rejected else "unknown"
        detail = str(exc) if isinstance(exc, HostError) else "GitHub did not confirm the action"
        with write(db, busy_message=sent_receipt_busy(receipt, action)):
            db.execute("UPDATE actions SET outcome = ?, finished_at = ?, detail = ? WHERE id = ? AND outcome = 'started'",
                       (outcome, now(), detail, receipt))
        raise Refused(f"action {receipt} {outcome}: {detail}") from exc
    return finish(db, receipt, host_id, action)


def parser():
    parser = argparse.ArgumentParser(prog="fleet pr-grant", description=__doc__)
    cmds = parser.add_subparsers(dest="cmd", required=True)
    for verb in ("grant", "stop", "status", "log", "run", "resolve", "resolve-thread"):
        cmds.add_parser(verb).add_argument("pr", type=key_for)
    cmds.choices["grant"].add_argument("--call", required=True)
    resolver = cmds.choices["resolve"]
    resolver.add_argument("receipt", type=int)
    resolver.add_argument("--outcome", choices=("posted", "not-posted"), required=True)
    cmds.choices["resolve-thread"].add_argument("thread", metavar="THREAD_ID", help="its GraphQL node id (PRRT_...)")
    runner = cmds.choices["run"]
    runner.epilog = ("For a bypass-capable account, GitHub can accept a merge if a review is withdrawn "
                     "after eligibility was checked. The merge pins the commit, and GitHub exposes no "
                     "review-state precondition on the single-PR endpoint.")
    runner.add_argument("action", choices=ACTIONS)
    runner.add_argument("--request-id", required=True)
    runner.add_argument("--body-file", type=Path)
    runner.add_argument("--head")
    runner.add_argument("--comment-id", type=int)
    runner.add_argument("--event", choices=["COMMENT", "REQUEST_CHANGES"])
    runner.add_argument("--method", choices=["merge", "squash", "rebase"])
    return parser


# Exempt only code whose boundaries are clear without a Markdown parser.
FENCE = re.compile(r"^(`{3,}|~{3,})([^<]*)$")
INLINE_CODE = re.compile(r"([^`]*)(`+)([^`]+)\2([^`]*)")
MENTION = re.compile(r"@[\w-]")


def mention_line(body):
    lines = body.split("\n")
    start = next((i for i, line in enumerate(lines) if line.strip()), len(lines))
    if start == len(lines):
        return None
    visible = lines[:]
    fence = FENCE.fullmatch(lines[start])
    if fence and not (fence[1][0] == "`" and "`" in fence[2]):
        close = re.compile(rf"{fence[1][0]}{{{len(fence[1])},}}[ \t]*")
        end = next((i for i in range(start + 1, len(lines)) if close.fullmatch(lines[i])), None)
        if end is not None:
            visible[start:end + 1] = [""] * (end + 1 - start)
    elif (not any(line.strip() for line in lines[start + 1:])
          and not re.search(r"[\\<>|\[\]\t]", lines[start])
          and not lines[start].startswith("    ")):
        # A single text line without links, HTML or escaping cannot carry a
        # backtick span into a different block or an HTML attribute.
        span = INLINE_CODE.fullmatch(lines[start])
        if span:
            visible[start] = f"{span[1]} {span[4]}"
    return next((i for i, line in enumerate(visible, 1) if MENTION.search(unescape(line))), None)


def contains_mention(body):
    return mention_line(body) is not None


def validate_run(args):
    action = args.action
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", args.request_id):
        raise Refused("--request-id must contain 1–128 ASCII letters, digits or ._:-")
    if (action == "review") != (args.event is not None):
        raise Refused("--event is required for review and applies to review")
    if (action == "reply") != (args.comment_id is not None) or (args.comment_id is not None and args.comment_id < 1):
        raise Refused("--comment-id must be a positive integer and applies to reply")
    if (action == "merge") != (args.method is not None):
        raise Refused("--method is required for merge and applies to merge")
    if args.head is not None and not SHA.fullmatch(args.head):
        raise Refused("--head must be a full lowercase GitHub commit SHA")
    if action in ("review", "approve") and not args.head:
        raise Refused("--head is required for reviews and approvals")
    args.body = args.body_file.read_text(encoding="utf-8") if args.body_file else None
    if action in WRITES_BASE and args.body is not None:
        raise Refused("--body-file applies to comments, replies and reviews")
    if action in ("comment", "reply", "review") and not (args.body or "").strip():
        raise Refused("this action requires a nonempty --body-file")
    line = mention_line(args.body) if args.body else None
    if line:
        raise Refused(f"line {line} could send mention notifications. Remove the @ or use a closed top-level "
                      "code fence at the start of the body or inline code in a one-line body.")



def main(argv=None):
    args = parser().parse_args(argv)
    key = args.pr
    host = GitHub()
    try:
        if args.cmd == "run":
            validate_run(args)
        if args.cmd == "stop":
            print(json.dumps(stop(key)))
            return 0
        with connect_authority() as authority, closing(connect()) as db:
            if args.cmd == "grant":
                result = grant(db, authority, key, args.call, host)
            elif args.cmd == "run":
                result = run(db, authority, key, args, host)
            elif args.cmd == "resolve-thread":
                import fleet_pr_thread  # lazy: it uses this module
                result = fleet_pr_thread.run(db, authority, key, args.thread)
            elif args.cmd == "resolve":
                result = resolve(db, key, args)
            elif args.cmd == "status":
                row = db.execute("SELECT * FROM grants WHERE pr = ? ORDER BY rowid DESC LIMIT 1", (key,)).fetchone()
                result = grant_status(row, authority)
            else:
                rows = db.execute("SELECT * FROM actions WHERE pr = ? ORDER BY id", (key,))
                result = [dict(row, rulesets=json.loads(row["rulesets"]),
                               classic_protection=json.loads(row["classic_protection"] or "null")) for row in rows]
        print(json.dumps(result))
    except (ValueError, OSError, sqlite3.Error, AttributeError, KeyError, TypeError) as exc:
        print(f"pr-grant: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
