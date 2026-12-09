#!/usr/bin/env python3
"""Check that the parts of a split CI run add up to the whole suite, on every system.

    python3 test/check_parts.py DIR --expect Darwin=5 --expect Linux=8 [--result success] [--write-times FILE]

DIR holds the part.json files that `run_all.py --part I/N` wrote, at any depth. Exits 0 only if, for every --expect
SYSTEM=N, there is exactly one record for each part 1..N, every record is from this checkout's commit and discovered
the files this checkout discovers, and each of those files ran exactly once and passed. --result is the parts' job
result from GitHub (needs.<job>.result): anything but success fails, so a failed, cancelled or skipped part is red even
if its record looks fine. The list of files comes from this checkout, never from the records.
--write-times makes a new test/ci_times.tsv from the Darwin records, only when the check passes. CI keeps that file as
the artifact ci-times, so a refresh is: download it and commit it as test/ci_times.tsv.
Discovered files with no row in test/ci_times.tsv are listed (a note, not a problem): --part counts each as
run_all.PART_DEFAULT_SECS, so a slow new file can make one part run long until the times are refreshed.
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


def problems(records, expect, files, commit, result="success"):
    """Every reason this run does not prove the whole suite passed. Empty means it does."""
    out = []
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
            if sorted(r["assigned"]) != sorted(x["file"] for x in r["results"]):
                diff = sorted(set(r["assigned"]) ^ {x["file"] for x in r["results"]})
                out.append(f"{who}: ran other files than it was given: {', '.join(diff) or 'duplicates'}")
        ran = collections.Counter(x["file"] for r in mine for x in r["results"])
        for f in sorted(set(files) | set(ran)):
            if f not in files:
                out.append(f"{system}: {f} ran but is not in this checkout")
            elif ran[f] != 1:
                out.append(f"{system}: {f} ran {ran[f]} times, not once")
        for r in mine:
            for x in r["results"]:
                if x["status"] != "PASS":
                    out.append(f"{system}: {x['file']} is {x['status']} (part {r['part']})")
    return out


def expect_arg(text):
    s, _, n = text.partition("=")
    if not s or not n.isdigit() or int(n) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not SYSTEM=N")
    return s, int(n)


def write_times(path, records):
    with open(run_all.CI_TIMES) as f:
        head = [line for line in f if line.startswith("#")]
    times = {x["file"]: x["secs"] for r in records if r["system"] == "Darwin" for x in r["results"]}
    with open(path, "w") as f:
        f.writelines(head + [f"{n}\t{times[n]:.1f}\n" for n in sorted(times)])


def untimed(files):
    """Discovered files with no committed time: each counts as PART_DEFAULT_SECS in the split."""
    times = run_all.load_times(run_all.CI_TIMES)
    return [f for f in files if f not in times]


def main():
    ap = argparse.ArgumentParser(description="Check that a split CI run covered the whole suite once per system.")
    ap.add_argument("dir")
    ap.add_argument("--expect", type=expect_arg, action="append", required=True, metavar="SYSTEM=N")
    ap.add_argument("--result", default="success")
    ap.add_argument("--write-times", metavar="FILE")
    a = ap.parse_args()
    files = run_all.discover()
    records, bad = load(a.dir)
    bad += problems(records, dict(a.expect), files, run_all.commit_id(), a.result)
    for p in bad:
        print(f"check_parts: {p}")
    for system, n in sorted(dict(a.expect).items()):
        ran = [x for r in records if r["system"] == system for x in r["results"]]
        print(f"check_parts: {system}: {len({x['file'] for x in ran})} of {len(files)} discovered files ran, in {n} parts")
    missing = untimed(files)
    if missing:
        print(f"check_parts: note: {len(missing)} file(s) have no row in test/ci_times.tsv, so --part counts each as "
              f"{run_all.PART_DEFAULT_SECS:g} s: {', '.join(missing)}. Refresh it from this run's ci-times artifact.")
    print(f"check_parts: {'FAIL, ' + str(len(bad)) + ' problem(s)' if bad else 'PASS'}")
    if a.write_times and not bad:
        write_times(a.write_times, records)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
