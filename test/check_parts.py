#!/usr/bin/env python3
"""Check that the parts of a split CI run add up to the whole suite, on every system.

    python3 test/check_parts.py DIR --expect Darwin=10 --expect Linux=26 [--result success] [--write-times DIR]

DIR holds the part.json files that `run_all.py --part I/N` wrote, at any depth. Exits 0 only if, for every --expect
SYSTEM=N, there is exactly one record for each part 1..N, every record is from this checkout's commit and discovered
the files this checkout discovers, and each of those files ran exactly once and passed. A record of a part that was
cut off (run_all.py saves one after every file, with "finished": false) is a problem of its own, whatever passed. --result is the parts' job
result from GitHub (needs.<job>.result): anything but success fails, so a failed, cancelled or skipped part is red even
if its record looks fine. The list of files comes from this checkout, never from the records.
--expect SYSTEM=N:FILE means that system's files are the names listed in FILE (one per line, # comments allowed), the
set its parts ran with `run_all.py --set FILE`, not the whole checkout. Plain SYSTEM=N keeps the whole checkout.
--write-times DIR writes DIR/ci_times.tsv from the Darwin records and DIR/ci_times_linux.tsv from the Linux records
(each only if that system has records), merged into the committed file (rows the run did not time keep their value), only when the check passes.
It also writes DIR/ci_test_times.tsv and DIR/ci_test_times_linux.tsv, one `<test id><TAB><secs>` per line, from the records'
"tests" maps (part.json, python 3.12+), merged the same way; a system whose records have no "tests" gets no such file.
run_all.py deals the tests of a slow python file to shards by those times. CI keeps the directory as the artifact ci-times, so
a refresh is: download it and commit the files into test/.
A FLAKY file (failed, then passed on run_all --retry-failed's one retry, #941) counts as passed and is listed as a
"check_parts: FLAKY" line, but a system with more than run_all.RETRY_MAX files that failed on their first run (FLAKY
plus not passed) across its parts fails: each part caps its own retries, so this caps the whole suite's.
Discovered files with no row in a system's committed times file are listed per system (a note, not a problem):
--part counts each as run_all.PART_DEFAULT_SECS, so a slow new file can make one part run long until they are refreshed.
"""
import argparse
import collections
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True
import run_all  # noqa: E402


def load(root):
    """-> (records, problems)"""
    records, bad = [], []
    for d, dirs, files in os.walk(root):
        dirs.sort()
        if "part.json" in files:
            p = os.path.join(d, "part.json")
            try:
                with open(p) as f:
                    r = json.load(f)
                for k, t in (("system", str), ("part", int), ("parts", int), ("commit", str), ("discovered", list),
                             ("assigned", list), ("results", list)):
                    if not isinstance(r[k], t):
                        raise ValueError(f"{k} is not a {t.__name__}")
                for x in r["results"]:
                    x["file"], x["status"], float(x["secs"])
                records.append(r)
            except (OSError, ValueError, KeyError, TypeError) as e:
                bad.append(f"{os.path.relpath(p, root)}: unreadable record ({e!r})")
    return records, bad


def problems(records, expect, files, commit, result="success", sets=None):
    """Every reason this run does not prove the whole suite passed. Empty means it does.
    sets maps a system to the files it must run when that is a subset of this checkout's files."""
    out = []
    sets = sets or {}
    all_files = files
    if result != "success":
        out.append(f"the parts' job result is {result!r}, not success: a part failed, was cancelled or was skipped")
    if not files:
        out.append("this checkout has no test files")
    if not commit:
        out.append("this checkout's commit is unknown")
    for s in sorted({r["system"] for r in records} - set(expect)):
        out.append(f"{s}: records from a system nobody expects")
    for system, n in sorted(expect.items()):
        mine = [r for r in records if r["system"] == system]
        files = sets.get(system, all_files)
        if system in sets:
            for f in sorted(set(files) - set(all_files)):
                out.append(f"{system}: the set names {f}, which is not in this checkout")
        have = collections.Counter(r["part"] for r in mine)
        for i in range(1, n + 1):
            if have[i] != 1:
                out.append(f"{system}: part {i} of {n} has {have[i]} records, not 1")
        for r in mine:
            who = f"{system} part {r['part']}"
            if r["parts"] != n or not 1 <= r["part"] <= n:
                out.append(f"{who}: is part {r['part']} of {r['parts']}, expected 1 to {n} of {n}")
            if r["commit"] != commit:
                out.append(f"{who}: ran commit {r['commit'] or 'unknown'}, not {commit}")
            if sorted(r["discovered"]) != sorted(files):
                diff = sorted(set(r["discovered"]) ^ set(files))
                out.append(f"{who}: discovered other files than this checkout: {', '.join(diff) or 'duplicates'}")
            if r.get("finished") is not True:  # saved after a file, not at the end: the part was cut off (#611)
                lists = [f"{what}: {', '.join(r[k])}" for what, k in (("still running", "unfinished"), ("never ran", "not_run"))
                         if r.get(k)]
                out.append("; ".join([f"{who}: was cut off after {len(r['results'])} of {len(r['assigned'])} files"] + lists))
            elif sorted(r["assigned"]) != sorted(x["file"] for x in r["results"]):
                diff = sorted(set(r["assigned"]) ^ {x["file"] for x in r["results"]})
                out.append(f"{who}: ran other files than it was given: {', '.join(diff) or 'duplicates'}")
        ran = collections.Counter(x["file"] for r in mine for x in r["results"])
        for f in sorted(set(files) | set(ran)):
            if f not in files:
                out.append(f"{system}: {f} ran but is not in " + ("the set" if system in sets else "this checkout"))
            elif ran[f] != 1:
                out.append(f"{system}: {f} ran {ran[f]} times, not once")
        for r in mine:
            for x in r["results"]:
                if x["status"] not in ("PASS", "FLAKY"):
                    out.append(f"{system}: {x['file']} is {x['status']} (part {r['part']})")
        first = sorted({x["file"] for r in mine for x in r["results"] if x["status"] != "PASS"})
        if len(first) > run_all.RETRY_MAX:
            out.append(f"{system}: {len(first)} files failed on their first run across the parts, more than "
                       f"{run_all.RETRY_MAX}: a real break, not flakiness ({', '.join(first)})")
    return out


