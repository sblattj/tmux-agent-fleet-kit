#!/usr/bin/env python3
"""Tests for `fleet browse topics` (lib/fleet_browse.py, #392): sorts the human's own ungrouped tabs by topic, on demand.
No browser: FLEET_CDP_CLI is a stub with tabs in a JSON file, and it logs every call. Like the real browser (seen live on
cdp-toolkit 3.12.0), grouping a pinned tab unpins it. Temp homes only. Exit 1 on any FAIL."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
T = tempfile.mkdtemp(prefix="browsetopics.")
STUB = r'''
import json, os, sys
S = os.environ["STUB_DIR"]; P = S + "/tabs.json"
tool, a = sys.argv[1], json.loads(sys.argv[sys.argv.index("--json") + 1])
open(S + "/calls.log", "a").write(json.dumps([tool, a, os.environ.get("CDP_BASE"), os.environ.get("CDP_BROWSER")]) + "\n")
print("a note on stderr, not JSON", file=sys.stderr)
d = json.load(open(P)); tabs = d["tabs"]
def row(t): return {k: t[k] for k in ("tabId", "targetId", "index", "url", "title") if k in t}
def fail(m): print(json.dumps({"error": m}), file=sys.stderr); sys.exit(1)
if tool == "list_tab_groups":
    wins = []
    for w in sorted({t["win"] for t in tabs}):
        mine = [t for t in tabs if t["win"] == w]; gs = []
        for g in sorted({t["group"] for t in mine if t.get("group")}):
            gs.append(dict(d["groups"][str(g)], groupId=g, tabs=[row(t) for t in mine if t.get("group") == g]))
        un = [row(t) for t in mine if not t.get("group")]
        wins.append({"windowId": w, "tabCount": len(mine), "ungrouped": len(un), "groups": gs, "ungroupedTabs": un})
    print(json.dumps({"windows": wins}))
elif tool == "evaluate_script":
    if os.environ.get("STUB_PINNED") == "fail": fail("no worker")
    if os.environ.get("STUB_PINNED") == "odd": print("null"); sys.exit(0)
    print(json.dumps([t["tabId"] for t in tabs if t.get("pinned")]))
elif tool == "group_tabs":
    if a.get("title") == os.environ.get("STUB_FAIL_TITLE"): fail("no tab with tabId 1")
    sel = [t for t in tabs if t["tabId"] in a["tabIds"]]
    if len({t["win"] for t in sel}) > 1: fail("the selected tabs are in 2 windows")
    g = a.get("groupId")
    if g is None:
        g = d["next"]; d["next"] += 1; d["groups"][str(g)] = {"title": a.get("title", ""), "color": a.get("color", "grey")}
    for t in sel: t["group"] = g; t["pinned"] = False
    json.dump(d, open(P, "w")); print(json.dumps({"groupId": g, "windowId": sel[0]["win"], "moved": []}))
else: fail("unexpected tool " + tool)
'''
TOPICS = {"topics": [{"title": "Docs", "match": r"docs\.example|manual", "color": "blue"},
                     {"title": "Recipes", "match": "^https://food\\.example/"},
                     {"title": "Late", "match": "docs"}]}
FAILS = 0
N = 0


def t(label, ok, detail=""):
    global FAILS
    print(("PASS " if ok else "FAIL ") + label + ("" if ok else "  " + str(detail)[:600]))
    FAILS += 0 if ok else 1


def tab(i, url, title="x", win=1, **k):
    return dict({"tabId": i, "targetId": "T%d" % i, "index": i, "url": url, "title": title, "win": win}, **k)


class Box:
    def __init__(self, tabs, topics=TOPICS, groups=None):
        global N
        N += 1
        self.d = os.path.join(T, str(N))
        for s in ("art", "state", "cfg", "home"):
            os.makedirs(os.path.join(self.d, s))
        with open(self.d + "/stub.py", "w") as f:
            f.write(STUB)
        self.save("tabs.json", {"tabs": tabs, "groups": groups or {}, "next": 100})
        if topics is not None:
            self.save("cfg/tab-topics.json", topics)

    def save(self, name, v):
        with open(os.path.join(self.d, name), "w") as f:
            f.write(v if isinstance(v, str) else json.dumps(v))

    def run(self, *a, **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("CDP_", "FLEET_")) and k != "TMUX"}
        e.update(HOME=self.d + "/home", FLEET_STATE=self.d + "/state", FLEET_CONFIG_DIR=self.d + "/cfg",
                 CDP_ARTIFACT_DIR=self.d + "/art", STUB_DIR=self.d, FLEET_CDP_URL="http://127.0.0.1:1",
                 FLEET_CDP_CLI="%s %s/stub.py" % (sys.executable, self.d))
        e.update(env)
        p = subprocess.run([sys.executable, ROOT + "/lib/fleet_browse.py", "topics"] + list(a), env=e,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)
        return p.returncode, p.stdout

    def calls(self):
        try:
            with open(self.d + "/calls.log") as f:
                return [json.loads(x) for x in f]
        except OSError:
            return []

    def where(self):
        """tabId -> the title of its group, or None"""
        with open(self.d + "/tabs.json") as f:
            d = json.load(f)
        return {x["tabId"]: d["groups"][str(x["group"])]["title"] if x.get("group") else None for x in d["tabs"]}


def checks():
    now = int(time.time() * 1000)
    tabs = [tab(1, "https://docs.example/a"), tab(2, "https://shop.example/", "The Manual"), tab(3, "https://food.example/pie"),
            tab(4, "https://other.example/?u=https://food.example/"), tab(5, "https://docs.example/pinned", pinned=True),
            tab(6, "https://docs.example/agent"), tab(7, "https://docs.example/leased"),
            tab(8, "https://docs.example/mine", group=50), tab(9, "https://docs.example/w2", win=2),
            tab(10, "https://docs.example/old-lease"), tab(11, "https://docs.example/no-target")]
    del tabs[-1]["targetId"]
    b = Box(tabs, groups={"50": {"title": "Trip", "color": "red"}})
    b.save("art/origin-chrome-T6.json", {"backend": "chrome", "targetId": "T6", "label": "pid-1", "pid": 1, "createdAt": 0})
    for i, used in ((7, now), (10, now - 3600000)):
        b.save("art/lease-chrome-T%d.json" % i, {"backend": "chrome", "targetId": "T%d" % i, "nonce": "0" * 24, "label": "x",
                                                  "pid": os.getpid(), "createdAt": used, "lastUsedAt": used, "ttlMs": 900000})
    before = b.where()
    rc, out = b.run("--dry-run")
    t("dry run: exit 0, moves nothing, calls no group_tabs", rc == 0 and b.where() == before
      and not [c for c in b.calls() if c[0] == "group_tabs"], out)
    t("dry run: says what it would group", "would group" in out and "Docs" in out, out)
    rc, out = b.run()
    w = b.where()
    t("sorts by URL and by title, ignoring case", rc == 0 and w[1] == "Docs" and w[2] == "Docs" and w[3] == "Recipes", (out, w))
    t("^ anchors at the start of the URL: a tab that matches no topic stays", w[4] is None, w)
    t("a pinned tab stays pinned and ungrouped", w[5] is None, w)
    t("an agent's tab stays", w[6] is None, w)
    t("a tab with a live lease stays; an expired lease does not count", w[7] is None and w[10] == "Docs", w)
    t("a tab already in a group stays there", w[8] == "Trip", w)
    t("a tab with no target id stays (nothing says whose it is)", w[11] is None, w)
    g = [c[1] for c in b.calls() if c[0] == "group_tabs"]
    t("each window gets its own group; no call names a window or mixes two", w[9] == "Docs"
      and sorted(c["tabIds"] for c in g) == [[1, 2, 10], [3], [9]] and not any("windowId" in c for c in g), g)
    t("the topic's color is used", all(c.get("color") == "blue" for c in g if c["title"] == "Docs"), g)
    t("only list, the pinned read and group are ever called (no close, no ungroup)",
      {c[0] for c in b.calls()} <= {"list_tab_groups", "evaluate_script", "group_tabs"}, b.calls())
    t("every call acts on the browser FLEET_CDP_URL names",
      all(c[2:] == ["http://127.0.0.1:1", "chrome"] for c in b.calls()) and b.calls(), b.calls())
    n = len(g)
    rc, out = b.run()
    t("a second run moves nothing", rc == 0 and b.where() == w and len([c for c in b.calls() if c[0] == "group_tabs"]) == n, out)

    b = Box([tab(1, "https://docs.example/a", group=50), tab(2, "https://docs.example/b"), tab(3, "https://docs.example/c", win=2)],
            groups={"50": {"title": "Docs", "color": "red"}})
    rc, out = b.run()
    g = [c[1] for c in b.calls() if c[0] == "group_tabs"]
    t("joins the group of that name in the same window, and leaves its title and color alone", {"tabIds": [2], "groupId": 50} in g, g)
    t("does not pull a tab into another window's group", any(c["tabIds"] == [3] and "groupId" not in c for c in g), g)

    for how in ("fail", "odd"):
        b = Box([tab(1, "https://docs.example/a")])
        rc, out = b.run(STUB_PINNED=how)
        t("pinned tabs unreadable (%s): groups nothing, exit 1" % how, rc == 1 and "pinned" in out and b.where() == {1: None}, out)

    b = Box([tab(1, "https://docs.example/a"), tab(2, "https://food.example/b")])
    rc, out = b.run(STUB_FAIL_TITLE="Docs")
    t("one topic fails: WARN, the rest go on, exit 1", rc == 1 and "WARN" in out and b.where() == {1: None, 2: "Recipes"}, out)

    b = Box([tab(1, "https://docs.example/a")], topics=None)
    rc, out = b.run()
    t("no config file: names the file, asks the browser nothing", rc == 0 and "tab-topics.json" in out and not b.calls(), out)
    for label, bad in (("not JSON", "{"), ("not an object", []), ("no topics list", {}), ("no match", {"topics": [{"title": "A"}]}),
                       ("an empty title", {"topics": [{"title": "", "match": "a"}]}),
                       ("a bad regex", {"topics": [{"title": "A", "match": "("}]}),
                       ("a bad color", {"topics": [{"title": "A", "match": "a", "color": "beige"}]})):
        b = Box([tab(1, "https://docs.example/a")], topics=bad)
        rc, out = b.run()
        t("config with %s: FAIL, asks the browser nothing" % label, rc == 1 and "tab-topics.json" in out
          and "Traceback" not in out and not b.calls(), out)
    b = Box([tab(1, "https://docs.example/a")])
    rc, out = b.run("--dryrun")
    t("a mistyped flag is refused before anything moves", rc == 2 and not b.calls(), out)
    b = Box([tab(1, "https://docs.example/a")])
    rc, out = b.run(CDP_BASE="http://127.0.0.1:2")
    t("two different browsers configured: refuses (#379)", rc == 1 and not b.calls(), out)
    with open(ROOT + "/docs/tab-topics.example.json") as f:
        b = Box([tab(1, "https://docs.example.com/guide")], topics=f.read())
    rc, out = b.run()
    t("docs/tab-topics.example.json is a working config", rc == 0 and b.where()[1], out)


class BrowseTopics(unittest.TestCase):
    def test_topics(self):
        self.addCleanup(shutil.rmtree, T, ignore_errors=True)
        checks()
        self.assertEqual(FAILS, 0, "see the FAIL lines above")


if __name__ == "__main__":
    unittest.main()