def flaky(records):
    """-> sorted (system, file, part) of every FLAKY result: failed, then passed on its one retry (#941)."""
    return sorted((r["system"], x["file"], r["part"]) for r in records for x in r["results"] if x["status"] == "FLAKY")


def expect_arg(text):
    s, _, rest = text.partition("=")
    n, colon, path = rest.partition(":")
    if not s or not n.isdigit() or int(n) < 1 or (colon and not path):
        raise argparse.ArgumentTypeError(f"{text!r} is not SYSTEM=N or SYSTEM=N:FILE")
    return s, int(n), path or None


TIMES_FILES = (("Darwin", "ci_times.tsv"), ("Linux", "ci_times_linux.tsv"))
TEST_TIMES_FILES = (("Darwin", "ci_test_times.tsv"), ("Linux", "ci_test_times_linux.tsv"))


def write_times(outdir, records):
    """Write outdir/<file> for each system that has records: the committed rows, updated by this run's rows (new files
    added), with the header comments of the committed file."""
    os.makedirs(outdir, exist_ok=True)
    for system, name in TIMES_FILES:
        mine = [r for r in records if r["system"] == system]
        if not mine:
            continue
        committed = run_all.ci_times_path(system)
        try:
            with open(committed) as f:
                head = [line for line in f if line.startswith("#")]
        except OSError:
            head = []
        # merge: a run of a subset must not shrink the file, so rows this run did not time keep their committed value
        times = run_all.load_times(committed)
        times.update({x["file"]: x["secs"] for r in mine for x in r["results"]})
        with open(os.path.join(outdir, name), "w") as f:
            f.writelines(head + [f"{n}\t{times[n]:.1f}\n" for n in sorted(times)])
    write_test_times(outdir, records)


def write_test_times(outdir, records):
    """Like write_times, for per-test seconds: outdir/<file> for each system whose records carry "tests", the committed
    rows updated by this run's. A record without "tests" contributes nothing."""
    os.makedirs(outdir, exist_ok=True)
    for system, name in TEST_TIMES_FILES:
        new = {}
        for r in records:
            if r["system"] == system:
                new.update(r.get("tests") or {})
        if not new:
            continue
        committed = run_all.ci_test_times_path(system)
        try:
            with open(committed) as f:
                head = [line for line in f if line.startswith("#")]
        except OSError:
            head = []
        times = run_all.load_times(committed)
        times.update(new)
        with open(os.path.join(outdir, name), "w") as f:
            f.writelines(head + [f"{n}\t{times[n]:.2f}\n" for n in sorted(times)])


def untimed(files, system=None):
    """Files with no committed time on this system: each counts as PART_DEFAULT_SECS in the split."""
    times = run_all.load_times(run_all.ci_times_path(system))
    return [f for f in files if f not in times]


def main():
    ap = argparse.ArgumentParser(description="Check that a split CI run covered the whole suite once per system.")
    ap.add_argument("dir")
    ap.add_argument("--expect", type=expect_arg, action="append", required=True, metavar="SYSTEM=N[:FILE]")
    ap.add_argument("--result", default="success")
    ap.add_argument("--write-times", metavar="DIR")
    a = ap.parse_args()
    files = run_all.discover()
    expect = {s: n for s, n, _ in a.expect}
    sets = {s: run_all.load_set(p) for s, _, p in a.expect if p}
    records, bad = load(a.dir)
    bad += problems(records, expect, files, run_all.commit_id(), a.result, sets)
    for p in bad:
        print(f"check_parts: {p}")
    for system, f, part in flaky(records):
        print(f"check_parts: FLAKY {system}: {f} (part {part}) failed, then passed alone on its retry")
    for system, n in sorted(expect.items()):
        mine = sets.get(system, files)
        ran = [x for r in records if r["system"] == system for x in r["results"]]
        print(f"check_parts: {system}: {len({x['file'] for x in ran})} of {len(mine)} discovered files ran, in {n} parts")
        missing = untimed(mine, system)
        if missing:
            name = os.path.basename(run_all.ci_times_path(system))
            print(f"check_parts: note: {system}: {len(missing)} file(s) have no row in test/{name}, so --part counts each as "
                  f"{run_all.PART_DEFAULT_SECS:g} s: {', '.join(missing)}. Refresh it from this run's ci-times artifact.")
    print(f"check_parts: {'FAIL, ' + str(len(bad)) + ' problem(s)' if bad else 'PASS'}")
    if a.write_times and not bad:
        write_times(a.write_times, records)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
