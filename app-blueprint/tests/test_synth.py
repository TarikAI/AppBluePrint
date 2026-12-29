"""W2-SY: study synth, study check and study adopt (contract 6.11 to 6.13): triggers to candidates, the merge that
keeps edits, the judgement of behaviours, the copied-text check against attempts to get round it, the exact mapping
into features and unknowns, every write under the state lock with injected failures, and damaged input of every shape.

The records come from studies these tests make through the engine with a stand-in lane; no lane module is used.
"""
import argparse
import ast
import contextlib
import copy
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import support as S

import fixtures_text as FT
import test_evidence as TE
from bp import core, evidence, validate
from bp import plan as bplan
from bp.core import BlueprintError
from bp.study import adopt, engine, safety, synth

from test_study_core import FIVE_MIB, TempProject, leaks, machine_strings, project_text

SOURCES = [S.PACKAGE / "study/synth.py", S.PACKAGE / "study/adopt.py"]
INVISIBLE = "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180f\u2065\u2800\u3164\ufe00\ufe0f\uffa0\ufff0\U000e0041\U000e0100\U000e01ef"
LICENCE = "The vendor's licence allows analysis."
COPY = "Tap the shutter to photograph a defect, then assign it to a trade"  # a line of the studied app
OWN = "A snag gets a number"  # words of the author


def roster(*ids):
    return [{"id": i, "name": i, "kind": "human"} for i in ids]


class Lane:
    """A stand-in lane: emits the facts it is given, each about one file of the target."""
    LANE, KINDS = "source", {}

    def __init__(self, facts):
        self.facts = facts

    def detect(self, path):
        return True

    def run(self, target, em, opts):
        for f in self.facts:
            rel = f.get("path", "a.txt" if target.kind == "folder" else ".")
            digest = target.digest_of(rel, target.read(rel, safety.LIMITS["textBytes"])) if rel else None
            em.emit(f["kind"], f["key"], f.get("claim", "A fact."), path=rel, digest=digest, data=f.get("data"),
                    excerpt=f.get("excerpt"))


def peak_mib():
    """The most memory this process has had, in MiB."""
    if os.name != "nt":
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // (1024 if sys.platform != "darwin" else 1024 ** 2)
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (n, ctypes.c_size_t) for n in ("peak", "now", "a", "b", "c", "d", "e", "f")]
    found = Counters(cb=ctypes.sizeof(Counters))
    ctypes.windll.kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    ask = ctypes.windll.psapi.GetProcessMemoryInfo
    ask.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not ask(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(found), found.cb):
        raise OSError("no memory figures")
    return found.peak >> 20


def fact(kind, key, **kw):
    return dict(kw, kind=kind, key=key)


class Base(TempProject):
    def setUp(self):
        super().setUp()
        self.app = self.tmp / "vendor"
        self.put("a.txt", "one\n", self.app)
        self.put("b.txt", "two\n", self.app)
        self.plan()

    def plan(self, **kw):
        """A plan that passes validate, with these sections replaced."""
        plan = dict({"version": 2, "app": {"name": "T"}, "files": [], "roster": roster("lead", "dev"),
                     "phases": [{"id": "P1", "name": "Skeleton", "goal": "g", "exit": "e"}]}, **kw)
        self.plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        return plan

    @property
    def plan_path(self):
        return self.root / ".blueprint/blueprint.json"

    def read_plan(self):
        return json.loads(self.plan_path.read_text(encoding="utf-8"))

    def make(self, facts, sid="S-app", own=False, target=None, replace=False):
        """A study of the vendor's folder (or of the target given) with these facts; {(kind, key): id}."""
        how = {"own": True} if own else {"authorization": LICENCE}
        engine.run_study(self.root, "source", target or self.app, study_id=sid, lanes=[Lane(facts)], replace=replace,
                         **how)
        return {(r["kind"], r["key"]): r["id"] for r in evidence.load(self.root, sid)}

    def beh_path(self, sid="S-app"):
        return self.root / ".blueprint/studies" / sid / "behaviours.json"

    def write(self, *items, sid="S-app"):
        self.beh_path(sid).write_text(json.dumps({"study": sid, "behaviours": list(items)}), encoding="utf-8")

    def read(self, sid="S-app"):
        return json.loads(self.beh_path(sid).read_text(encoding="utf-8"))["behaviours"]

    def beh(self, bid="B-one", **kw):
        out = {"id": bid, "area": "snags", "title": "Log a snag", "when": "A user saves a snag", "then": OWN,
               "trigger": {"kind": "endpoint", "key": "POST /snags"}, "basis": "observed", "uncertainty": "low",
               "evidence": [self.ev], "status": "reviewed"}
        out.update(kw)
        return {k: v for k, v in out.items() if v is not None}

    def seed(self, own=False, **kw):
        """One study with one fact, its id in self.ev."""
        self.ev = self.make([fact("source.route", "POST /snags", excerpt=COPY)], own=own, **kw)[
            "source.route", "POST /snags"]

    def run_cmd(self, sub, sid="S-app", **kw):
        """(exit code, data) of the command run in this process with --json."""
        args = argparse.Namespace(study=sid, json=True, cmd="study " + sub, resolvers={})
        if sub == "adopt":
            args.owner, args.milestone, args.behaviour, args.write = "lead", None, [], False
        for k, v in kw.items():
            setattr(args, k, v)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = (adopt if sub == "adopt" else synth).command(sub, args, self.root)
        self.out = out.getvalue()
        return code or 0, json.loads(self.out)["data"] if args.json else self.out

    def check(self, *items, **kw):
        if items:
            self.write(*items)
        code, data = self.run_cmd("check", **kw)
        self.assertEqual(code, 1 if data["errors"] else 0)
        return data

    def codes(self, *items):
        return [e["code"] for e in self.check(*items)["errors"]]

    def adopt(self, *items, **kw):
        if items:
            self.write(*items)
        return self.run_cmd("adopt", **kw)[1]

    def refused(self, error, code, fn, *args, **kw):
        with self.assertRaises(BlueprintError) as cm, contextlib.redirect_stderr(io.StringIO()):
            fn(*args, **kw)
        self.assertEqual((cm.exception.error, cm.exception.code), (error, code), cm.exception.message)
        self.assertTrue(cm.exception.next)
        return cm.exception

    def snapshot(self):
        base = self.root / ".blueprint"
        return {p.relative_to(base).as_posix(): p.read_bytes() for p in sorted(base.rglob("*"))
                if p.is_file() and p.name != "state.lock"}

    def assert_valid(self):
        found = validate.validate_findings(bplan.load_plan(self.root), root=self.root)
        self.assertEqual([f["message"] for f in found if f["level"] == "error"], [])


# ------------------------------------------------------------------------------------------------ synth

TRIGGERS = [  # evidence kind, key, trigger kind, area, when (6.12 steps 1 to 3)
    ("source.route", "GET /snags/{id}", "route", "snags", "A client sends GET /snags/{id}"),
    ("source.route", "ANY /api/v2/{tenant}/orders", "route", "orders", "A client sends ANY /api/v2/{tenant}/orders"),
    ("source.route", "GET /", "route", "root", "A client sends GET /"),
    ("source.route", "GET /v1x/{id}", "route", "v1x", "A client sends GET /v1x/{id}"),
    ("web.route", "/login", "route", "login", "The user opens /login"),
    ("web.endpoint", "POST api.example.test/v1/pay", "endpoint", "pay",
     "A client sends POST api.example.test/v1/pay"),
    ("web.api-call", "ANY /v2/basket", "endpoint", "basket", "A client sends ANY /v2/basket"),
    ("data.endpoint", "GET /api/{id}", "endpoint", "root", "A client sends GET /api/{id}"),
    ("data.endpoint", "query orders", "endpoint", "general", "A client sends query orders"),
    ("data.rpc", "Snags.List", "endpoint", "general", "A client sends Snags.List"),
    ("mobile.endpoint", "https://api.example.test/v3/trades", "endpoint", "trades",
     "A client sends https://api.example.test/v3/trades"),
    ("mobile.screen", "org.example.SnagDetailActivity", "screen", "snag", "The user opens the SnagDetail screen"),
    ("mobile.screen", "org.example.Activity", "screen", "activity", "The user opens the Activity screen"),
    ("mobile.screen", "HTMLViewController", "screen", "html", "The user opens the HTML screen"),
    ("mobile.screen", "Activity", "screen", "activity", "The user opens the Activity screen"),
    ("mobile.deeplink", "https://example.test/invite/x", "deeplink", "invite",
     "The app is opened with a link to https://example.test/invite/x"),
    ("mobile.deeplink", "snag://open", "deeplink", "open", "The app is opened with a link to snag://open"),
    ("desktop.protocol", "snagdesk", "deeplink", "general", "The app is opened with a link to snagdesk://"),
    ("desktop.ipc", "files:save", "ipc", "files", 'The renderer invokes IPC channel "files:save"'),
    ("desktop.ipc", "sync.start:now", "ipc", "sync", 'The renderer invokes IPC channel "sync.start:now"'),
    ("source.route", "GET /V2/lists", "route", "lists", "A client sends GET /V2/lists"),
    ("source.route", "GET /v/lists", "route", "v", "A client sends GET /v/lists"),
    ("source.route", "GET /v\u00b2/lists", "route", "v\u00b2", "A client sends GET /v\u00b2/lists"),
    ("source.route", "GET /b2/lists", "route", "b2", "A client sends GET /b2/lists"),
    ("source.route", "GET /{a/lists", "route", "{a", "A client sends GET /{a/lists"),
    ("source.route", "GET /a}/lists", "route", "a}", "A client sends GET /a}/lists"),
    ("source.route", "GET /go/http://x/y", "route", "go", "A client sends GET /go/http://x/y"),
    ("web.api-call", "GET https://api.example.test", "endpoint", "general",
     "A client sends GET https://api.example.test"),
    ("web.api-call", "GET api.example.test//cdn/x", "endpoint", "cdn", "A client sends GET api.example.test//cdn/x"),
    ("web.api-call", "/snags", "endpoint", "snags", "A client sends /snags"),
    ("web.api-call", "GET box:/a/b", "endpoint", "a", "A client sends GET box:/a/b"),
    ("web.api-call", "GET http:///x", "endpoint", "x", "A client sends GET http:///x"),
    ("mobile.screen", "HTMLList", "screen", "html", "The user opens the HTMLList screen"),
    ("mobile.screen", "ABc", "screen", "a", "The user opens the ABc screen"),
    ("mobile.screen", "ABcD", "screen", "a", "The user opens the ABcD screen"),
    ("mobile.screen", "XxY", "screen", "xx", "The user opens the XxY screen"),
    ("mobile.screen", "$", "screen", "general", "The user opens the $ screen"),
    ("mobile.screen", "org/example/Snag$ListFragment", "screen", "list", "The user opens the List screen"),
    ("mobile.screen", "_snagList", "screen", "snag", "The user opens the _snagList screen"),
    ("mobile.screen", "ScreenA", "screen", "screen", "The user opens the ScreenA screen"),
    ("mobile.screen", "MapHTML", "screen", "map", "The user opens the MapHTML screen"),
    ("mobile.deeplink", "snag://", "deeplink", "general", "The app is opened with a link to snag://"),
    ("mobile.deeplink", "snag://open/c://d", "deeplink", "c:", "The app is opened with a link to snag://open/c://d"),
    ("desktop.ipc", "save", "ipc", "save", 'The renderer invokes IPC channel "save"'),
    ("desktop.ipc", ":save", "ipc", "general", 'The renderer invokes IPC channel ":save"'),
    ("desktop.ipc", "app://save/x", "ipc", "app", 'The renderer invokes IPC channel "app://save/x"'),
    ("source.entry", "/snag", "command", "general", "The user runs the command /snag"),
    ("source.entry", "bin/snag.js", "command", "general", "The user runs the command bin/snag.js"),
]


class SynthTest(Base):
    def test_every_trigger_row(self):
        for kind, key, trigger, area, when in TRIGGERS:
            with self.subTest(key=key):
                rec = evidence.make_record("S-app", kind, key, "A fact.", "observed",
                                           {"artifact": ".", "path": None, "digest": None}, {"via": "bin"},
                                           by="tool:source@1")
                self.assertEqual((synth.area_of(trigger, key), synth.when_of(trigger, key)), (area, when))
                (b,), left = synth.candidates(self.root, "S-app", [rec])
                digest = core.sha256_bytes(f"S-app|{trigger}|{key}".encode())[len("sha256:"):]
                self.assertEqual((b, left), ({
                    "id": "B-" + digest[:12], "area": area, "title": key, "when": when, "then": "",
                    "trigger": {"kind": trigger, "key": key}, "basis": "inferred", "uncertainty": "high",
                    "uncertaintyNote": "Written by synth from the trigger only; the agent must state the result.",
                    "evidence": [rec["id"]], "status": "candidate"}, 0))

    def test_a_screen_named_by_what_it_shows(self):
        """9.1: no text of the screen in a behaviour. The place in the flow names it, else the id of the record."""
        def step(n, screen):
            return fact("flow.step", f"{n} click button 'Go'", data={"screen": screen, "next": None})
        ids = self.make([fact("flow.screen", COPY, excerpt=COPY), fact("flow.screen", "Lost", excerpt="Lost"),
                         step(12, COPY), step(3, COPY), step(4, "Other"), fact("flow.step", "x click", data=5),
                         fact("flow.step", "1 click", data={"screen": None})])
        self.assertEqual(self.run_cmd("synth")[1]["added"], 2)
        got = {b["trigger"]["key"]: b for b in self.read()}
        lone, nth = ids["flow.screen", "Lost"], ids["flow.step", "3 click button 'Go'"]
        self.assertEqual(set(got), {"step 3", lone})
        self.assertEqual({k: got["step 3"][k] for k in ("area", "title", "when", "trigger", "evidence")}, {
            "area": "general", "title": "The screen in step 3", "when": "The user reaches the screen in step 3",
            "trigger": {"kind": "screen", "key": "step 3"}, "evidence": sorted([ids["flow.screen", COPY], nth])})
        self.assertEqual((got[lone]["title"], got[lone]["when"], got[lone]["evidence"]),
                         (f"The screen of {lone}", f"The user reaches the screen of {lone}", [lone]))
        self.assertNotIn("shutter", self.beh_path().read_text(encoding="utf-8"))
        self.assertEqual(self.check()["errors"], [])
        self.assertEqual(self.run_cmd("synth")[1], {"added": 0, "kept": 2, "leftOut": 0})  # the same id each time

    def test_one_identifier_among_the_records_of_a_trigger_names_it(self):
        for kinds in (("mobile.screen", "flow.screen"), ("flow.screen", "mobile.screen")):
            recs = [{"id": f"ev-{n}", "kind": k, "key": "SnagList"} for n, k in enumerate(kinds)]
            (b,), _ = synth.candidates(self.root, "S-app", recs)
            self.assertEqual((b["title"], b["evidence"]), ("SnagList", ["ev-0", "ev-1"]))

    def test_which_record_is_a_step_that_shows_the_screen(self):
        def rec(n, kind, key, data):
            return {"id": f"ev-{n}", "kind": kind, "key": key, "data": data}
        shows = {"screen": "Home"}
        self.assertEqual(synth._step_of([rec(1, "web.flag", "1 a", shows), rec(2, "flow.step", "2 a", ["screen"]),
                                         rec(3, "flow.step", "x a", shows), rec(4, "flow.step", "\u00b2 a", shows),
                                         rec(5, "flow.step", "\u0663 a", shows), rec(6, "flow.step", "0000001 a", shows),
                                         rec(7, "flow.step", "123456 a", shows)], "Home"), (123456, "ev-7"))

    def test_what_is_no_trigger(self):
        ids = self.make([fact("source.entry", "server.js", data={"via": "main"}), fact("source.env", "TOKEN"),
                         fact("web.page", "example.test/")])
        self.assertEqual(len(ids), 3)
        self.assertEqual(self.run_cmd("synth"), (0, {"added": 0, "kept": 0, "leftOut": 0}))
        self.assertFalse(self.beh_path().exists())
        for data in ("bin", ["via"], None):
            self.assertEqual(synth.candidates(self.root, "S-app", [{"kind": "source.entry", "key": "x", "id": "ev-1",
                                                                    "data": data}]), ([], 0))

    def test_what_a_trace_was_seeded_with(self):
        for key, want in (("GET /a/:id -> x.js", "GET /a/{id}"), ("/a/:id -> x.js", "/a/{id}"), ("a.js -> x.js", None),
                          ("/a -> b -> c", "/a")):
            self.assertEqual(synth._seed_of(key), want)
        ids = self.make([fact("web.endpoint", "GET /a"), fact("trace.file", "/a -> a.txt")])
        got = synth.candidates(self.root, "S-app", evidence.load(self.root, "S-app"))[0]
        self.assertEqual([b["evidence"] for b in got], [[ids["web.endpoint", "GET /a"]]])  # only a route has methods
        recs = [{"kind": k, "key": key, "id": i} for k, key, i in (("source.route", "GET a", "ev-1"),
                                                                   ("source.env", "a", "ev-2"))]
        self.assertEqual(synth.candidates(self.root, "S-app", recs)[0][0]["evidence"], ["ev-1"])

    def test_records_that_share_the_key_are_cited(self):
        ep, route = "POST example.test/snags", "GET /snags/{id}"
        ids = self.make([fact("web.endpoint", ep), fact("web.payload-shape", ep + " request"),
                         fact("web.payload-shape", ep + " response"), fact("web.auth-step", ep),
                         fact("web.payload-shape", "POST example.test/other request"),
                         fact("source.route", route), fact("source.route", route, path="b.txt"),
                         fact("source.route", "PUT /snags/{id}"),
                         fact("trace.file", "GET /snags/:id -> a.txt"), fact("trace.file", "/snags/{id} -> b.txt"),
                         fact("trace.file", "someSymbol -> b.txt")])
        self.run_cmd("synth")
        got = {b["trigger"]["key"]: b["evidence"] for b in self.read()}
        self.assertEqual(sorted(got), ["GET /snags/{id}", "POST example.test/snags", "PUT /snags/{id}"])
        self.assertEqual(got[ep], sorted(ids[k] for k in ids if k[1].startswith(ep)))
        recs = evidence.load(self.root, "S-app")
        self.assertEqual(got[route], sorted(r["id"] for r in recs if r["key"] in
                                            (route, "GET /snags/:id -> a.txt", "/snags/{id} -> b.txt")))
        self.assertEqual(len(got[route]), 4)
        self.assertEqual(got["PUT /snags/{id}"], sorted([ids["source.route", "PUT /snags/{id}"],
                                                         ids["trace.file", "/snags/{id} -> b.txt"]]))

    def test_superseded_records_are_left_out(self):
        self.make([fact("source.route", "GET /old"), fact("source.route", "GET /new")])
        path = self.root / ".blueprint/studies/S-app/evidence.jsonl"
        recs = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
        for value, count in ((True, 1), ("true", 2), (1, 2)):  # only exactly true
            text = "".join(json.dumps(dict(r, superseded=value) if r["key"] == "GET /old" else r) + "\n" for r in recs)
            path.write_text(text, encoding="utf-8")
            self.assertEqual(len(synth.candidates(self.root, "S-app", evidence.load(self.root, "S-app"))[0]), count)

    def test_the_merge_adds_and_never_changes(self):
        self.make([fact("source.route", "GET /b"), fact("source.route", "GET /a")])
        self.assertEqual(self.run_cmd("synth")[1], {"added": 2, "kept": 0, "leftOut": 0})
        self.assertEqual([b["title"] for b in self.read()], ["GET /a", "GET /b"])
        self.assertEqual(self.beh_path().read_bytes(),
                         evidence.dump_json({"study": "S-app", "behaviours": self.read()}).encode("utf-8"))
        first = self.read()[0]
        mine = dict(first, then="Edited.", odd={"x": [1]})
        others = [mine, 5, None, {"id": ["x"]}, {"id": "B-own", "area": "zz"}, {"area": 3, "trigger": "x"}]
        self.write(*others)  # the second candidate is gone: a deletion by hand comes back, an edit stays
        self.assertEqual(self.run_cmd("synth")[1], {"added": 1, "kept": 1, "leftOut": 0})
        got = self.read()
        for b in others:
            self.assertIn(b, got)
        self.assertEqual(len(got), len(others) + 1)
        before = self.snapshot()
        self.write(*others[:1], *got[-1:])
        self.run_cmd("synth")
        settled = self.beh_path().read_bytes()
        self.assertEqual(self.run_cmd("synth")[1]["added"], 0)
        self.assertEqual(self.beh_path().read_bytes(), settled)  # nothing to add: not rewritten
        self.assertEqual(set(self.snapshot()), set(before))

    def test_the_order_of_6_11(self):
        keys = [("a", "route", "k", "B-2"), ("a", "route", "k", "B-1"), ("a", "route", "j", "B-3"),
                ("a", "endpoint", "z", "B-4"), ("b", "command", "a", "B-0")]
        items = [{"id": i, "area": a, "trigger": {"kind": k, "key": x}} for a, k, x, i in keys]
        self.assertEqual([b["id"] for b in synth.merge(items, [])[0]], ["B-4", "B-3", "B-1", "B-2", "B-0"])

    def test_keys_that_cannot_be_stored_are_left_out_and_counted(self):
        def rec(kind, key, n):
            return {"id": "ev-%016x" % n, "kind": kind, "key": key, "source": {}}
        home = str(self.root / "cli.js")
        bad = [rec("source.route", "GET /" + FT.SECRETS["aws-key"], 1), rec("source.route", "GET /a\x1b[2J", 2),
               rec("source.route", "GET /" + "x" * 200, 3), rec("source.route", "  ", 4),
               dict(rec("source.entry", home, 5), data={"via": "bin"}), rec("mobile.screen", home, 6)]
        got, left = synth.candidates(self.root, "S-app", bad + [rec("source.route", "GET /ok", 7)])
        self.assertEqual(([b["title"] for b in got], left), (["GET /ok"], 6))
        for size, left in ((200, 0), (201, 1)):
            key = "GET /" + "x" * (size - 5)
            self.assertEqual(synth.candidates(self.root, "S-app", [rec("source.route", key, 1)])[1], left)
        for key, left in ((f"GET {self.root.as_posix()}/x", 1), ("GET /users/me", 0), ("POST /etc/hosts", 0),
                          ("GET amqp://bob:hunter2secret" + "@mq.example.test/x", 1)):
            self.assertEqual(synth.candidates(self.root, "S-app", [rec("source.route", key, 1)])[1], left, key)
        cuts = []
        with mock.patch.object(evidence, "machine_path", lambda root, text, cut: cuts.append(cut)):
            for size in (199, 200):
                synth.candidates(self.root, "S-app", [rec("source.route", "x" * size, 1)])
        self.assertEqual(cuts, [False, True])  # a key of the full length may be the start of a longer one
        self.make([fact("source.route", "GET /a"), fact("source.route", "GET /b\x1b[2J")])
        with mock.patch.object(synth, "_usable_key", lambda root, key: key == "GET /a"):
            self.assertIn("1 triggers left out: their keys cannot be stored", self.run_cmd("synth", json=False)[1])
        self.beh_path().unlink()
        with mock.patch.object(synth, "_usable_key", lambda *a: True):
            self.assertNotIn("left out", self.run_cmd("synth", json=False)[1])

    def test_two_runs_give_the_same_bytes(self):
        facts = [fact(k, key, data={"via": "bin"}) for k, key, *_ in TRIGGERS]
        out = []
        for order in (facts, facts[::-1]):
            self.make(order, replace=bool(out))
            with contextlib.suppress(FileNotFoundError):
                self.beh_path().unlink()
            self.run_cmd("synth")
            out.append(self.beh_path().read_bytes())
        self.assertEqual(*out)
        self.assertNotIn(b"\r", out[0])

    def test_damage_and_links_change_nothing(self):
        self.make([fact("source.route", "GET /a")])
        for text in ("{nope", "[]", '{"behaviours": {}}', '{"behaviours": [NaN]}', '{"behaviours": ["\\ud800"]}',
                     "[" * 100000):
            self.beh_path().write_text(text, encoding="utf-8")
            for sub in ("synth", "check", "adopt"):
                self.refused("bad-study", 1, self.run_cmd, sub)
            with mock.patch.object(synth, "candidates", side_effect=AssertionError("work before the refusal")):
                self.refused("bad-study", 1, self.run_cmd, "synth")
            self.assertEqual(self.beh_path().read_text(encoding="utf-8"), text)
        self.refused("study-not-found", 1, self.run_cmd, "synth", sid="S-none")
        self.refused("study-not-found", 1, self.run_cmd, "check", sid="../x")
        with mock.patch.object(safety, "is_link", lambda p: Path(p).name == "studies"):
            self.beh_path().unlink()
            self.refused("write-failed", 1, self.run_cmd, "synth")
        self.assertFalse(self.beh_path().exists())

    def test_the_write_is_atomic_and_held(self):
        self.make([fact("source.route", "GET /a")])
        self.write(self.beh_like())
        before = self.snapshot()
        real, seen = os.replace, []

        def held(src, dst):
            seen.append(core._holding(self.root))
            return real(src, dst)
        for error in (OSError(28, "no space"), KeyboardInterrupt()):
            for name in ("bp.evidence.open", "os.replace"):
                with mock.patch(name, side_effect=error, create=True), \
                        self.assertRaises((BlueprintError, KeyboardInterrupt)) as cm:
                    synth_items = [{"id": "B-x"}]
                    with core.state_lock(self.root):
                        evidence.write_text(self.beh_path(), json.dumps(synth_items))
                self.assertEqual(self.snapshot(), before)
        with mock.patch("os.replace", side_effect=OSError(28, "no space")):
            self.refused("write-failed", 1, self.run_cmd, "synth")
        with mock.patch("os.replace", side_effect=KeyboardInterrupt()), self.assertRaises(KeyboardInterrupt):
            self.run_cmd("synth")
        self.assertEqual(self.snapshot(), before)
        self.assertIsNotNone(cm.exception)
        with mock.patch("os.replace", held):
            self.run_cmd("synth")
        self.assertEqual(seen, [True])

    @staticmethod
    def beh_like():
        return {"id": "B-kept", "area": "a"}

    def test_an_edit_made_before_the_lock_is_kept_and_replaced_evidence_is_read_again(self):
        self.make([fact("source.route", "GET /a")])
        real = core.state_lock
        calls = []

        def slow(root):
            calls.append(1)
            if len(calls) == 1:  # another command: a new study of the app, and an edit, between reading and the lock
                with mock.patch.object(core, "state_lock", real):
                    self.make([fact("source.route", "GET /b")], replace=True)
                self.write(self.beh_like())
            return real(root)
        with mock.patch.object(core, "state_lock", slow):
            self.assertEqual(self.run_cmd("synth")[1]["added"], 1)
        got = {b["id"]: b for b in self.read()}
        self.assertIn("B-kept", got)
        self.assertEqual([b["title"] for b in got.values() if "title" in b], ["GET /b"])

        def always(root):
            os.utime(self.root / ".blueprint/studies/S-app/evidence.jsonl", ns=(len(calls) * 10 ** 9,) * 2)
            calls.append(1)
            return real(root)
        with mock.patch.object(core, "state_lock", always):
            self.refused("state-busy", 1, self.run_cmd, "synth")

    def test_two_synths_at_once(self):
        self.make([fact("source.route", f"GET /r{n}") for n in range(50)])
        errors = []

        def one():
            r = S.run_script(S.LAUNCHER, ["study", "synth", "S-app", "--root", self.root], self.root)
            if r.returncode:
                errors.append(r.stderr)
        threads = [threading.Thread(target=one) for _ in range(4)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len({b["id"] for b in self.read()}), 50)
        self.assertEqual(len(self.read()), 50)


# ------------------------------------------------------------------------------------------------ check

class CheckTest(Base):
    def setUp(self):
        super().setUp()
        self.seed()

    def test_a_good_behaviour_is_clean_and_nothing_is_written(self):
        self.write(self.beh())
        before = self.snapshot()
        data = self.check()
        self.assertEqual(data, {"errors": [], "warnings": [], "notChecked": {}, "unknown": 1,  # outside the project
                                "unreadStudies": [], "compared": {"records": 1, "excerpts": 1, "dataStrings": 0}})
        self.assertEqual(self.snapshot(), before)
        text = self.run_cmd("check", json=False)[1]
        self.assertIn("OK: 1 behaviours (0 candidate, 1 reviewed, 0 rejected)", text)
        self.assertIn("The freshness of 1 cited records is unknown", text)
        self.assertNotIn("not checked", text)
        self.assertNotIn("study.json", text)
        self.assertIn("Compared with the excerpts of 1 of 1 records.", text)
        for line in synth.LIMITS_OF_CHECK:
            self.assertIn("  - " + line, text)
        inside = self.make([fact("note.a", "a")], sid="S-in", own=True, target=self.inside())["note.a", "a"]
        self.assertEqual(self.check(self.beh(evidence=[inside]))["unknown"], 0)
        self.assertNotIn("freshness", self.run_cmd("check", json=False)[1])
        self.write(self.beh(evidence=[]))
        self.assertNotIn("OK", self.run_cmd("check", json=False)[1])

    def test_an_id_in_two_studies(self):
        with mock.patch.object(evidence, "study_ids", lambda root: ["S-b", "S-a", "S-c"]), \
                mock.patch.object(evidence, "load_info", lambda root, sid: ([{"id": "ev-1"}], len(sid))):
            for sid, want in (("S-c", "S-c"), ("S-x", "S-a")):
                store, counts = synth._index(self.root, sid)
                self.assertEqual((store["ev-1"][0], counts), (want, {s: (1, 3) for s in ("S-a", "S-b", "S-c")}))

    def test_what_a_finding_says(self):
        gone = ["ev-%016x" % n for n in range(7)]
        cites = {(): "it cites no evidence", (5,): "1 entries of evidence are not evidence ids",
                 (gone[0],): gone[0] + " is in no study", tuple(gone[:5]): ", ".join(gone[:5]) + " is in no study",
                 tuple(gone): ", ".join(gone[:5]) + " and 2 more is in no study",
                 (gone[0], 5, "x", None): gone[0] + " is in no study; 3 entries of evidence are not evidence ids"}
        for cited, want in cites.items():
            message = self.check(self.beh(evidence=list(cited)))["errors"][0]["message"]
            self.assertTrue(message.endswith(want), message)
            self.assertEqual("in no study" in want, "in no study" in message)
        errors = self.check(self.beh(None), self.beh("B-two", trigger={"key": "k"}))["errors"]
        self.assertEqual([(e["entry"], e["code"]) for e in errors], [
            ("study S-app behaviours[0]", "behaviour-id"), ("behaviour S-app/B-two", "behaviour-enum"),
            ("behaviour S-app/B-two", "behaviour-incomplete")])
        self.assertTrue(errors[0]["message"].startswith("behaviour behaviours[0]: "))

    def test_incomplete(self):
        for field in ("when", "then", "area", "title", "trigger"):
            for value in (None, "", " \n", "\u200b\u00ad", 5, ["x"], {}):
                if field == "trigger":
                    value = {"kind": "route", "key": value}
                b = self.beh(**{field: value})
                errors = self.check(b)["errors"]
                self.assertEqual([e["code"] for e in errors], ["behaviour-incomplete"], (field, value))
                self.assertIn(field, errors[0]["message"])
                self.assertEqual(self.codes(dict(b, status="candidate")), [])
        self.assertIn("behaviour-incomplete", self.codes(self.beh(trigger=None)))
        for level, note, want in (("low", None, []), ("medium", None, ["behaviour-incomplete"]),
                                  ("high", 3, ["behaviour-incomplete"]), ("medium", "Ask the owner.", [])):
            self.assertEqual(self.codes(self.beh(uncertainty=level, uncertaintyNote=note)), want)

    def test_enum(self):
        for status in ("candidate", "reviewed", "rejected"):
            for field in ("basis", "uncertainty", "status", "trigger"):
                for value in (None, "Low", "observed ", ["low"], 1):
                    b = self.beh(**{"status": status, "uncertaintyNote": "n",
                                    field: {"kind": value, "key": "k"} if field == "trigger" else value})
                    self.assertIn("behaviour-enum", self.codes(b), (field, value))
        for kind in synth.TRIGGER_KINDS:
            self.assertEqual(self.codes(self.beh(trigger={"kind": kind, "key": "k"})), [])

    def test_evidence(self):
        gone = "ev-" + "0" * 16
        for cited in ([], None, "x", {}, [gone], [self.ev, gone], [self.ev, 5], [self.ev, self.ev + "\n"],
                      [self.ev.upper()], [None]):
            self.assertEqual(self.codes(self.beh(evidence=cited)), ["behaviour-evidence"], cited)
            self.assertEqual(self.codes(self.beh(evidence=cited, status="candidate")), [])
        other = self.make([fact("note.x", "k")], sid="S-other")["note.x", "k"]
        self.assertEqual(self.codes(self.beh(evidence=[other, other])), [])  # any study
        text = json.dumps(self.check(self.beh(evidence=["<b>words</b>"])))
        self.assertNotIn("words", text)  # what is no id is counted, never repeated

    def test_ids(self):
        for bid in (None, "b-x", "B-", "B-X", "B-x\n", "B-" + "a" * 49, "B-é", 5, ["B-x"]):
            self.assertEqual(self.codes(self.beh(bid)), ["behaviour-id"], bid)
        self.assertEqual(self.codes(self.beh("B-" + "a" * 48)), [])
        self.assertEqual(self.codes(self.beh(), self.beh("B-two"), self.beh(status="rejected")), ["behaviour-id"] * 2)
        for odd in (5, None, [], "x"):
            self.write(odd)
            self.assertEqual([e["code"] for e in self.check()["errors"]], ["behaviour-id"])

    def test_stale_only_when_all_evidence_changed(self):
        ids = self.make([fact("note.a", "a"), fact("note.b", "b", path="b.txt"), fact("note.n", "n", path=None)],
                        sid="S-in", own=True, target=self.inside())
        a, b, none = ids["note.a", "a"], ids["note.b", "b"], ids["note.n", "n"]

        def stale(*cited, **kw):
            data = self.check(self.beh(evidence=list(cited), **kw))
            self.assertEqual(data["errors"], [])
            return [w["code"] for w in data["warnings"]] == ["behaviour-stale"]
        self.assertFalse(stale(a, b))
        self.put("lib/a.txt", "changed\n")
        self.assertTrue(stale(a))
        self.assertFalse(stale(a, b))
        (self.root / "lib/b.txt").unlink()
        self.assertTrue(stale(a, b))
        self.assertTrue(stale(a, b, status="candidate"))
        self.assertFalse(stale(a, b, none))     # cannot tell
        self.assertFalse(stale(self.ev))        # a target outside the project
        self.assertEqual(self.adopt(self.beh(evidence=[a, b]))["skipped"],
                         [{"behaviour": "B-one", "reason": "all its evidence is stale or missing"}])

    def inside(self):
        self.put("lib/a.txt", "one\n")
        self.put("lib/b.txt", "two\n")
        return self.root / "lib"

    def test_not_checked_is_reported_and_neither_fresh_nor_stale(self):
        a = self.make([fact("note.a", "a")], sid="S-in", own=True, target=self.inside())["note.a", "a"]
        self.put("lib/a.txt", "changed\n")
        limit = {a: "time-limit"}
        with mock.patch.object(evidence, "freshness_check", lambda *x, **k: ({a: "unknown"}, limit)):
            data = self.check(self.beh(evidence=[a]))
            self.assertEqual((data["warnings"], data["notChecked"], data["unknown"]), ([], limit, 0))
            self.assertIn("1 cited records were not checked for freshness (time-limit)",
                          self.run_cmd("check", json=False)[1])
        (self.root / ".blueprint/studies/S-in/study.json").write_text("{", encoding="utf-8")
        data = self.check(self.beh(evidence=[a]))
        self.assertEqual((data["notChecked"], data["warnings"], data["unknown"]), ({a: "bad-study"}, [], 0))

    def test_the_resolvers_reach_the_check_and_each_record_is_judged_once(self):
        calls = []

        def spy(root, study, records, target=None, resolvers=None, budget=None):
            calls.append((study["id"], len(records), resolvers))
            return {r["id"]: "fresh" for r in records}, {}
        with mock.patch.object(evidence, "freshness_check", spy):
            self.check(*[self.beh(f"B-{n}") for n in range(50)], resolvers={".asar": 1})
        self.assertEqual(calls, [("S-app", 1, {".asar": 1})])

    def replaced_file_study(self):
        """A single-file study studied again after the file changed; its first record is kept, superseded."""
        path = self.put("notes.txt", "first\n")
        ev = self.make([fact("note.a", "a")], sid="S-file", own=True, target=path)["note.a", "a"]
        self.write(self.beh(evidence=[ev]), sid="S-file")
        self.put("notes.txt", "second\n")
        self.make([fact("note.a", "a")], sid="S-file", own=True, target=path, replace=True)
        rec = next(r for r in evidence.load(self.root, "S-file") if r["id"] == ev)
        self.assertIs(rec["superseded"], True)
        return rec

    def test_superseded_evidence_counts_as_missing(self):
        self.replaced_file_study()
        data = self.check(sid="S-file")
        self.assertEqual(([w["code"] for w in data["warnings"]], data["errors"]), (["behaviour-stale"], []))

    @unittest.expectedFailure
    def test_superseded_reads_as_stale(self):
        """5.5, an open item of the engine: evidence.freshness_check says "fresh" of a superseded record of a
        single-file target, because the target matches the study's new digest. Remove the decorator when it is fixed."""
        rec = self.replaced_file_study()
        study = evidence.load_study(self.root, "S-file")
        self.assertEqual(evidence.freshness_check(self.root, study, [rec])[0], {rec["id"]: "stale"})

    def test_evidence_that_is_in_no_study_is_said(self):
        gone = "ev-" + "0" * 16
        self.replaced_file_study()
        ev = self.read("S-file")[0]["evidence"][0]
        for cited, want, other in (([gone], "all its evidence is in no study", "has changed"),
                                   ([ev, gone], "has changed or is gone (1 of 2 ids are in no study)", "all its evidence "
                                    "is in no study"),
                                   ([ev], "has changed or is gone", "in no study")):
            self.write(self.beh(evidence=cited), sid="S-file")
            found = [w for w in self.check(sid="S-file")["warnings"] if w["code"] == "behaviour-stale"]
            self.assertIn(want, found[0]["message"])
            self.assertNotIn(other, found[0]["message"])

    def test_observed_on_weak_records_is_a_warning(self):
        def rec(key, basis, coverage="complete"):
            r = evidence.make_record("S-app", "note.w", key, "A note.", basis, {"artifact": ".", "path": None,
                                                                                "digest": None}, by="agent:x",
                                     coverage=coverage, limitations=["cut"] if coverage == "partial" else [])
            evidence.add(self.root, "S-app", r)
            return r["id"]
        weak, part, good = rec("a", "inferred"), rec("b", "observed", "partial"), rec("c", "observed")
        for cited, basis, want in (([weak], "observed", 1), ([part, weak], "observed", 1), ([good, weak], "observed", 0),
                                   ([weak], "inferred", 0), ([], "observed", 0)):
            found = self.check(self.beh(evidence=cited, basis=basis))["warnings"]
            self.assertEqual([w["code"] for w in found if w["code"] == "behaviour-basis"], ["behaviour-basis"] * want)

    def test_a_list_copied_from_another_study_is_refused(self):
        for named in ("S-other", None, 5):
            self.beh_path().write_text(json.dumps({"study": named, "behaviours": [self.beh()]}), encoding="utf-8")
            before = self.snapshot()
            for sub in ("check", "adopt", "synth"):
                e = self.refused("bad-study", 1, self.run_cmd, sub)
                self.assertNotIn("S-other", e.message + e.next)
            self.assertEqual(self.snapshot(), before)
        self.beh_path().write_text(json.dumps({"behaviours": [self.beh()]}), encoding="utf-8")
        self.assertEqual(self.check()["errors"], [])  # a list that names no study is not a copy


# ------------------------------------------------------------------------------------------------ copied text

CYR = str.maketrans("aeopcxi", "аеорсхі")


class CopiedTextTest(Base):
    def setUp(self):
        super().setUp()
        self.seed()

    def copied(self, *items):
        """The ids of the behaviours with a copied-text error."""
        data = self.check(*items)
        self.assertNotIn(COPY[:30], json.dumps(data))  # a finding never repeats the text
        return sorted({e["entry"].rsplit("/", 1)[1] for e in data["errors"] if e["code"] == "behaviour-copied-text"})

    def assert_caught(self, *items):
        self.assertEqual(self.copied(*items), sorted(b["id"] for b in items))

    def test_the_rule_and_its_threshold(self):
        for n, want in ((39, []), (40, ["B-one"])):
            text = "x " + COPY[1:1 + n].strip().ljust(n, "~")
            self.assertEqual(self.copied(self.beh(then="Q" + COPY[5:5 + n] + "Q")), want, text)
        for field in ("title", "given", "when", "then", "mustNot", "area"):
            for status in ("candidate", "reviewed", "rejected"):
                self.assert_caught(self.beh(status=status, **{field: "So: " + COPY}))
        self.assert_caught(self.beh(uncertaintyNote=COPY))
        self.assert_caught(self.beh(trigger={"kind": "other", "key": COPY}))
        self.assert_caught(self.beh("B-" + core.slug(COPY, 48)))

    def test_disguises(self):
        wide = "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in COPY)
        for name, text in {
                "case": COPY.upper(), "spacing": COPY.replace(" ", " \n\t  "), "no spaces": COPY.replace(" ", ""),
                "spaced out": " ".join(COPY), "punctuation": COPY.replace(" ", " - "), "hyphens": "-".join(COPY),
                "look-alikes": COPY.translate(CYR), "full width": wide, "accents": COPY.replace("e", "é"),
                "combining": "".join(c + "\u0301\u0323" for c in COPY), "zero width": "\u200b".join(COPY),
                "non-joiner": "\u200c".join(COPY), "joiner": "\u200d".join(COPY),
                "soft hyphen": "\u00ad".join(COPY), "fillers": "\u3164".join(COPY), "tags": "\U000e0041".join(COPY),
                "digits": COPY.replace("o", "0").replace("i", "1"), "maths": "".join(
                    chr(0x1D41A + ord(c) - 97) if c.islower() else c for c in COPY)}.items():
            with self.subTest(name):
                self.assert_caught(self.beh(then=text))

    def test_an_excerpt_is_source_and_a_behaviour_is_what_a_person_reads(self):
        fr = "Votre rapport a été envoyé au gérant du chantier pour être approuvé"
        ar = "تم إرسال التقرير الخاص بك إلى مدير الموقع للموافقة عليه في أقرب وقت"
        en = "Your report\u2019s been sent to the site manager for approval \U0001f600"

        def esc(t, form):
            return "".join(c if c.isascii() else form(c) for c in t)
        forms = {
            "js": json.dumps, "braces": lambda t: esc(t, lambda c: "\\u{%x}" % ord(c)),
            "wide": lambda t: esc(t, lambda c: "\\U%08x" % ord(c)),
            "bytes": lambda t: "".join("\\x%02x" % ord(c) if c == " " else c for c in t),
            "decimal": lambda t: esc(t, lambda c: "&#%d;" % ord(c)), "hex": lambda t: esc(t, lambda c: "&#x%x;" % ord(c)),
            "named": lambda t: t.replace(" ", "&nbsp;").replace("é", "&eacute;"),
            "twice": lambda t: t.replace(" ", "&amp;nbsp;"),
            "percent": lambda t: "".join("%%%02X" % b for b in t.encode("utf-8")),
            "percent twice": lambda t: t.replace(" ", "%2520"),
            "lines": lambda t: t.replace(" ", "\\n"), "tabs": lambda t: t.replace(" ", "\\t"),
            "slash": lambda t: t.replace(" ", " \\'"),
            "tags": lambda t: "".join(f"<b class='zz{n}'>{w}</b> " for n, w in enumerate(t.split()))}
        for text in (fr, ar, en):
            for name, form in forms.items():
                with self.subTest(name, text=text[:5]):
                    self.assertNotEqual(form(text), text)
                    for app, own in ((form(text), text), (text, form(text)), (form(text), form(text))):
                        check = synth.CopyCheck([app], [], [])
                        f = synth.read_fields(self.beh(then=own))
                        self.assertEqual(check.behaviours([f]), {0: {"then"}})
                        self.assertTrue(synth.CopyCheck([app], [], []).titles([[dict(f, title=OWN)], [dict(f, title=own)]]) == [False, True])
        self.make([fact("source.route", "POST /snags", excerpt=json.dumps(fr))], replace=True)
        self.assert_caught(self.beh(then=fr))  # through the store as well
        for odd in ("\\u{ffffffff}", "&#xffffffff;", "%ff%fe", "\\ud800", "&;", "<", "%", "\\", "<b", "&#", "\\u12"):
            synth.decode(odd).encode("utf-8")  # nothing raises, nothing is left that cannot be written
        self.assertEqual(synth.decode("\\u{110000}a"), "a")
        self.assertEqual(synth.decode("\\xe9\\u2019\\U0001f600"), "\u00e9\u2019\U0001f600")
        self.assertEqual(synth.decode("\\" * 4096 + "ax"), "\\" * 128 + "ax")  # five times halved, no further
        self.assertEqual(synth.decode("a\\\\nb"), "a b")
        self.assertEqual(synth.decode("\\'a\\\"b\\nc"), "'a\"b c")
        self.assertEqual(synth.decode("a \u2028 b"), "a \u2028 b")
        self.assertEqual(synth.decode("5 < 6 & 7 > 2, 100% sure"), "5   2, 100% sure")  # read as a tag ...
        self.assertEqual(synth.decode("5 < 6 & 7 > 2, 100% sure", tags=True), "5 < 6 & 7 > 2, 100% sure")  # ... and kept

    def test_text_of_the_screen_is_no_identifier(self):
        """M4: a key counts as a name in code only for the kinds that hold one."""
        for kind in ("flow.screen", "flow.step", "web.i18n-key", "data.plist-key", "new.kind"):
            self.ev = self.make([fact(kind, COPY)], replace=True)[kind, COPY]
            self.write(self.beh(title=COPY, trigger={"kind": "screen", "key": COPY}))
            message = self.check()["errors"][0]["message"]
            self.assertIn("title", message, kind)
            for field in ("title", "given", "when", "then", "mustNot"):
                self.assert_caught(self.beh(**{field: COPY}))
        wordy = "GET /a b c d " + "f" * 40  # more words than an identifier has
        self.ev = self.make([fact("source.route", wordy)], replace=True)["source.route", wordy]
        self.assertEqual(self.codes(self.beh(then=wordy)), ["behaviour-copied-text"])
        name = "GET /b c d e/" + "f" * 40
        self.ev = self.make([fact("source.route", name)], replace=True)["source.route", name]
        self.assertEqual(self.codes(self.beh(then=name)), [])

    def test_every_kind_of_the_lanes_is_decided(self):
        """Ids, hosts, links, names of settings and of screens are identifiers; the key of a translated text is not."""
        from bp.study import datafiles, mobile, source, web
        for lane, text in ((mobile, {"web.i18n-key"}), (web, {"web.i18n-key"}), (source, set()), (datafiles, {"data.plist-key"})):
            self.assertEqual({k for k in lane.KINDS if k not in synth.IDENTIFIERS}, text, lane.LANE)

    def test_a_screen_named_by_a_sentence_is_text(self):
        """The words of a class name are counted: a name in code is short, a sentence without its spaces is not."""
        said = "YourReportHasBeenSentToTheSiteManagerActivity"
        for name, free in ((said, False), ("org.example." + said, False), (said + "$Page", False),
                           ("your_report_has_been_sent_to_the_site_manager", False), ("OneTwoThreeFourFiveSix", False),
                           ("OneTwoThreeFourFiveViewController", True), ("OneTwoThreeFourFivePageActivity", True),
                           ("org.example.building.inspections.snagging.SnagDetailEditorActivity", True),
                           ("HTMLListOfOpenSnagsFragment", True), ("Activity", True), ("$", True)):
            with self.subTest(name):
                self.assertEqual(synth._is_identifier({"kind": "mobile.screen", "key": name}), free)
        self.assertTrue(synth._is_identifier({"kind": "mobile.screen", "key": "a" * 200}))
        self.assertFalse(synth._is_identifier({"kind": "mobile.screen", "key": "a" * 201}))  # the tool cuts at 200
        self.assertTrue(synth._is_identifier({"kind": "source.route", "key": "GET /one-two-three-four-five-six"}))
        self.ev = self.make([fact("mobile.screen", said, excerpt="class " + said)], replace=True)["mobile.screen", said]
        for field in ("title", "then"):
            self.assert_caught(self.beh(**{field: said}))
        self.write()
        self.run_cmd("synth")
        self.assertEqual([b["title"] for b in self.read()], ["The screen of " + self.ev])
        self.assertEqual(self.check()["errors"], [])
        name = "org.example.building.inspections.snagging.SnagDetailEditorActivity"
        self.ev = self.make([fact("mobile.screen", name, excerpt="class " + name)], replace=True)["mobile.screen", name]
        self.assertEqual(self.codes(self.beh(then=f"Opens {name}")), [])

    def test_lines_with_one_id_are_a_warning(self):
        """The engine keeps the first line of an id; what only the second one holds is not compared, and that is said."""
        path = self.root / ".blueprint/studies/S-app/evidence.jsonl"
        good = path.read_bytes()
        lines = [json.loads(x) for x in good.decode("utf-8").splitlines()]
        twin = json.dumps(dict(lines[0], claim="Another claim."))
        warned = lambda data: [w for w in data["warnings"] if w["code"] == "evidence-duplicate"]  # noqa: E731
        self.assertEqual(warned(self.check(self.beh())), [])
        path.write_bytes(good + b"\n" + good.splitlines()[0] + b"\n")  # the same line twice hides nothing
        self.assertEqual(warned(self.check()), [])
        path.write_bytes(good + (twin + "\n").encode("utf-8"))
        self.assertIn("1 line(s) of ", warned(self.check())[0]["message"])
        path.write_bytes(good + (twin + "\n" + twin.replace("Another", "A third") + "\n").encode("utf-8"))
        data = self.check()
        (w,) = warned(data)
        self.assertEqual((data["errors"], w["entry"]), ([], "study S-app"))
        self.assertIn("2 line(s) of .blueprint/studies/S-app/evidence.jsonl", w["message"])
        self.assertNotIn("claim", w["message"])
        self.assertTrue(w["next"])
        self.make([fact("note.x", "k", excerpt="z")], sid="S-mine", own=True)
        mine = self.root / ".blueprint/studies/S-mine/evidence.jsonl"
        one = json.loads(mine.read_text(encoding="utf-8"))
        mine.write_text(json.dumps(one) + "\n" + json.dumps(dict(one, claim="Other.")) + "\n", encoding="utf-8")
        self.write(self.beh(evidence=[one["id"]]), sid="S-mine")
        self.assertEqual(warned(self.check(sid="S-mine")), [])  # one's own app is not compared

    def test_text_in_the_data_of_a_record(self):
        for data in ({"text": COPY}, {"a": [{"b": [COPY]}]}, {"text": COPY[4:44]}):
            self.ev = self.make([fact("web.flag", "zz", data=data)], replace=True)["web.flag", "zz"]
            self.assert_caught(self.beh(then=COPY))
        self.assertIn("only 1 long texts in their data were compared", self.run_cmd("check", json=False)[1])
        self.make([fact("web.flag", "zz", data={"text": COPY[:39]}, claim=COPY, excerpt="x")], sid="S-short")
        self.write(self.beh(then=COPY, evidence=[evidence.load(self.root, "S-short")[0]["id"]]), sid="S-short")
        data = self.check(sid="S-short")  # a claim is not compared, and that is in the list of limits
        self.assertEqual((data["errors"], data["compared"]["dataStrings"]), ([], 0))
        self.assertTrue(any("claim" in x for x in synth.LIMITS_OF_CHECK))

    def test_damaged_evidence_is_an_error_for_every_behaviour(self):
        ids = self.make([fact("source.route", "GET /x"), fact("source.route", "GET /y", excerpt=COPY)], replace=True)
        self.ev = ids["source.route", "GET /x"]
        mine = self.make([fact("note.x", "k", excerpt="z")], sid="S-mine", own=True)["note.x", "k"]
        other = self.make([fact("note.x", "k", excerpt="z")], sid="S-other")["note.x", "k"]
        items = self.beh(then=COPY), self.beh("B-two")
        path = self.root / ".blueprint/studies/S-app/evidence.jsonl"
        good = path.read_bytes()
        whole = good.decode("utf-8")
        name = ".blueprint/studies/S-app/evidence.jsonl"
        lines = [json.loads(x) for x in whole.splitlines()]
        for r in lines:
            if r["key"] == "GET /y":
                r["source"]["excerpt"] = [COPY]
        listed = "".join(json.dumps(r) + "\n" for r in lines).encode("utf-8")
        both = listed + b"{\n"
        for r in (nameless := [json.loads(x) for x in whole.splitlines()]):
            if r["key"] == "GET /y":
                r["by"] = None
            if r["key"] == "GET /x":
                r.pop("by")
        nameless = "".join(json.dumps(r) + "\n" for r in nameless).encode("utf-8")
        for data, want in ((whole.replace(COPY + '"', COPY).encode("utf-8"), "1 line(s) of " + name),
                           (whole.encode("utf-16"), "line(s) of " + name), (listed, "1 line(s) of " + name),
                           (both, "2 line(s) of " + name), (nameless, "2 line(s) of " + name),
                           (good.replace(b"shutter", b"shutt\xffr"), name + " is not UTF-8 text"),
                           (None, name + " is missing"), ("folder", name + " is a folder")):
            with self.subTest(want):
                path.unlink()
                if data == "folder":
                    path.mkdir()
                elif data:
                    path.write_bytes(data)
                data = self.check(*items)
                self.assertNotIn("evidence-duplicate", [w["code"] for w in data["warnings"]])
                errors = [e for e in data["errors"] if e["code"] == "evidence-damaged"]
                self.assertEqual([e["entry"].rsplit("/", 1)[1] for e in errors], ["B-one", "B-two"])
                self.assertIn(want, errors[0]["message"])
                self.assertIn("--replace", errors[0]["next"])
                before = self.plan_path.read_bytes()
                data = self.adopt(write=True)
                self.assertEqual((data["features"], data["unknowns"], data["written"]), ([], [], False))
                self.assertIn("evidence-damaged", data["skipped"][0]["reason"])
                self.assertEqual(self.plan_path.read_bytes(), before)
                for sid, cited in (("S-mine", mine), ("S-other", other)):
                    self.write(self.beh(evidence=[cited]), sid=sid)
                    self.assertEqual(self.check(sid=sid)["errors"], [])  # it has nothing to do with that study
                if path.is_dir():
                    path.rmdir()
                path.write_bytes(good)
        path.write_text(whole.replace(COPY + '"', COPY), encoding="utf-8")
        self.write(self.beh(evidence=[mine, self.ev]), sid="S-mine")  # cites the damaged study
        self.assertEqual([e["code"] for e in self.check(sid="S-mine")["errors"]], ["evidence-damaged"])
        path.write_bytes(good)
        own = self.make([fact("note.x", "k", excerpt="z"), fact("note.x", "l", excerpt=COPY)], sid="S-mine", own=True,
                        replace=True)["note.x", "k"]
        self.write(self.beh(evidence=[own, self.ev], then=COPY[:41]), sid="S-mine")
        lines = [json.loads(x) for x in whole.splitlines() if "GET /x" in x]
        path.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
        self.assertEqual(self.check(sid="S-mine")["errors"], [])  # the user's own text, though another study is cited
        path = self.root / ".blueprint/studies/S-mine/evidence.jsonl"
        path.write_text(path.read_text(encoding="utf-8") + "{\n", encoding="utf-8")
        self.write(self.beh(evidence=[mine]), sid="S-mine")
        self.assertEqual(self.check(sid="S-mine")["errors"], [])  # the user's own app: nothing is compared
        only = next(r["id"] for r in evidence.load(self.root, "S-mine") if r["key"] == "l")
        self.write(self.beh(evidence=[only]), sid="S-other")
        self.assertEqual(self.check(sid="S-other")["errors"], [])  # nor when another study cites it

    def test_text_split_over_fields_and_behaviours(self):
        a, b, c = COPY[:22], COPY[22:44], COPY[44:]
        fields = ("title", "given", "when", "then", "mustNot", "area")
        for x in fields:
            for y in fields:
                if x != y:
                    self.assert_caught(self.beh(**{x: "It says " + COPY[:32], y: COPY[32:] + " too"}))
        self.assert_caught(self.beh(title="Foo " + a, given=b, when=c + " bar"))
        for f in fields:
            parts = [self.beh(f"B-{n}", **{f: t}) for n, t in enumerate(("one " + a, b, c + " two"))]
            self.assert_caught(*parts)
            self.assertEqual(self.copied(parts[0], self.beh("B-own"), parts[1]), [])  # not next to each other
        self.assert_caught(self.beh("B-1", area="Said: " + COPY[:30]), self.beh("B-2", title=COPY[30:]))
        self.assert_caught(self.beh("B-1", then=COPY[:32]), self.beh("B-2", then=COPY), self.beh("B-3", then=COPY[32:]))
        text = "".join(c for c in COPY if c.isalnum())  # one letter alone in a field, read before or after the field it belongs to
        for at, size in ((39, 40), (1, 40)):
            self.assert_caught(self.beh(area="9 " + text[:at], title=text[at:size] + " 9"))
        fields = self.check(self.beh(title=COPY[:32], given="!!!", when=COPY[32:]))["errors"][0]["message"]
        self.assertEqual(self.copied(self.beh(then=COPY[30:] + " and so on, as the owner of the project wishes it, "
                                              + COPY[:30])), [])  # the end of a field is not read before its start
        self.assertIn(": title, when repeats", fields)  # a field of no letters is not named

    def test_keys_are_facts_not_copies(self):
        key = "GET /organisations/{organisationId}/projects/{projectId}/snags"
        ids = self.make([fact("source.route", key, excerpt=f"router: {key} -> handler")], sid="S-app", replace=True)
        self.ev = ids["source.route", key]
        self.assertEqual(self.copied(self.beh(title=key, when=f"A client sends {key}", then=OWN)), [])
        for n in (40, 41):
            key = "GET /" + "abcdefghij" * 3 + "klmnopqrst"[:n - 35]
            self.ev = self.make([fact("source.route", key, excerpt=key)], replace=True)["source.route", key]
            self.assertEqual((len(key), self.copied(self.beh(then="It answers " + key))), (n, []))

    def test_a_key_cannot_hide_a_copy(self):
        note = evidence.make_record("S-app", "note.k", COPY, "A note.", "observed",
                                    {"artifact": ".", "path": None, "digest": None}, by="agent:x")
        evidence.add(self.root, "S-app", note)
        self.assert_caught(self.beh(then=COPY, evidence=[self.ev, note["id"]]))
        mine = "A note of the author about how a snag gets its number"  # what an agent wrote is no text of the app
        evidence.add(self.root, "S-app", evidence.make_record("S-app", "note.k", mine, "A note.", "observed",
                                                              {"artifact": ".", "path": None, "digest": None},
                                                              by="agent:x"))
        self.assertEqual(self.copied(self.beh(then=mine)), [])
        phrase = "Photographing organisational shortcomings immediately"  # few words, so only its author tells
        self.make([fact("source.route", "POST /snags", excerpt=phrase)], replace=True)
        for by, want in (("agent:x", ["behaviour-copied-text"]), ("tool:source@1", [])):
            rec = evidence.make_record("S-app", "source.route", phrase, "A note.", "observed",
                                       {"artifact": ".", "path": None, "digest": None}, by=by)
            path = self.root / ".blueprint/studies/S-app/evidence.jsonl"
            path.write_text(path.read_text(encoding="utf-8") + json.dumps(dict(rec, id="ev-%016x" % len(want))) + "\n",
                            encoding="utf-8")
            study = evidence.load_study(self.root, "S-app")
            recs = [r for r in evidence.load(self.root, "S-app") if r["key"] != phrase or r["by"] == by]
            with mock.patch.object(evidence, "load_info", lambda root, sid, recs=recs: (recs, 0)):
                j = synth.judge(self.root, study, [self.beh(then=phrase, evidence=[recs[0]["id"]])])
            self.assertEqual([e["code"] for e in j.errors], want, by)
        ids = self.make([fact("source.route", "POST /snags", excerpt=COPY), fact("web.flag", "e"),
                         fact("web.flag", "t"), fact("web.flag", "a"), fact("web.flag", "o")], replace=True)
        self.assert_caught(self.beh(then=COPY, evidence=sorted(ids.values())))

    def test_the_literal_rule_deletes_every_key(self):
        """6.12 as written: two texts that differ only in a key are the same text once the keys are deleted."""
        left, right = "please choose the ", " to which the work is given"
        ids = self.make([fact("web.flag", "zqzqz", excerpt=left + "zqzqz" + right), fact("web.flag", "kvkvk")],
                        replace=True)
        self.ev = ids["web.flag", "zqzqz"]
        self.assertEqual(self.copied(self.beh(then=left + "kvkvk" + right)), ["B-one"])

    def test_which_excerpts_count(self):
        self.make([fact("source.route", "GET /x"), fact("source.route", "GET /y", excerpt=COPY)], replace=True)
        x = next(r["id"] for r in evidence.load(self.root, "S-app") if r["key"] == "GET /x")
        self.assert_caught(self.beh(then=COPY, evidence=[x]))  # an excerpt of the study it does not cite
        mine = self.make([fact("note.x", "k", excerpt=COPY)], sid="S-mine", own=True)["note.x", "k"]
        theirs = next(r["id"] for r in evidence.load(self.root, "S-app") if r["key"] == "GET /y")
        also = self.make([fact("note.x", "k", excerpt=COPY)], sid="S-also", own=True)["note.x", "k"]
        for cited, want in ((mine, []), (also, []), (theirs, ["behaviour-copied-text"])):
            self.write(self.beh(then=COPY, evidence=[cited]), sid="S-mine")
            data = self.check(sid="S-mine")
            self.assertEqual([e["code"] for e in data["errors"]], want)
            self.assertEqual(data["unreadStudies"], [])
        self.make([fact("source.route", "GET /x")], replace=True)
        self.make([fact("source.route", "GET /z", excerpt=COPY)], sid="S-else")
        self.assertIs(next(r for r in evidence.load(self.root, "S-app") if r["key"] == "GET /y")["superseded"], True)
        self.assert_caught(self.beh(then=COPY, evidence=[x]))  # superseded: still a text of the app
        ids = self.make([fact("source.route", "GET /x")], sid="S-new")
        for cited, want in ((ids["source.route", "GET /x"], 0),  # studies it has nothing to do with
                            (mine, 1)):  # the user's own app, cited from the study of another one
            self.write(self.beh(then=COPY, evidence=[cited]), sid="S-new")
            self.assertEqual(len(self.check(sid="S-new")["errors"]), want)
        self.make([fact("source.route", "GET /x"), fact("source.route", "GET /y", excerpt=COPY)], replace=True)
        (self.root / ".blueprint/studies/S-app/study.json").write_text("{}", encoding="utf-8")
        data = self.check(sid="S-mine")
        self.assertEqual([e["code"] for e in data["errors"]], ["behaviour-copied-text"])
        self.assertEqual(data["unreadStudies"], ["S-app"])
        self.assertIn("study.json of S-app cannot be used, so the text of that app counts as not your own.",
                      self.run_cmd("check", sid="S-mine", json=False)[1])

    def test_a_record_without_an_excerpt(self):
        """The engine leaves out an excerpt that names a folder of this machine: one record less to compare with."""
        ids = self.make([fact("source.route", "GET /plans", excerpt=f"{self.root / 'x.js'} " + COPY),
                         fact("source.route", "GET /snags", excerpt=COPY + "!")], sid="S-part")
        recs = {r["key"]: r for r in evidence.load(self.root, "S-part")}
        self.assertIsNone(recs["GET /plans"]["source"]["excerpt"])
        self.assertEqual(self.run_cmd("synth", sid="S-part")[1]["added"], 2)
        self.assertEqual(self.check(sid="S-part")["errors"], [])
        cited = [ids["source.route", "GET /plans"]]
        self.write(self.beh(evidence=cited), sid="S-part")
        self.assertEqual(len(self.adopt(sid="S-part", write=True)["features"]), 1)
        self.write(self.beh(evidence=cited, then=COPY), sid="S-part")
        self.assertEqual([e["code"] for e in self.check(sid="S-part")["errors"]], ["behaviour-copied-text"])
        self.make([fact("source.route", "GET /plans", excerpt=f"{self.root / 'x.js'} " + COPY)], sid="S-none")
        self.write(self.beh(evidence=[evidence.load(self.root, "S-none")[0]["id"]], then=COPY), sid="S-none")
        self.assertEqual(self.check(sid="S-none")["errors"], [])  # no excerpt at all: documented as not caught
        data = self.check(sid="S-none")
        self.assertEqual([w["code"] for w in data["warnings"]], ["nothing-compared"])  # but it is said
        self.assertEqual(data["compared"], {"records": 1, "excerpts": 0, "dataStrings": 0})
        text = self.run_cmd("check", sid="S-none", json=False)[1]
        self.assertIn("nothing was compared", text)
        self.assertIn(synth.LIMITS_OF_CHECK[0], text)
        self.assertEqual(self.adopt(sid="S-none")["compared"], data["compared"])
        path = self.root / ".blueprint/studies/S-none/evidence.jsonl"
        path.write_text("".join(json.dumps(dict(r, source=dict(r["source"], excerpt=""))) + "\n"
                                for r in evidence.load(self.root, "S-none")), encoding="utf-8")
        self.assertEqual(self.check(sid="S-none")["compared"], data["compared"])  # an empty one is none
        self.assertIn("nothing was compared", self.run_cmd("adopt", sid="S-none", json=False)[1])
        self.make([fact("note.x", "k")], sid="S-mine", own=True)
        self.write(self.beh(evidence=[evidence.load(self.root, "S-mine")[0]["id"]]), sid="S-mine")
        data = self.check(sid="S-mine")
        self.assertEqual((data["compared"], data["warnings"]), (None, []))  # the user's own app
        for sub in ("check", "adopt"):
            text = self.run_cmd(sub, sid="S-mine", json=False)[1]
            self.assertNotIn("ompared", text)

    def test_what_synth_writes_passes(self):
        long = "org.example.snagging.inspections.TheSnagDetailEditorPageActivity"
        self.make([fact(k, key, excerpt=f"x {key} y", data={"via": "bin"}) for k, key, *_ in TRIGGERS]
                  + [fact("mobile.screen", long, excerpt="." + long.rsplit(".", 1)[1])]
                  + [fact("web.route", f"/{w}", excerpt='"/alpha","/bravo","/charlie","/delta","/foxtrot","/golf","/hotel","/india"')
                     for w in ("alpha", "bravo", "charlie", "delta", "foxtrot", "golf", "hotel",
                               "india")], replace=True)
        self.run_cmd("synth")
        self.assertEqual(self.check()["errors"], [])
        words = ("alpha", "bravo", "charlie", "delta", "foxtrot", "golf", "hotel", "india")
        self.make([fact("web.route", f"/{w}", excerpt=",".join(f'"/{x}"' for x in words)) for w in words], sid="S-nav")
        self.run_cmd("synth", sid="S-nav")
        self.assertEqual([b["title"] for b in self.read("S-nav")], [f"/{w}" for w in words])  # in the excerpt's order
        self.assertEqual(self.check(sid="S-nav")["errors"], [])

    def test_not_caught_as_documented(self):
        """The limits the docstring states, so that nobody reads a clean check as more than it is."""
        words = COPY.split()
        for text in ("Photographing a defect by its shutter button comes before giving it to a trade", COPY[:35],
                     " really ".join(" ".join(words[i:i + 4]) for i in range(0, len(words), 4))):
            self.assertEqual(self.copied(self.beh(then=text)), [])
        limits = "\n".join(synth.LIMITS_OF_CHECK)
        for word in ("paraphrase", "translation", "another order", "shorter than 40", "no excerpt", "claim",
                     "another evidence key", "does not cite", "next to each other", "look-alike", "escapes",
                     "about 26 letters", "five deep"):
            self.assertIn(word, limits)
        arabic = "\u0627\u0644\u062a\u0642\u0631\u064a\u0631 " * 7  # the store keeps 160 characters of the line of source
        self.ev = self.make([fact("source.route", "GET /a", excerpt=json.dumps(arabic))], sid="S-esc")["source.route", "GET /a"]
        self.assertLess(len(synth.decode(evidence.load(self.root, "S-esc")[0]["source"]["excerpt"])), 40)
        self.write(self.beh(then=arabic), sid="S-esc")
        self.assertEqual(self.check(sid="S-esc")["errors"], [])
        deep = COPY.replace(" ", "&amp;amp;amp;amp;amp;amp;nbsp;")
        self.ev = self.make([fact("source.route", "GET /a", excerpt=COPY)], sid="S-deep")["source.route", "GET /a"]
        self.write(self.beh(then=deep), sid="S-deep")
        self.assertEqual(self.check(sid="S-deep")["errors"], [])
        self.assertIn("LIMITS_OF_CHECK", synth.__doc__)
        for word in ("plain words after 'password:' is not recognised", "full-width", "accents", "'Password: required'"):
            self.assertIn(word, adopt.LIMIT_OF_NAMES)

    def test_plain_names_of_areas_are_no_copy(self):
        nav = ("Dashboard", "Projects", "Snags", "Reports", "Settings", "Profile")
        self.make([fact("source.route", "POST /snags", excerpt="const nav = " + json.dumps([w.lower() for w in nav]))],
                  replace=True)
        items = [self.beh(f"B-{n}", title=w, area=w.lower()) for n, w in enumerate(nav)]
        self.assertEqual(self.copied(*items), [])
        for n, w in enumerate(nav):
            items[n] = self.beh(f"B-{n}", title=w, area="the menu")
        self.assertEqual(len(self.copied(*items)), 6)  # titles that are not the names of their areas
        line = "const nav = " + json.dumps([w.lower() for w in nav])
        ids = self.make([fact("source.route", f"GET /{w.lower()}", excerpt=line) for w in nav], replace=True)
        items = [self.beh(f"B-{n}", title=w, area=w.lower(), evidence=[ids["source.route", f"GET /{w.lower()}"]],
                          trigger={"kind": "route", "key": f"GET /{w.lower()}"}) for n, w in enumerate(nav)]
        self.assertEqual(self.copied(*items), [])  # the area that synth itself wrote
        self.assertEqual(len(self.adopt()["features"]), 6)
        routes = [f"{m} /snags/{p}" for m in ("GET", "POST") for p in ("list", "photos", "trades")]
        ids = self.make([fact("source.route", r, excerpt="; ".join(routes)) for r in routes], replace=True)
        items = [self.beh(f"B-{n}", title=r, evidence=[ids["source.route", r]], trigger={"kind": "route", "key": r})
                 for n, r in enumerate(routes)]
        self.assertEqual(self.adopt(*items)["skipped"], [])  # nor are its titles, joined to a statement
        for b in items:
            b["trigger"] = {"kind": "other", "key": "x"}
        self.assertIn("behaviour-copied-text", self.adopt(*items)["skipped"][0]["reason"])  # the control
        self.make([fact("source.route", "POST /snags", excerpt="x" * 20 + " " + "y" * 20)], replace=True)
        self.assertEqual(self.copied(self.beh("B-1", area="x" * 20), self.beh("B-2", area="y" * 20)), [])
        self.make([fact("source.route", "POST /snags", excerpt="x" * 21 + " " + "y" * 21)], replace=True)
        self.assert_caught(self.beh("B-1", area="x" * 21), self.beh("B-2", area="y" * 21))  # too long for a name

    def test_the_clock_starts_with_the_first_comparison(self):
        with mock.patch.object(safety, "Budget") as made:
            check = synth.CopyCheck([COPY], [], [])
            made.assert_not_called()
            check.behaviours([])
            made.assert_called_once()
        check = synth.CopyCheck([COPY], [], [])
        with mock.patch.object(safety.Budget, "check_time", side_effect=safety.Stop("time-limit")):
            for slow in (check._fold, lambda t: synth.decode(t, check._clock)):
                self.assertRaises(safety.Stop, slow, "&lt;")

    def test_a_check_that_cannot_finish_fails_closed(self):
        mine = self.make([fact("note.x", "k")], sid="S-mine", own=True)["note.x", "k"]
        with mock.patch.object(safety.Budget, "check_time", side_effect=safety.Stop("time-limit")), \
                mock.patch.object(evidence, "freshness_check",
                                  lambda root, study, recs, **k: ({r["id"]: "fresh" for r in recs}, {})):
            self.assertEqual(self.codes(self.beh(), self.beh("B-two")), ["behaviour-copied-text"] * 2)
            self.assertEqual(self.adopt()["features"], [])
            self.write(self.beh(evidence=[mine]), sid="S-mine")  # nothing to compare with: nothing to stop
            self.assertEqual(len(self.adopt(sid="S-mine")["features"]), 1)

        class Count:
            n = 0

            def check_time(self):
                self.n += 1
        for fn, want in ((lambda b: synth._windows(["x" * 50] * 2, ["x" * 50] * 3, b), 2 + 3 + 2 + 3 + 2),
                         (lambda b: synth._windows(["z" * 50], ["x" * 50] * 3, b), 1 + 3 + 1 + 1),
                         (lambda b: synth._Keys({"ab"}).delete("a" * 200000, b), 4),
                         (lambda b: synth.fold("a" * 200000, b.check_time), 4),
                         (lambda b: synth.decode("&lt;" * 10000, b.check_time), 3)):
            count = Count()
            fn(count)
            self.assertEqual(count.n, want)  # every scan looks at the clock

    def test_fold(self):
        for text, want in (("a\u2800b\tc\u00a0 d", "a b c d"), ("a\u3164b\uffa0", "ab"), ("e\u0301\u200b\x07", "e"),
                           ("\u0410", "a"), ("\ufb01", "fi")):
            self.assertEqual(synth.fold(text), want)

    def test_joined_parts_as_a_plain_search_has_them(self):
        rng = random.Random(7)
        check = synth.CopyCheck([], [], [])
        for _ in range(200):
            text = "".join(rng.choice("abcdefgh") for _ in range(70))
            parts = [(n, "then", rng.choice(("", "z", text[a:a + rng.randrange(1, 60)], text[:a + 1], text[a:])))
                     for n in range(4) for a in [rng.randrange(0, 60)]]
            if rng.random() < .5:  # the text itself, cut at three places
                a, b, c = sorted(rng.randrange(0, 71) for _ in range(3))
                parts = [(n, "then", t) for n, t in enumerate((text[:a], text[a:b], text[b:c], text[c:]))]
            whole, pos, want = "".join(t for _, _, t in parts), 0, {}
            for n, k, t in parts:
                if any(whole[s:s + 40] in text and s < pos + len(t) and s + 40 > pos
                       for s in range(len(whole) - 39)) and t:
                    want[n] = {k}
                pos += len(t)
            hits = {}
            check._joined([parts], [text], hits)
            self.assertEqual(hits, want)

    def test_windows_finds_what_a_plain_search_finds(self):
        rng = random.Random(5)
        for n in range(900):
            corpus = ["".join(rng.choice("abcdefgh" if n % 3 else "ab") for _ in range(rng.randrange(0, 160))) for _ in range(4)]
            docs = []
            for _ in range(3):
                src = rng.choice(corpus)
                at = rng.randrange(0, len(src) + 1)
                if n % 2:  # pieces of the corpus in another order: blocks known, windows not
                    docs.append("".join(src[a:a + rng.randrange(15, 60)] for a in [at, at // 2, at // 3, 0]))
                    continue
                docs.append("".join(rng.choice("abc") for _ in range(rng.randrange(0, 30)))
                            + src[at:at + rng.randrange(0, 90)] + "c" * rng.randrange(0, 5))
            want = [[s for s in range(len(d) - 39) if any(d[s:s + 40] in c for c in corpus)] for d in docs]
            self.assertEqual(self.windows(docs, corpus), want)

    @staticmethod
    def windows(docs, corpus):
        return [list(starts) for starts in synth._windows(docs, corpus, safety.Budget())]

    def test_windows_of_texts_made_of_pieces(self):
        """The same against texts put together from pieces of the corpus, often with a block that stands elsewhere
        first. Rare shapes matter here: with fewer cases, or another seed, some faults of the search go unseen."""
        r = random.Random(5)
        for _ in range(3500):
            letters = r.choice(["ab", "abcdefgh", "abcdefgh"])
            corpus = ["".join(r.choice(letters) for _ in range(r.randrange(0, 160))) for _ in range(r.randrange(1, 4))]
            if r.random() < .5 and len(corpus[0]) > 70:
                a = r.randrange(20, 45)
                corpus.insert(0, "z" * 25 + corpus[0][a:a + 20] + "z" * 25)
            docs = []
            for _ in range(2):
                text = ""
                for _ in range(r.randrange(0, 5)):
                    s = r.choice(corpus)
                    a = r.randrange(0, len(s) + 1)
                    text += "q" * r.choice([0, 1, 5, 19]) + s[a:a + r.randrange(0, 90)]
                docs.append(text)
            want = [[s for s in range(len(t) - 39) if any(t[s:s + 40] in c for c in corpus)] for t in docs]
            self.assertEqual(self.windows(docs, corpus), want)

    def test_a_copy_at_the_second_place_of_a_block(self):
        """The first place of the block in the corpus shares nothing else with the text; the copy reaches from the
        second place mostly to one side."""
        block, more = "ABCDEFGHIJKLMNOPQRST", "abcdefghijklmno"
        decoy = "z" * 25 + block + "z" * 25
        for before in range(20):
            after = 20 - before
            copy_ = (more + "01234")[:before] + block + (more[::-1] + "56789")[:after]
            doc = "q" * (20 - before) + copy_ + "q" * 25
            self.assertEqual(self.windows([doc], [decoy, copy_]), [[20 - before]], before)
            self.assertEqual(self.windows([doc], [decoy, copy_[1:], copy_[:-1]]), [[]], before)

    def test_keys_are_deleted_longest_first(self):
        k = synth._Keys({"get /a", "get /a/b", "x", "", "get"})
        self.assertEqual(k.delete("say get /a/b or get /a, get xxl", safety.Budget()), "say or , l")
        self.assertEqual(synth._Keys({"abc", "bcd"}).delete("abcd", safety.Budget()), "d")
        self.assertEqual(synth._Keys(()).delete("a  b", safety.Budget()), "a  b")
        rng = random.Random(3)
        for _ in range(300):
            known = {"".join(rng.choice("ab") for _ in range(rng.randrange(1, 9))) for _ in range(rng.randrange(1, 12))}
            text, at, want = "".join(rng.choice("abc") for _ in range(60)), 0, ""
            while at < len(text):
                size = max((len(v) for v in known if text.startswith(v, at)), default=0)
                want += "" if size else text[at]
                at += size or 1
            self.assertEqual(synth._Keys(known).delete(text, safety.Budget()), want)
        with mock.patch.object(synth, "_PIECE", 3):
            self.assertEqual(synth._Keys({"abcdef", "x"}).delete("1abcdef2x3", safety.Budget()), "123")
            self.assertEqual(synth.fold("e\u0301 a b\ufb01 c"), "e a bfi c")


class TimingTest(Base):
    """Every scan of foreign text in the two modules with its worst cases at 5 MiB, inside the 10 s bound of 6.2. The
    regular expressions are here too: test_the_patterns_are_in_the_table says which there are."""

    BOUND = 10.0

    def timed(self, fn, *args):
        started = time.process_time()  # the work of the scan itself, whatever else the machine is doing
        out = fn(*args)
        self.assertLess(time.process_time() - started, self.BOUND, fn)
        return out

    def test_the_patterns_are_in_the_table(self):
        """The patterns run through safety.finditer (windows); re itself is called once, on 60 characters."""
        used = [re.findall(r"safety\.finditer\((\w+)|\bre\.(\w+)\((\w+)", p.read_text(encoding="utf-8"))
                for p in SOURCES]
        self.assertEqual(used, [[("rx", "", "")], [("rx", "", ""), ("", "match", "_HOLE"), ("_ANGLED", "", "")]])
        self.assertIn("for rx, strict in ((_HEADER, True), (_AUTH, True), (_NAMED, False)):", SOURCES[1].read_text(encoding="utf-8"))

    def test_every_pattern_is_linear(self):
        n = FIVE_MIB
        for bit in ("<", "<a", "<" + "a" * 999, "&", "&a", "&#", "&amp;", "%2", "%41", "%25", "\\", "\\'", "\\\\n", "&ab", "\\u", "\\u{", "\\u{1",
                    "\\u0041", "&lt;b&gt;", "\\u005c"):
            with self.subTest(bit):
                for tags in (False, True):
                    self.timed(synth.decode, (bit * (n // len(bit) + 1))[:n], lambda: None, tags)
        for bit in ("token", "token ", "token-" + "a" * 40 + '"' * 4 + " " * 8, "pass", "secret_", "api key ", "cookie" + " " * 8,
                    "authorization ", "authorization" + " " * 8 + "header" + " " * 8, "authorization basic ", "a", " ",
                    "token={a} ", "token=<a> ", "%3a", "api_", "token: a b ", "pin:" + " " * 8 + "a b\n", "token: bearer ",
                    "cookie: ", "pass:", "password" + " " * 200, "token:" + " " * 400, "Cookie:" + "\n" * 9000, "password: {a} ",
                    "authorization, header, ", "tokens", "secretkey", "S", "aP"):
            with self.subTest(bit):
                self.timed(adopt._credential, (bit * (n // len(bit) + 1))[:n])
        for bit in ("<", "<a", "<a>", "<" + "a" * 40, "<a> ", "&lt;a&gt; "):
            with self.subTest(bit):
                self.timed(adopt._named_forms, (bit * (n // len(bit) + 1))[:n])
        self.timed(adopt._credential, "password:" + " " * n)
        for bit in ("\u200e", "\u05d0\u200e", "\u0645\u200c", "\u0645\u200c.", "\u06f1\u200c\u0645", "\u200b"):
            for fn in (adopt._unmarked, adopt._hidden):
                with self.subTest(ascii(bit), fn=fn.__name__):
                    self.timed(fn, bit * (n // len(bit.encode("utf-8"))))

    def test_every_scan_is_linear(self):
        excerpts = [COPY] + [("a" * n + "b" * 160)[:160] for n in range(160)]
        n = FIVE_MIB
        for name, text in {"block": "a" * n, "copy": (COPY * (n // len(COPY) + 1))[:n], "marks": "a" + "\u0301\u0323" * (n // 2),
                           "spaces": " " * (n - 1) + "x", "end": "x" * (n - len(COPY)) + COPY}.items():
            with self.subTest(name):
                for step in (synth.fold, lambda t: synth.letters(synth.fold(t))):
                    form = self.timed(step, text)
                    self.timed(synth._windows, [form], [step(e) for e in excerpts], safety.Budget())
                self.timed(synth._Keys({"a" * k for k in range(1, 9)} | {"aaaaaaaaaaaaaaab"}).delete, text, safety.Budget())
        for keys, bit in (({"a" * k + "b" for k in range(4, 200)}, "a"), ({"a" * k for k in range(4, 200)}, "a" * 199 + "b"),
                          ({f"get /api/v1/{c}{d}" for c in "abcdefghijklm" for d in "abcdefghijklmn"}, "get "),
                          ({f"get /api/v1/{c}{d}" for c in "abcdefghijklm" for d in "abcdefghijklmn"}, "get /api/v1/")):
            with self.subTest(bit[:9]):
                self.timed(synth._Keys(keys).delete, (bit * (n // len(bit) + 1))[:n], safety.Budget())
        rng = random.Random(1)
        big = "".join(rng.choice("abcdefgh ") for _ in range(n))
        words = [big[i:i + 20] for i in range(0, 160000, 20)]
        shuffled = ["".join(rng.choice(words) for _ in range(n // 20)) for _ in range(2)]
        for name, doc, corpus in (("all copied", big, [big]), ("copied in lines", big, [big[i:i + 160] for i in
                                                                                       range(0, n, 160)]),
                                  ("same words, another order", shuffled[0], shuffled[1:])):
            with self.subTest(name):
                self.timed(synth._windows, [doc], corpus, safety.Budget())
        self.timed(synth.fold, "\ufdfa" * (n // 3))  # one character that becomes eighteen; 5 MiB as UTF-8

    def test_the_whole_check_at_one_mebibyte(self):
        """A single field of 1 MiB copied from 1 MiB of the app, in the form that costs most: escapes on both sides."""
        text = ("Votre rapport est envoy\\u00e9 %d&nbsp;" * 40000)[:FIVE_MIB // 5]
        check = synth.CopyCheck([text], ["GET /api/v1/a"], [])
        f = synth.read_fields(dict(then=text, id="B-one"))
        started = time.monotonic()
        self.assertEqual(check.behaviours([f]), {0: {"then"}})
        self.assertLess(time.monotonic() - started, 60)

    def test_a_file_that_is_too_large_is_refused(self):
        self.seed()
        path = self.beh_path()

        def refused(fn, *words, **kw):
            with mock.patch.object(synth, "judge", side_effect=AssertionError("compared")):
                e = self.refused("too-large", 1, fn, **kw)
            self.assertEqual(e.entry, ".blueprint/studies/S-app/behaviours.json")
            for word in words:
                self.assertIn(word, e.message)
        self.write(self.beh())
        good = path.read_bytes()
        path.write_bytes(good + b" " * (8 * 1024 * 1024 - len(good)))
        self.assertEqual(self.check()["errors"], [])  # 8 MiB are read
        self.assertEqual(len(self.adopt()["features"]), 1)
        path.write_bytes(path.read_bytes() + b" ")
        for fn in (self.check, self.adopt):
            refused(fn, "is larger than 8 MiB", "nothing was compared")
        for field, name in (("then", "then"), ("uncertaintyNote", "uncertaintyNote")):
            self.write(self.beh(**{field: "\u00e9 " * (2 ** 20 // 3)}))
            self.assertEqual(self.check()["errors"], [])
            self.write(self.beh(**{field: "\u00e9 " * (2 ** 20 // 3) + "ab"}))
            for fn in (self.check, self.adopt):
                refused(fn, name + " of behaviour B-one is larger than 1 MiB")
        self.write(self.beh(None, trigger={"kind": "other", "key": "k" * (2 ** 20 + 1)}))
        refused(self.check, "trigger.key of behaviour behaviours[0] is")
        big = self.beh("B-old", then="x" * 2 ** 20)
        self.write(*[dict(big, id=f"B-{n}") for n in range(8)])
        path.write_text(path.read_text(encoding="utf-8").replace("x" * 5000, "x" * 4900, 1), encoding="utf-8")
        before = path.read_bytes()
        e = self.refused("too-large", 1, self.run_cmd, "synth")
        self.assertIn("would become larger than 8 MiB", e.message)
        self.assertEqual(path.read_bytes(), before)
        with mock.patch.object(synth, "FILE_MAX", 2 ** 40):
            self.assertEqual(self.run_cmd("synth")[1]["added"], 1)

    def test_memory_at_the_limits(self):
        """20,000 excerpts and a behaviours.json of 8 MiB copied from them, tags and escapes on both sides."""
        self.make([fact("source.route", "GET /0", excerpt="x")])
        rng = random.Random(1)
        some = ["".join(rng.choice("abcdefghijklmnopqrstuvwxyz     ") for _ in range(130)) for _ in range(20000)]
        some = [("<b t=\\u00e9" + t[:60] + ">&eacute;" + t[60:])[:160].strip() for t in some]
        path = self.root / ".blueprint/studies/S-app/evidence.jsonl"
        first = json.loads(path.read_text(encoding="utf-8"))
        path.write_text("".join(json.dumps(dict(first, id="ev-%016x" % n, source=dict(first["source"], excerpt=t))) + "\n"
                                for n, t in enumerate(some)), encoding="utf-8")
        self.ev = "ev-%016x" % 0
        text = (" ".join(some) * 3)[:int(7.9 * 2 ** 20)]
        self.write(*[self.beh(f"B-{n}", title=f"T{n}", area=f"a{n}", then=text[n * 900000:(n + 1) * 900000]) for n in range(9)])
        size = self.beh_path().stat().st_size
        self.assertTrue(7.5 * 2 ** 20 < size <= 8 * 2 ** 20, size)
        code = ("import argparse, runpy, sys\nsys.path[:0] = sys.argv[1:3]\nimport test_synth as T\n"
                "from pathlib import Path\nfrom bp.study import synth\n"
                "args = argparse.Namespace(study='S-app', json=True, cmd='study check', resolvers={})\n"
                "synth.command('check', args, Path(sys.argv[3]))\nprint(T.peak_mib(), file=sys.stderr)\n")
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(S.SCRIPTS), str(Path(__file__).parent),
                            str(self.root)], capture_output=True, text=True, encoding="utf-8", env=S.tool_env())
        self.assertEqual({e["code"] for e in json.loads(r.stdout)["data"]["errors"]}, {"behaviour-copied-text"}, r.stderr)
        self.assertLess(int(r.stderr.split()[-1]), 1500)

    def test_many_behaviours_citing_the_same_thousand_records(self):
        ids = sorted(self.make([fact("source.route", f"GET /r{i}/{{id}}", excerpt=f"line {i} " + "of the app " * 12)
                                for i in range(1000)]).values())
        self.ev = ids[0]
        self.write(*[self.beh(f"B-{i}", evidence=ids, then=f"Result number {i} is shown to the person who asked")
                     for i in range(300)])  # 7 of the 8 MiB a behaviours.json may have
        started = time.monotonic()
        data = self.check()
        self.assertEqual(data["errors"], [])
        self.assertLess(time.monotonic() - started, 60)

    def test_the_titles_of_all_areas_are_compared_at_once(self):
        """One walk over the texts of the app, not one for each area; and each area gets its own answer."""
        self.seed()
        self.write(*[self.beh(f"B-{n}-{k}", area=f"f{n}", title=(COPY[:30], COPY[30:])[k] if n == 7 else f"Item {n} {k}")
                     for k in range(2) for n in range(50)])
        with mock.patch.object(synth, "_windows", side_effect=synth._windows) as windows:
            self.check()
            alone = windows.call_count
            windows.reset_mock()
            data = self.adopt(write=True)
        self.assertLessEqual(windows.call_count - alone, 6)  # three passes, at most two forms of a title without tags
        self.assertEqual(len(data["features"]), 49)
        self.assertEqual({s["behaviour"] for s in data["skipped"]}, {"B-7-0", "B-7-1"})
        self.assertIn("read one after another", data["skipped"][0]["reason"])

    def test_a_plan_with_thousands_of_features(self):
        self.seed()
        self.plan(roster=roster("lead"), features=[{"id": f"F-f{i}", "title": "T", "statement": "S", "kind": "add",
                                                      "owner": "lead", "draft": True, "criteria": []}
                                                     for i in range(3000)])
        self.write(*[self.beh(f"B-{i}", area=f"f{i}", basis="inferred" if i % 2 else "observed") for i in range(1000)])
        started = time.monotonic()
        data = self.adopt(write=True)
        self.assertEqual((len(data["features"]), len(data["unknowns"])), (500, 500))
        self.assertLess(time.monotonic() - started, 60)


# ------------------------------------------------------------------------------------------------ adopt

class AdoptTest(Base):
    def setUp(self):
        super().setUp()
        self.seed()

    def test_the_mapping(self):
        sure = self.beh("B-log", area="snag list", given="A project is open", mustNot="Lose the photo")
        plain = self.beh("B-see", area="snag list", title="See a snag", trigger={"kind": "screen", "key": "x"})
        doubt = self.beh("B-ask", area="snag list", title="Close a snag", basis="inferred", then=OWN)
        high = self.beh("B-high", area="trades", title="Close a snag", uncertainty="high", uncertaintyNote="Ask.")
        data = self.adopt(sure, plain, doubt, high, write=True)
        first = {
            "id": "F-snag-list", "title": "Snag list",
            "statement": "Learned from study S-app: Log a snag; See a snag; Close a snag", "kind": "add",
            "owner": "lead", "level": "e2e", "criteria": [
                {"id": "C1", "scenario": "A project is open", "action": "A user saves a snag", "expected": OWN,
                 "mustNot": "Lose the photo", "level": "integration", "from": "S-app/B-log"},
                {"id": "C2", "scenario": "Any state", "action": "A user saves a snag", "expected": OWN, "level": "e2e",
                 "from": "S-app/B-see"}],
            "draft": True, "source": {"study": "S-app", "behaviours": ["B-log", "B-see", "B-ask"]}}
        second = {"id": "F-trades", "title": "Trades", "statement": "Learned from study S-app: Close a snag",
                  "kind": "add", "owner": "lead", "level": "unit", "criteria": [], "draft": True,
                  "source": {"study": "S-app", "behaviours": ["B-high"]}}
        asked = {"id": "U-close-a-snag", "question": f"Confirm: WHEN A user saves a snag THEN {OWN}",
                 "severity": "medium", "status": "open", "blocks": ["F-snag-list"], "evidenceFor": [self.ev],
                 "evidenceAgainst": [], "from": "S-app/B-ask"}
        twin = dict(asked, id="U-close-a-snag-2", blocks=["F-trades"], **{"from": "S-app/B-high"})
        self.assertEqual(data, {"features": [first, second], "unknowns": [asked, twin], "skipped": [], "warnings": [], "notes": [], "written": True,
                                "refusal": None, "problems": [], "next": None, "filesWithoutFeature": [],
                                "notChecked": {}, "unknown": 1, "unreadStudies": [],
                                "compared": {"records": 1, "excerpts": 1, "dataStrings": 0}})
        self.assertEqual(list(data["features"][0]), list(first))  # the order of the fields too
        plan = self.read_plan()
        self.assertEqual((plan["features"], plan["unknowns"]), ([first, second], [asked, twin]))
        self.assertEqual(list(plan), ["version", "app", "files", "roster", "phases", "features", "unknowns"])
        event = json.loads((self.root / ".blueprint/log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual({k: event[k] for k in ("event", "study", "features", "unknowns")},
                         {"event": "adopt", "study": "S-app", "features": ["F-snag-list", "F-trades"],
                          "unknowns": ["U-close-a-snag", "U-close-a-snag-2"]})
        self.assert_valid()

    def test_levels_kind_and_cuts(self):
        want = {"endpoint": "integration", "ipc": "integration", "command": "integration", "route": "e2e",
                "screen": "e2e", "deeplink": "e2e", "event": "unit", "other": "unit"}
        self.assertEqual(set(want), set(synth.TRIGGER_KINDS))
        for kind, level in want.items():
            f = self.adopt(self.beh(trigger={"kind": kind, "key": "k"}))["features"][0]
            self.assertEqual((f["level"], f["criteria"][0]["level"]), (level, level))
        self.make([fact("note.x", "k")], sid="S-mine", own=True)
        self.write(self.beh(then=COPY, evidence=[evidence.load(self.root, "S-mine")[0]["id"]]), sid="S-mine")
        self.assertEqual(self.adopt(sid="S-mine")["features"][0]["kind"], "change")
        data = self.adopt(self.beh(title="t" * 400, when="w" * 400, basis="derived"),
                          self.beh("B-two", when="w" * 400, basis="inferred"))
        self.assertEqual(len(data["features"][0]["statement"]), 300)
        self.assertEqual(len(data["unknowns"][0]["question"]), 300)
        self.assertEqual(data["features"][0]["criteria"][0]["action"], "w" * 400)

    def test_an_existing_draft_gets_criteria_only(self):
        have = {"id": "F-snags", "title": "Mine", "statement": "S.", "kind": "fix", "owner": "dev", "draft": True,
                "level": "unit", "zz": 1, "criteria": [{"id": "C7", "scenario": "s", "action": "a", "expected": "e"},
                                                       {"id": "C2", "scenario": "s", "action": "a", "expected": "e"}]}
        self.plan(roster=roster("lead", "dev"), features=[have], unknowns=None)
        data = self.adopt(self.beh(trigger={"kind": "route", "key": "k"}), self.beh("B-two", basis="inferred"), write=True)
        got = self.read_plan()["features"][0]
        self.assertEqual({k: v for k, v in got.items() if k != "criteria"},
                         {k: v for k, v in have.items() if k != "criteria"})
        self.assertEqual([c["id"] for c in got["criteria"]], ["C7", "C2", "C8"])
        self.assertEqual((data["features"], data["unknowns"][0]["blocks"]), ([got], ["F-snags"]))
        self.assert_valid()
        data = self.adopt(self.beh("B-three", basis="inferred"), write=True)
        self.assertEqual((data["features"], len(data["unknowns"])), ([], 1))  # the feature is not changed
        self.assertTrue(data["written"])
        self.assertEqual([u["from"] for u in self.read_plan()["unknowns"]], ["S-app/B-two", "S-app/B-three"])
        self.assert_valid()
        self.plan(roster=roster("lead"), features=[dict(have, owner="lead", criteria=None)])
        self.assertEqual(self.adopt(self.beh())["features"][0]["criteria"][0]["id"], "C1")
        self.plan(features=[{"id": "F-snags", "draft": True, "criteria": [{"id": "C1"}]}])
        self.assertIn("feature F-snags (draft): \n  C1 WHEN  THEN \n  C2 WHEN A user saves a snag THEN " + OWN,
                      self.run_cmd("adopt", json=False)[1])

    def test_skipped_with_a_reason(self):
        full = [{"id": "C999", "scenario": "s", "action": "a", "expected": "e"}]
        base = {"title": "T", "statement": "S", "kind": "add", "owner": "lead"}
        self.plan(roster=roster("lead"), features=[
            dict(base, id="F-live", criteria=full), dict(base, id="F-odd", draft=False),
            dict(base, id="F-two", draft=True), dict(base, id="F-two", draft=True),
            dict(base, id="F-full", draft=True, criteria=full)])
        by_hand = "feature {} exists and is not a draft; add criteria by hand"
        rows = [(self.beh("B-a", area="live"), by_hand.format("F-live")),
                (self.beh("B-b", area="odd"), by_hand.format("F-odd")),
                (self.beh("B-c", area="two"), "the plan has 2 features with the id F-two; rename one"),
                (self.beh("B-d", area="full"), "feature F-full has no criterion number left (C999 is the last)"),
                (self.beh("B-e", area="認証"), "its area has no letter a to z and no digit to make a feature id from; "
                                             "rename the area in behaviours.json"),
                (self.beh("B-k", area="--"), "its area has no letter a to z and no digit to make a feature id from; "
                                             "rename the area in behaviours.json"),
                (self.beh("B-l", area="認証", then="Use " + FT.SECRETS["aws-key"]),
                 "its text holds a credential-like string (a known form, or a value after a name such as password or "
                 "token); remove it from behaviours.json"),
                (self.beh("B-f", status="candidate"), "status is candidate, not reviewed"),
                (self.beh("B-g", status="rejected"), "status is rejected, not reviewed"),
                (self.beh("B-h", status=["reviewed"]), "status is not reviewed"),
                (self.beh("B-i", then=COPY), "study check: behaviour-copied-text"),
                (self.beh("B-j", title=None, evidence=[]), "study check: behaviour-incomplete, behaviour-evidence")]
        before = self.snapshot()
        data = self.adopt(*[b for b, _ in rows])
        self.assertEqual({s["behaviour"]: s["reason"] for s in data["skipped"]}, {b["id"]: r for b, r in rows})
        self.assertEqual((data["features"], data["unknowns"]), ([], []))
        self.adopt(write=True)
        text = self.run_cmd("adopt", json=False)[1]
        self.assertIn("Nothing to adopt; nothing was written.", text)
        self.assertNotIn(adopt.LIMIT_OF_NAMES, text)
        self.write(self.beh())
        self.assertIn(adopt.LIMIT_OF_NAMES, self.run_cmd("adopt", json=False)[1])
        self.write(*[b for b, _ in rows])
        self.assertNotIn("review the draft features", text)
        after = self.snapshot()
        self.assertEqual({k: v for k, v in after.items() if "behaviours" not in k},
                         {k: v for k, v in before.items() if "behaviours" not in k})

    def test_more_criteria_than_numbers(self):
        self.write(*[self.beh(f"B-{n}") for n in range(1001)])
        data = self.adopt(write=True)
        f = data["features"][0]
        self.assertEqual((len(f["criteria"]), f["criteria"][-1]["id"], len(f["source"]["behaviours"]),
                          [s["behaviour"] for s in data["skipped"]]), (999, "C999", 999, ["B-999", "B-1000"]))
        self.assert_valid()

    def test_running_it_twice_changes_nothing(self):
        self.adopt(self.beh(), self.beh("B-two", basis="inferred"), write=True)
        before = self.snapshot()
        data = self.adopt(write=True)
        self.assertEqual((data["features"], data["unknowns"], data["written"]), ([], [], False))
        self.assertEqual(data["skipped"], [{"behaviour": b, "reason": "already adopted"} for b in ("B-one", "B-two")])
        self.assertEqual(self.snapshot(), before)
        plan = self.read_plan()
        plan["features"][0]["draft"] = False
        self.plan_path.write_text(json.dumps(plan), encoding="utf-8")
        self.assertEqual([s["reason"] for s in self.adopt()["skipped"]], ["already adopted"] * 2)
        self.assertEqual(self.adopt(self.beh(then=COPY))["skipped"][0]["reason"], "already adopted")

    def test_the_behaviour_filter(self):
        self.write(self.beh(), self.beh("B-two"), self.beh("B-three", status="candidate"))
        data = self.adopt(behaviour=["B-two", "B-none", "B-two"])
        self.assertEqual([c["from"] for c in data["features"][0]["criteria"]], ["S-app/B-two"])
        self.assertEqual(data["skipped"], [{"behaviour": "B-none", "reason": "the study has no such behaviour"}])
        e = self.refused("usage", 64, self.adopt, behaviour=["B-two", "B-<b>\n"])
        self.assertNotIn("<b>", e.message + e.next)

    def test_owner_milestone_and_version(self):
        self.write(self.beh())
        e = self.refused("unknown-roster", 1, self.adopt, owner="gh\x1bost")
        self.assertNotIn("ost", (e.message + e.next).replace("roster", ""))
        self.assertIn("(lead, dev)", e.message)
        self.assertIn("with --owner and a roster id", e.next)
        e = self.refused("unknown-milestone", 1, self.adopt, milestone="M1")
        self.assertIn("it has none", e.message)
        self.assertIn("without --milestone", e.next)
        self.plan(roster=[])
        e = self.refused("unknown-roster", 1, self.adopt)
        self.assertIn("it is empty", e.message)
        self.assertIn("add the owner to roster[]", e.next)
        self.plan(roster=roster("lead"), milestones=[{"id": "M1", "name": "One", "goal": "g", "exit": "e"}])
        self.assertIn("this plan has milestones", self.refused("usage", 64, self.adopt).message)
        e = self.refused("unknown-milestone", 1, self.adopt, milestone="M2")
        self.assertIn("(M1)", e.message)
        self.assertIn("with a milestone of the plan", e.next)
        data = self.adopt(milestone="M1", write=True)
        self.assertEqual(data["features"][0]["milestone"], "M1")
        self.assertEqual(list(data["features"][0])[4:7], ["owner", "milestone", "level"])
        self.assert_valid()
        self.plan(version=1, roster=roster("lead"))
        before = self.snapshot()
        self.assertEqual(len(self.adopt()["features"]), 1)  # shown for a version 1 plan
        self.assertIn("migrate", self.refused("schema-v1-write", 1, self.adopt, write=True).next)
        self.assertEqual(self.snapshot(), before)
        self.plan_path.write_text("{", encoding="utf-8")
        self.refused("bad-json", 1, self.adopt)
        self.plan(roster="x")
        self.refused("bad-shape", 1, self.adopt)

    def test_without_write_nothing_is_written(self):
        self.write(self.beh())
        before = self.snapshot()
        self.assertFalse(self.adopt()["written"])
        text = self.run_cmd("adopt", json=False)[1]
        self.assertEqual(self.snapshot(), before)
        self.assertIn("Not written: 1 features, 0 unknowns. Add --write", text)
        self.assertIn('Next: review the draft features, plan their files, remove "draft", then run ', text)

    def test_a_change_that_validate_would_refuse_is_not_written(self):
        """The first feature of a plan makes validate ask every planned file which feature it serves."""
        file = {"path": "src/a.js", "action": "create", "owner": "lead"}
        self.plan(roster=roster("lead"), files=[file])
        self.write(self.beh())
        before = self.snapshot()
        said = "1 planned files and patterns name no feature and are not infrastructure: file src/a.js"
        self.assertEqual(self.adopt()["problems"], [said])
        text = self.run_cmd("adopt", json=False)[1]
        self.assertIn("--write would refuse this: " + said, text)
        self.assertNotIn("review the draft features", text)
        e = self.refused("plan-invalid", 1, self.adopt, write=True)
        self.assertIn("the plan would no longer pass validate: " + said, e.message)
        self.assertIn("To fix it: " + e.next, text)
        for part in ('"infrastructure": true', "this adoption has F-snags", core.run_hint(self.root, "validate")):
            self.assertIn(part, e.next)
        self.assertEqual(self.snapshot(), before)
        for fix in ({"infrastructure": True}, {"features": ["F-snags"]}):
            self.plan(roster=roster("lead"), files=[dict(file, **fix)])
            self.assertTrue(self.adopt(write=True)["written"])
        self.assertNotIn("unknowns", self.read_plan())  # no unknown was adopted: no section is added
        for n in (5, 6, 8):
            self.plan(roster=roster("lead"), files=[dict(file, path=f"src/{i}.js") for i in range(n)])
            e = self.refused("plan-invalid", 1, self.adopt, write=True)
            self.assertEqual((f"{n} planned files" in e.message, e.message.count("file src/"),
                              f"and {n - 5} more" in e.message, " more" in e.message), (True, 5, n > 5, n > 5))
            self.assertEqual(self.adopt()["filesWithoutFeature"], [f"file src/{i}.js" for i in range(n)])  # all
            self.assertNotIn("F-...", e.next)
            self.assertIn('"features": ["F-snags"]', e.next)
        data = self.adopt()
        self.assertEqual((data["refusal"], data["next"]), ("plan-invalid", e.next))  # the way out in the preview too
        self.plan(roster=roster("lead"), features=[{"id": "F-old", "title": "T", "statement": "S", "kind": "add",
                                                    "owner": "ghost"}])
        self.assertTrue(self.adopt(write=True)["written"])  # an error the plan already had is not this change's
        self.plan(roster=roster("lead"), phases=[{"id": "F-snags", "name": "n", "goal": "g", "exit": "e"}])  # the unknown's blocks would name two things
        e = self.refused("plan-invalid", 1, self.adopt, self.beh(basis="inferred"), write=True)
        self.assertNotIn("name no feature", e.message)
        self.assertIn("F-snags", e.message)
        self.assertIn("rename the area in behaviours.json", e.next)
        self.assertNotIn("files and patterns", e.next)

    def test_the_way_out_of_any_other_error(self):
        out = {"features": [{"id": "F-a"}], "unknowns": []}
        with mock.patch.object(adopt, "_errors", lambda plan, root: {("odd", "x"): "Odd\nthing"} if plan else {}):
            r = adopt.Refusal(self.root, {}, {"a": 1}, out, {})
            self.assertEqual((r.code, r.problems, r.files), ("plan-invalid", ["Odd thing"], []))
            self.assertIn("fix the errors named in .blueprint/blueprint.json; then ", r.next)
            r = adopt.Refusal(self.root, {"a": 1}, {"a": 1}, out, {})
            self.assertEqual((r.code, r.problems, r.next), (None, [], None))

    def test_areas_that_give_one_id(self):
        a, b = "x" * 40 + " one", "x" * 40 + " two"
        self.write(self.beh("B-1", area=a), self.beh("B-2", area=b), self.beh("B-3"))
        before = self.snapshot()
        data = self.adopt()
        self.assertEqual((data["refusal"], data["filesWithoutFeature"], data["notes"]), ("area-clash", [], []))
        self.assertIn(f"the areas {a}, {b} all give the feature id F-{'x' * 40}", data["problems"][0])
        e = self.refused("area-clash", 1, self.adopt, write=True)
        self.assertEqual((e.next, "validate:" in e.message), (data["next"], False))
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.adopt(behaviour=["B-3"], write=True)["written"])  # the clash is not in this change
        self.refused("area-clash", 1, self.adopt, behaviour=["B-1"], write=True)
        for other in ("Snag  List", "snag-list", "SNAG LIST!"):  # one name, written in several ways
            self.assertIsNone(self.adopt(self.beh("B-1", area="snag list"), self.beh("B-2", area=other))["refusal"])
        for no in ({"status": "candidate"}, {"then": "Use " + FT.SECRETS["aws-key"]}):  # not adopted, so not named
            self.assertIsNone(self.adopt(self.beh("B-1", area=a), self.beh("B-2", area=b, **no))["refusal"])

    def test_what_could_not_be_checked_is_said(self):
        limit = {self.ev: "time-limit"}
        self.write(self.beh())
        with mock.patch.object(evidence, "freshness_check", lambda *x, **k: ({self.ev: "unknown"}, limit)):
            data = self.adopt()
            self.assertEqual((data["notChecked"], data["unknown"], len(data["features"])), (limit, 0, 1))
            self.assertIn("1 cited records were not checked for freshness (time-limit)",
                          self.run_cmd("adopt", json=False)[1])
        text = self.run_cmd("adopt", json=False)[1]
        self.assertIn("The freshness of 1 cited records is unknown", text)
        self.assertIn("Compared with the excerpts of 1 of 1 records.", text)
        two = self.make([fact("note.x", "k"), fact("note.x", "l")], sid="S-two", own=True)
        (self.root / ".blueprint/studies/S-two/study.json").write_text("{", encoding="utf-8")
        self.write(self.beh(evidence=[self.ev, *two.values()]))
        for data in (self.check(), self.adopt()):
            self.assertEqual(data["unreadStudies"], ["S-two"])  # once, though two of its records are cited
        self.assertIn("study.json of S-two cannot be used", self.run_cmd("adopt", json=False)[1])

    def test_the_warnings_of_check_are_passed_on(self):
        """What check warns of about the study, and about what is adopted, stands in the data and in the text."""
        def codes(data):
            return [w["code"] for w in data["warnings"]]
        self.assertEqual(codes(self.adopt(self.beh())), [])
        path = self.root / ".blueprint/studies/S-app/evidence.jsonl"
        line = path.read_text(encoding="utf-8").splitlines()[0]
        path.write_text(line + "\n" + json.dumps(dict(json.loads(line), claim="Other.")) + "\n", encoding="utf-8")
        for write in (False, True):
            data = self.adopt(write=write)
            self.assertEqual((codes(data), len(data["features"])), (["evidence-duplicate"], 1))
            self.assertEqual(data["warnings"], self.check()["warnings"])
        self.assertEqual(codes(self.adopt()), ["evidence-duplicate"])  # also when nothing is left to adopt
        text = self.run_cmd("adopt", json=False)[1]
        self.assertIn("warning: 1 line(s) of .blueprint/studies/S-app/evidence.jsonl", text)
        self.assertIn("\n  next: keep one line for each id", text)
        self.ev = self.make([fact("note.x", "k")], sid="S-none")["note.x", "k"]
        self.write(self.beh(), {"status": "reviewed", "basis": "observed", "evidence": [self.ev]}, sid="S-none")
        self.assertEqual(codes(self.adopt(sid="S-none")), ["nothing-compared"])
        text = self.run_cmd("adopt", sid="S-none", json=False)[1]
        self.assertEqual(text.count("No record in scope holds an excerpt"), 1)
        ids = self.make([dict(fact("note.x", "k"), excerpt="z"), dict(fact("note.x", "l"), excerpt="y")], replace=True)
        self.ev = ids["note.x", "k"]
        with mock.patch.object(evidence, "load_info", lambda root, sid, real=evidence.load_info: (
                [dict(r, coverage="partial") for r in real(root, sid)[0]], 0)):
            self.plan()
            data = self.adopt(self.beh(), self.beh("B-two"), self.beh("B-not", status="candidate"))
        self.assertEqual([(w["code"], w["entry"]) for w in data["warnings"]],  # not of what is left out
                         [("behaviour-basis", "behaviour S-app/B-one"), ("behaviour-basis", "behaviour S-app/B-two")])

    def test_the_text_output_names_the_unknowns(self):
        self.write(self.beh(basis="inferred"))
        self.assertIn(f"\nunknown U-log-a-snag: Confirm: WHEN A user saves a snag THEN {OWN}\n",
                      self.run_cmd("adopt", json=False)[1])

    def test_text_that_may_not_enter_the_plan(self):
        key = FT.SECRETS["aws-key"]
        for field in ("area", "title", "given", "when", "then", "mustNot"):
            for text, why in (("Use " + key, "credential"),
                              ("Opens postgres://bob:hunter2secret" + "@db.example.test/snags", "credential"),
                              ("Open " + chr(92) * 2 + "files" + chr(92) + "plans", "path of this machine"), (FT.SECRETS["private-key"], "credential"),
                              (f"Open {self.root / 'x.txt'} now", "path of this machine"),
                              ("See C:" + chr(92) + "Users" + chr(92) + "x", "path of this machine"),
                              ("a\x1b[2Jb", "control character"), ("a\u2028b", "control character")):
                data = self.adopt(self.beh(**{field: text}), write=True)
                self.assertIn(why, data["skipped"][0]["reason"], (field, text))
        for when, then in ((key[:9], key[9:]), ("Send bearer", "abcdefghijklmnopqrstuvwx")):
            data = self.adopt(self.beh(when=when, then=then), write=True)
            self.assertIn("credential", data["skipped"][0]["reason"])
        self.assertNotIn("features", self.read_plan())
        self.assertEqual(self.adopt(self.beh(then="Line one\n\tline two"))["features"][0]["criteria"][0]["expected"],
                         "Line one\n\tline two")

    def test_credentials_and_addresses_by_name(self):
        at = "@"
        named = ("Signs in with password=hunter2Secret!", "The password: Tr0ub4dor&3 is accepted",
                 "Sends Authorization: Basic dXNlcjpodW50ZXIy", "Sends authorization header bearer dXNlcjpodW50ZXIy",
                 "Sets Cookie: sid=1234", "PASSWD = x1", 'It posts {"api_key": "k1"}', "api-key%3Dk1", "clientSecret: k1",
                 "access token : k1", "pin=1234", "password&#61;k1", "pass\\u0077ord: k1", "password: {k1}k2",
                 "token=<k1", "session_id=5", "password: hunter2", "token: abcdef", "token: abcdef.", "Types password=hunter",
                 "password: hunter\nthen signs in", "password: 'hunter' is typed", 'password: "hunter" is typed',
                 "password: \u201chunter\u201d is typed", "password: hunTer is typed", "password: aB is typed",
                 "password: hunter! is typed", "password: hunter,x is typed", "password: ab-cd is typed",
                 "password: " + "a" * 20 + " is typed", "token: Bearer abcdef", "token: bearer a1b2 is sent",
                 'password: "token" is typed', 'token: "Bearer abc is sent"', "password: token: abcdef",
                 "Cookie: abc is sent", "Sends authorization bearer abcdefgh and waits", "Authorization: abc is sent",
                 "password:: hunter2 is typed", "password: )hunter is typed", "password%3A hunter",
                 "password:" + " " * 9 + "hunter2", "password:" + "\t" * 500 + "hunter2", "password:\n\n\n\n\n\n\n\n\nhunter2",
                 "password:" + "\u00a0" * 12 + "hunter2", "password" + " " * 40 + ": hunter2",
                 "password: {hunter2}", "password: <hunter2>", "password: {hunter.two}", "password: {hunt&r}", "password: ${T}abc",
                 "password: {token} Hunter2!", "password: {token}, hunter2", "password: {token}.Hunter2", "password: {token} " + "a" * 20,
                 "Authorization: {token} dXNlcjpodW50ZXIy", "Cookie: {name}=abc", "Cookie: <sid> s3cr3t",
                 "Authorization: Basic, dXNlcjpodW50ZXIy", "Authorization: Basic. dXNl", "Authorization: Basic; abc", "Authorization: Basic) abc",
                 "Authorization: (Basic) abc", "Authorization: Bearer, abc", 'Authorization: "Basic", abc', "Authorization: Basic: abc",
                 "Authorization: [Basic], abc", "Authorization: <b>Basic</b> dXNl", "Authorization: Basic\ndXNl", "Cookie: - abc",
                 "Authorization header, Basic: dXNlcjpodW50ZXIy", "authorization basic, abcdefgh",
                 "<b>password</b>: hunter2", "<b title='&amp;'>password</b>: hunter2", "accessToken: a1", "secretKey: a1", "dbpassword: a1",
                 "PGPASSWORD=a1", "SECRET_KEY=a1", "userPin: 12", "PIN: 12", "tokens: 17", "tokenValue: a1", "Password: required",
                 "Cookies: none are set", "Authorization: only the owner may delete", "credentials: a1", "secretkey: a1",
                 "password&#58; h\\u0075nter", "pass\\u200cword: hunter")
        mails = ("Signs in as jane.doe" + at + "acme.example.com", "/u/jane.doe%40acme.example.com",
                 "jane.doe&#64;acme.example.com", "jane.doe\\u0040acme.example.com")
        key = FT.SECRETS["aws-key"]
        split = [key[:4] + c + key[4:] for c in ("\u200b", "\u200c", "\\u200c", "&zwnj;", *INVISIBLE)]
        split += [f"pass{c}word: hunter2" for c in INVISIBLE]
        mails += tuple("jane" + c + ".doe" + at + "acme.example.com" for c in INVISIBLE)
        for texts, why in ((named, "credential-like"), (mails, "e-mail address"), (split, "credential-like")):
            for text in texts:
                for field in ("title", "given", "then", "mustNot"):
                    data = self.adopt(self.beh(**{field: text}), write=True)
                    self.assertEqual((data["features"], len(data["skipped"])), ([], 1), text)
                    self.assertIn(why, data["skipped"][0]["reason"], text)
                    self.assertNotIn(text, json.dumps(data))
        for fine in ("A wrong password shows an error", "The token expires after an hour", "password: {password}",
                     "Sends Authorization: Bearer <access token>, then waits", "token=${TOKEN}", "Mentions @lead in a note",
                     "The compass: north is up", "Cookies are kept", "The spin: fast", "Asks for the PIN",
                     "The password: at least 8 characters", "password: at least 8 characters", "Password: At least 8 signs",
                     "PASSWORD: MUST BE LONG", "The password: required, then checked", "Shows password: " + "a" * 19 + " b",
                     'password: "{password}"', "token: Bearer <access token>", "password: token",
                     "token: \"Bearer {token}\"", "The password: ", "password: ,",
                     "The secretary: notified", "SECRETARY: X1", "Tokenizer: 2 passes", "Cookiecutter: v2", "The compass: 12", "PINE: 12",
                     "passwordless: 2 ways", "password: {your password}", "password: {{ user_name }} and more", "token: {token}, then waits",
                     "password: <your-password> then 12 more", "Authorization: Bearer {token} is sent", "Authorization: Bearer",
                     "Authorization: <access token>", "&lt;b&gt;password&lt;/b&gt;: at least 8", "Cookie: {session}", "password:" + " " * 300, "password: . x",
                     "The password: \u0939\u093f\u0928\u094d\u0926\u0940 \u092e\u0947\u0902"):
            self.assertEqual(self.adopt(self.beh(then=fine))["skipped"], [], fine)

    def test_a_name_and_its_value_in_two_fields(self):
        data = self.adopt(self.beh(given="The user has the password:", when="hunter", then="It opens"))
        self.assertIn("credential-like", data["skipped"][0]["reason"])
        for fields in ({"given": "The page says password:", "when": "a user types one"},
                       {"when": "x" * (300 - len("Confirm: WHEN  password: at")) + " password: at least 8 characters",
                        "uncertainty": "high", "uncertaintyNote": "n"}):  # the question is cut after its first word
            data = self.adopt(self.beh(**fields))
            self.assertEqual(data["skipped"], [], fields)
        self.assertTrue(data["unknowns"][0]["question"].endswith(" password: at"))
        lead = len("Learned from study S-app: ")
        data = self.adopt(self.beh(title="t" * (300 - lead - 13) + " password: at least 8 characters"))
        self.assertEqual(data["skipped"], [])
        self.assertTrue(data["features"][0]["statement"].endswith(" password: at"))

    def test_joiners_inside_words_are_spelling(self):
        """Persian and Indic words need U+200C and U+200D; between two letters of one such script they are kept."""
        words = {"Persian": "\u0645\u06cc\u200c\u0634\u0648\u062f", "vowel sign": "\u0645\u06cc\u0650\u200c\u0634",
                 "Arabic supplement": "\u0750\u200d\u0750", "Arabic extended": "\u08a0\u200c\u0628",
                 "Hindi": "\u0915\u094d\u200d\u0937", "Bengali": "\u0995\u09cd\u200c\u09b7",
                 "Sinhala": "\u0d9a\u0dca\u200d\u0dbb"}
        for name, word in words.items():
            with self.subTest(name):
                fields = {k: f"{word} {word}" for k in ("title", "given", "when", "then", "mustNot")}
                data = self.adopt(self.beh(area="snags " + word, **fields))
                self.assertEqual(data["skipped"], [])
                self.assertEqual(data["features"][0]["criteria"][0]["expected"], fields["then"])
        self.assertEqual((adopt.ARABIC, adopt.INDIC),
                         (((0x600, 0x6FF), (0x750, 0x77F), (0x870, 0x8FF)), (0x900, 0xDFF)))  # as documented
        self.assertEqual([adopt._script(c) for c in "\u0620\u06ff\u0750\u077f\u08ff\u0900\u0dba\u0e01"],
                         ["Arabic"] * 5 + [0x900 >> 7, 0xD80 >> 7, None])
        self.assertEqual(adopt._hidden("\u200c\u0645"), ["U+200C"])  # the end of a text is no neighbour of its start
        fa = words["Persian"]
        for text in ("\u06f1\u06f2\u200c\u0645\u0627\u0647\u0647", "12\u200c\u0645\u0627\u0647\u0647", "\u0967\u200d\u0915",  # after a digit
                     "\u0645\u200c", "\u0645\u200c \u0634", "\u0645\u200c. \u0634", "(\u0645\u200c)", "\u0645\u200c+\u0634", "\u0645\u200c\n\u0634",  # at a word end
                     "\u0c15\u0c4d\u200c", "\u0d28\u0d4d\u200d \u0d15"):
            with self.subTest(ascii(text)):
                data = self.adopt(self.beh(title=text.replace("\n", " "), then=text))
                self.assertEqual((data["skipped"], data["notes"]), ([], []))
                self.assertEqual(data["features"][0]["criteria"][0]["expected"], text)
                self.assertTrue(data["features"][0]["statement"].endswith(text.replace("\n", " ")))  # not cut: whole
        for text, code in (("a\u200cb", "200C"), ("\u200c\u0645", "200C"), ("\u0645 \u200c\u0645", "200C"),
                           ("\u0645\u200c\u200c\u0634", "200C"), ("\u0645\u200ca", "200C"), ("\u0645\u200c5", "200C"),
                           ("a\u200c", "200C"), ("5\u200c", "200C"), ("5\u200ca", "200C"), ("\u0661\u200c\u0662", "200C"),
                           ("\u06f1\u200c\u0915", "200C"), ("\u0967\u200d\u0645", "200D"), ("\u00b2\u200d\u0645", "200D"), ("\u0bf0\u200d\u0b95", "200D"),
                           ("a\u200c\u0645", "200C"), ("\u0645\u200c\u0915", "200C"), ("\u0915\u200d\u0995", "200D"),
                           ("\u05d0\u200c\u05d1", "200C"), ("\u1820\u200d\u1820", "200D"), ("\ufe8e\u200c\ufe8e", "200C"),
                           ("\U0001f468\u200d\U0001f4bb", "200D"), ("\u0645\u200b\u0634", "200B"), ("\u0645\u2060\u0634", "2060"),
                           ("\u0915\u00ad\u0915", "00AD"), ("\u0645\u061c\u0634", "061C"), ("\u0645 \U000e0041", "E0041")):
            with self.subTest(ascii(text)):
                for field in ("then", "title"):
                    data = self.adopt(self.beh(**{field: "x " + text}), write=True)
                    self.assertEqual(data["skipped"][0]["reason"], "its text holds a format character that shows nothing: "
                                     f"U+{code} in {field}; remove it from behaviours.json")
        data = self.adopt(self.beh(given="a\u200bb\u200b", then="".join(f"x{chr(c)}" for c in range(0x2060, 0x2065)) + "\u00ad"))
        self.assertIn("U+200B in given; U+2060, U+2061, U+2062, U+2063, U+2064 and 1 more in then; remove",
                      data["skipped"][0]["reason"])
        self.assertNotIn("features", self.read_plan())
        self.seed_text(fa)

    def test_direction_marks_beside_hebrew_and_arabic_are_removed_with_a_note(self):
        he, ar = "\u05e9\u05dc\u05d5\u05dd", "\u0645\u0631\u062d\u0628\u0627"
        for word in (he, ar):
            for text, clean in ((f"{word}\u200e", word), (f"\u200f{word}", word), (f"{word}!\u200f", word + "!"),
                                (f"{word} (\u200e12\u200e) PDF", f"{word} (12) PDF"), (f"PDF\u200f, {word}", f"PDF, {word}"),
                                (f"{word}\u05b0\u200e\u200f", word + "\u05b0")):
                with self.subTest(ascii(text)):
                    fields = {k: text for k in ("title", "given", "when", "then", "mustNot")}
                    data = self.adopt(self.beh(area="snags " + text, **fields))
                    self.assertEqual(data["skipped"], [])
                    f = data["features"][0]
                    self.assertEqual((f["title"], f["statement"]), ("Snags " + clean, "Learned from study S-app: " + clean))
                    c = f["criteria"][0]
                    self.assertEqual([c[k] for k in ("scenario", "action", "expected", "mustNot")], [clean] * 4)
                    self.assertEqual(len(data["notes"]), 1)
                    self.assertRegex(data["notes"][0], r"^behaviour B-one: left out direction marks that show nothing \(U\+200[EF]"
                                     r"(, U\+200F)?\) in area, title, given, when, then, mustNot$")
        for text in ("a\u200eb", "\u200fabc", "12\u200e", f"{he} abc\u200edef", f"{he} abc\u200e", "\u0915\u200e"):
            with self.subTest(ascii(text)):
                data = self.adopt(self.beh(then=text))
                self.assertRegex(data["skipped"][0]["reason"], r"U\+200[EF] in then")
                self.assertEqual(data["notes"], [])
        data = self.adopt(self.beh(then=f"\u0645\u200c\u200e {ar}"))  # a joiner is judged in the text as it is stored
        self.assertEqual(data["features"][0]["criteria"][0]["expected"], f"\u0645\u200c {ar}")
        self.assertIn("U+200C", self.adopt(self.beh(then=f"{ar} \u200f\u200c{ar}"))["skipped"][0]["reason"])
        # what is stored is judged, and what was written
        key, slash = FT.SECRETS["aws-key"], chr(92)
        for text, why in ((f"{he} \u200e{key}", "credential"), (f"{he}\u200e{key}", "credential"), (f"{he}\u200e password\u200f: hunter2", "credential"),
                          (f"{he}\u200eC:{slash}Users{slash}x", "path of this machine"),
                          (f"{he} 1\u200eC:{slash}Users{slash}x", "path of this machine"),  # only the raw text shows it
                          (f"{he} \u200ejane.doe\u200e" + "@" + "acme.example.com", "e-mail")):
            with self.subTest(ascii(text)):
                self.assertIn(why, self.adopt(self.beh(then=text), write=True)["skipped"][0]["reason"])
        self.assertNotIn("features", self.read_plan())
        text = " ".join([he] * 12)
        self.ev = self.make([fact("note.x", "k", excerpt=text)], replace=True)["note.x", "k"]
        self.assertIn("behaviour-copied-text", self.adopt(self.beh(then="\u200f".join(text)))["skipped"][0]["reason"])
        self.write(self.beh(then=he + "\u200e"), self.beh("B-two", status="candidate", then=he + "\u200e"))
        said = self.run_cmd("adopt", json=False)[1]
        self.assertIn("note: behaviour B-one: left out direction marks that show nothing (U+200E) in then\n", said)
        self.assertNotIn("behaviour B-two: left", said)
        self.assertTrue(self.adopt(write=True)["written"])
        self.assertEqual(self.read_plan()["features"][0]["criteria"][0]["expected"], he)
        self.assertEqual(self.adopt(write=True)["notes"], [])  # already adopted: nothing is changed

    def test_areas_that_become_one_feature_are_named(self):
        data = self.adopt(self.beh("B-1", area="C"), self.beh("B-2", area="C++"), self.beh("B-3", area="C#"), self.beh("B-4", area="x y"),
                          self.beh("B-5", area="X  Y"), self.beh("B-6", area="C%", status="candidate"))
        self.assertEqual((data["refusal"], len(data["features"])), (None, 2))
        self.assertEqual(data["notes"], ["the areas C, C#, C++ go into one feature, F-c"])
        self.assertIn("note: the areas C, C#, C++ go into one feature, F-c\n", self.run_cmd("adopt", json=False)[1])
        self.assertEqual(self.adopt(behaviour=["B-1", "B-4"])["notes"], [])

    def seed_text(self, fa):
        """What is cut never ends in a joiner, and a joiner makes no other area and hides no copy."""
        at = 300 - len("Confirm: WHEN ") - 3
        data = self.adopt(self.beh(when="x" * at + fa + " y", uncertainty="high", uncertaintyNote="n"))
        self.assertEqual(data["skipped"], [])
        self.assertTrue(data["unknowns"][0]["question"].endswith("x" + fa[:2]))
        at = 300 - len("Learned from study S-app: ") - 3
        data = self.adopt(self.beh(title="x" * at + fa + " y"))
        self.assertEqual(data["skipped"], [])
        self.assertTrue(data["features"][0]["statement"].endswith("x" + fa[:2]))
        plain = fa.replace("\u200c", "")
        data = self.adopt(self.beh(area="snags " + fa), self.beh("B-two", area="snags " + plain))
        self.assertEqual((data["refusal"], len(data["features"])), (None, 1))
        text = " ".join([plain] * 12)
        self.ev = self.make([fact("note.x", "k", excerpt=text)], replace=True)["note.x", "k"]
        for copy in (" ".join([fa] * 12), "\u200c".join(text)):
            self.assertIn("behaviour-copied-text", self.adopt(self.beh(then=copy))["skipped"][0]["reason"])
        with mock.patch.object(synth.CopyCheck, "_prepare", lambda c, whole=synth.CopyCheck._prepare: whole(c)[:1]):
            self.assertEqual([e["code"] for e in self.check()["errors"]], ["behaviour-copied-text"])  # pass 1 alone
        self.ev = self.make([fact("note.x", "k", excerpt=" ".join([fa] * 12))], replace=True)["note.x", "k"]
        self.assertIn("behaviour-copied-text", self.adopt(self.beh(then=text))["skipped"][0]["reason"])

    def test_line_breaks_and_format_characters(self):
        for field in ("title", "area"):
            for text in ("Log\n# Head", "Log\tit", "Log\rit"):
                data = self.adopt(self.beh(**{field: text}))
                self.assertIn("its title or area holds a line break", data["skipped"][0]["reason"])
        for field in ("area", "title", "given", "when", "then", "mustNot"):
            for c in "\u202e\u200b\u2066\u00ad\ufeff":
                data = self.adopt(self.beh(**{field: f"Log{c} it"}))
                self.assertIn(f"U+{ord(c):04X} in {field}", data["skipped"][0]["reason"], (field, ascii(c)))

    def test_text_is_judged_raw_and_as_json_writes_it(self):
        for json_only in (True, False):
            with mock.patch.object(safety, "scrub", lambda t, j=json_only: (t, {"x": 1} if t[:1] == '"' and j or
                                                                            t[:1] != '"' and not j else {})):
                self.assertIn("credential", adopt._unfit(self.root, {"then": "abc"}))

    def test_joined_titles_are_judged(self):
        """Neighbours in the file may belong to other areas; the statement joins titles of one area."""
        parts = [self.beh("B-1", title="x " + COPY[:30]), self.beh("B-2", area="other", title=OWN),
                 self.beh("B-3", title=COPY[30:])]
        self.assertEqual(self.check(*parts)["errors"], [])
        data = self.adopt()
        self.assertEqual([f["id"] for f in data["features"]], ["F-other"])
        self.assertEqual({s["behaviour"] for s in data["skipped"]}, {"B-1", "B-3"})
        self.assertIn("read one after another", data["skipped"][0]["reason"])
        self.plan(features=[{"id": "F-snags", "title": "T", "statement": "S", "kind": "add", "owner": "lead",
                             "draft": True}])
        self.assertEqual(len(self.adopt()["features"][0]["criteria"]), 2)  # an existing statement is not written
        self.plan()
        long = [self.beh("B-0", title="t" * 230), parts[0], parts[1], parts[2]]
        self.assertEqual([f["id"] for f in self.adopt(*long)["features"]], ["F-other"])  # judged before the cut
        with mock.patch.object(adopt, "_unfit", lambda root, fields, made=(), raw=(): "cut" if any(
                len(x) == 300 - len("Learned from study S-app: ") for x in made) else None):
            data = self.adopt(self.beh("B-0", title="t" * 280), self.beh("B-1"))  # and after it
            self.assertEqual({s["reason"] for s in data["skipped"]}, {"cut"})
        key = FT.SECRETS["slack"]
        self.assertTrue(adopt._unfit(self.root, {"title": "a", "then": key}))

    def test_unknown_ids_fit_2_2(self):
        taken, suffix = {"U-a", "U-a-2"}, {}
        ids = [adopt._unknown("S-a", "F-a", self.fields(title=t), taken, suffix)["id"] for t in ("A", "a!", "認", "証",
                                                                                                  "t" * 90, "t" * 91)]
        self.assertEqual(ids[:4], ["U-a-3", "U-a-4", "U-x", "U-x-2"])
        for i in ids:
            self.assertRegex(i, r"^U-[a-z0-9][a-z0-9-]{0,47}$")
        self.assertEqual(adopt._question(self.fields(then=None)), "Confirm: WHEN A user saves a snag THEN ?")

    def fields(self, **kw):
        return synth.read_fields(self.beh(**kw))

    def test_a_plan_change_made_meanwhile_is_kept(self):
        self.write(self.beh())
        real = core.state_lock

        def slow(root):  # an editor saves the plan after adopt read it and before it takes the lock
            plan = self.read_plan()
            plan["decisions"] = [{"id": "D-1", "decision": "Kept"}]
            plan["features"] = [{"id": "F-snags", "title": "T", "statement": "S", "kind": "add", "owner": "lead",
                                 "draft": True}]
            self.plan_path.write_text(json.dumps(plan), encoding="utf-8")
            return real(root)
        with mock.patch.object(core, "state_lock", slow):
            data = self.adopt(write=True)
        plan = self.read_plan()
        self.assertEqual(plan["decisions"], [{"id": "D-1", "decision": "Kept"}])
        self.assertEqual((plan["features"][0]["title"], len(plan["features"][0]["criteria"])), ("T", 1))
        self.assertEqual(data["features"], plan["features"])

        def gone(root):  # the owner is taken off the roster meanwhile
            self.plan(roster=roster("dev"))
            return real(root)
        self.plan(roster=roster("lead"))
        with mock.patch.object(core, "state_lock", gone):
            self.refused("unknown-roster", 1, self.adopt, write=True)
        self.assertNotIn("features", self.read_plan())

        def done(root):  # another adoption of the same behaviour got there first
            with mock.patch.object(core, "state_lock", real):
                self.adopt(write=True)
            self.saved = self.snapshot()
            return real(root)
        self.plan()
        with mock.patch.object(core, "state_lock", done):
            self.assertFalse(self.adopt(write=True)["written"])
        self.assertEqual(self.snapshot(), self.saved)
        self.plan()
        self.assertIn("Written to blueprint.json: 1 features, 0 unknowns.", self.run_cmd("adopt", json=False,
                                                                                         write=True)[1])

    def test_a_failed_write_leaves_the_old_state_and_every_write_is_held(self):
        self.write(self.beh())
        before = self.snapshot()
        for error in (OSError(28, "no space"), KeyboardInterrupt()):
            for name in ("bp.core.open", "os.replace"):
                real = open if name.endswith("open") else None

                def fail(path, *a, error=error, real=real, **k):
                    if real and not str(path).endswith(".tmp"):
                        return real(path, *a, **k)
                    raise error
                with mock.patch(name, fail, create=True):
                    if isinstance(error, OSError):
                        self.refused("write-failed", 1, self.adopt, write=True)
                    else:
                        self.assertRaises(KeyboardInterrupt, self.adopt, write=True)
                self.assertEqual(self.snapshot(), before)
        with mock.patch.object(safety, "is_link", lambda p: Path(p).name == "blueprint.json"):
            self.refused("write-failed", 1, self.adopt, write=True)
        self.assertEqual(self.snapshot(), before)
        for error, want in ((OSError("odd"), "(error)"), (OSError(28, "no space"), "(no space)")):
            with mock.patch.object(core, "write_json", side_effect=error):
                self.assertIn(want, self.refused("write-failed", 1, self.adopt, write=True).message)
        seen, write, log = [], core.write_json, core.append_log
        with mock.patch.object(core, "write_json", lambda *a: (seen.append(core._holding(self.root)), write(*a))), \
                mock.patch.object(core, "append_log", lambda *a: (seen.append(core._holding(self.root)), log(*a))):
            self.adopt(write=True)
        self.assertEqual(seen, [True, True])

    def test_a_log_that_cannot_be_written_is_a_warning(self):
        self.write(self.beh())
        for error, want in ((OSError("odd"), "error"), (OSError(28, "no space"), "no space")):
            self.plan()
            err = io.StringIO()
            with mock.patch.object(core, "append_log", side_effect=error), contextlib.redirect_stderr(err):
                self.assertTrue(self.adopt(write=True)["written"])
            self.assertEqual("warning: the adoption was not logged: " + want, err.getvalue().strip())
        self.assertEqual(len(self.read_plan()["features"]), 1)

    def test_a_held_lock_is_state_busy(self):
        self.write(self.beh())
        with core.state_lock(self.root):
            r = S.run_script(S.LAUNCHER, ["study", "adopt", "S-app", "--owner", "lead", "--write", "--json", "--root",
                                          self.root], self.root, env=S.tool_env(BLUEPRINT_LOCK_TIMEOUT="1"))
        self.assertEqual((r.returncode, json.loads(r.stdout)["error"]["code"]), (1, "state-busy"))
        self.assertNotIn("features", self.read_plan())

    def test_two_adoptions_at_once_lose_nothing(self):
        self.write(*[self.beh(f"B-{n}", area=f"a{n % 3}") for n in range(12)])
        errors = []

        def one(n):
            r = S.run_script(S.LAUNCHER, ["study", "adopt", "S-app", "--owner", "lead", "--write", "--behaviour",
                                          *[f"B-{k}" for k in range(n, 12, 3)], "--root", self.root], self.root)
            if r.returncode:
                errors.append(r.stderr)
        threads = [threading.Thread(target=one, args=(n,)) for n in (0, 1, 2, 0)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual(errors, [])
        found = [c["from"] for f in self.read_plan()["features"] for c in f["criteria"]]
        self.assertEqual(sorted(found), sorted(f"S-app/B-{n}" for n in range(12)))
        lines = (self.root / ".blueprint/log.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum(json.loads(x)["event"] == "adopt" for x in lines), 3)


# ------------------------------------------------------------------------------------------------ the whole way

class EndToEndTest(Base):
    def cli(self, *args, **env):
        return S.run_script(S.LAUNCHER, [*args, "--root", self.root], self.root, env=S.tool_env(**env))

    def test_from_evidence_to_a_valid_plan_without_a_leak(self):
        self.make([fact("source.route", "GET /snags/{id}", excerpt=COPY)])
        r = self.cli("study", "synth", "S-app")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"^1 candidates added, 0 kept\. Next: edit behaviours\.json, then .*study check S-app")
        self.assertEqual(self.cli("study", "check", "S-app").returncode, 0)
        b = self.read()[0]
        self.write(dict(b, status="reviewed"))
        r = self.cli("study", "check", "S-app", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["data"]["errors"][0]["code"]), (1, "behaviour-incomplete"))
        good = dict(b, status="reviewed", then="The snag is returned", basis="observed", uncertainty="low")
        self.write(good, dict(good, id="B-copy", then=COPY))  # the control: a copy that must be left out
        r = self.cli("study", "adopt", "S-app", "--owner", "lead", "--write")
        self.assertIn("skipped B-copy: study check: behaviour-copied-text", r.stdout)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("validate", "--json")
        found = json.loads(r.stdout)["data"]
        self.assertEqual(found["errors"], [])
        self.assertIn("feature-draft", [w["code"] for w in found["warnings"]])
        machine = machine_strings(self.tmp, self.root)
        texts = project_text(self.root)
        for name in (".blueprint/blueprint.json", ".blueprint/log.jsonl", ".blueprint/studies/S-app/behaviours.json"):
            self.assertEqual(leaks(texts[name], machine), [], name)
            self.assertTrue(leaks(texts[name] + str(self.root), machine))  # the control: the scan would see one
            self.assertEqual(COPY in texts[name], "behaviours" in name, name)  # it stays where its author wrote it
        r = self.cli("study", "adopt", "S-app", "--owner", "ghost", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["error"]["code"]), (1, "unknown-roster"))
        self.assertNotIn("ghost", r.stdout)


    def test_text_inside_a_tag_is_compared(self):
        """What stands in an attribute, a comment or code between < and > is text of the app too, escaped or not."""
        def js(t):
            return json.dumps(t)[1:-1]

        def named(t):
            return t.replace("\u00e9", "&eacute;")

        def decimal(t):
            return t.replace("\u00e9", "&#233;")
        shapes = {
            "plain": "{}".format, "js string": lambda t: f'"{js(t)}"', "entities": named,
            "attribute": '<input placeholder="{}">'.format, "attribute, entities": lambda t: f'<input placeholder="{named(t)}">',
            "attribute, decimal": lambda t: f'<img alt="{decimal(t)}" src=x>',
            "jsx": lambda t: f'<Toast message={{"{js(t)}"}} />',
            "spaces": lambda t: '<b aria-label="' + t.replace(" ", "&nbsp;") + '">',
            "comparison": lambda t: f'e<t?n("{js(t)}"):r>2', "arrow": lambda t: f'a<b&&show("{js(t)}",()=>x)',
            "joined": lambda t: '"' + t[:25] + '"+"' + t[25:50] + '"+"' + t[50:] + '"',
            "joined, line": lambda t: '"' + t[:30] + '\\n" + "' + t[30:] + '"',
            "open tag": lambda t: f'<p class="x" title="{named(t)}', "tagged": lambda t: f"<p>{named(t)}</p>",
            "resource": lambda t: '<string name="sent">' + t.replace(" ", " \\u0020", 1) + "</string>",
            "comment": lambda t: f"<!-- {named(t)} -->"}
        rng = random.Random(3)
        texts = [" ".join("".join(rng.choice("bcdfglmnprst") + rng.choice("aiou") for _ in range(3)) + ("\u00e9" if n in (2, 6) else "")
                          for n in range(9)) for _ in shapes]
        lines = [form(t) for form, t in zip(shapes.values(), texts)]
        self.assertLessEqual(max(map(len, lines)), 160)
        self.put("seen.html", "\n".join(lines) + "\n", self.root)
        self.make([fact("source.route", "GET /x")], sid="S-raw")
        self.ev = None
        for n in range(len(lines)):
            r = self.cli("evidence", "add", "--study", "S-raw", "--kind", "note.screen", "--key", f"n{n}", "--claim", "Seen.",
                         "--basis", "observed", "--path", "seen.html", "--line", str(n + 1))
            self.assertEqual(r.returncode, 0, r.stderr)
        self.make([fact("note.screen", f"n{n}", excerpt=t) for n, t in enumerate(texts)], sid="S-read")
        for sid, said in (("S-raw", texts), ("S-read", lines)):
            ids = {r["key"]: r["id"] for r in evidence.load(self.root, sid)}
            # an area and an own title keep the behaviours apart
            self.write(*[self.beh(f"B-{n}", then=t, title=f"Item {n}", area=f"a{n}", evidence=[ids[f"n{n}"]])
                         for n, t in enumerate(said)], sid=sid)
            r = self.cli("study", "check", sid, "--json")
            found = {e["entry"].rsplit("-", 1)[1] for e in json.loads(r.stdout)["data"]["errors"] if e["code"] == "behaviour-copied-text"}
            self.assertEqual([s for n, s in enumerate(shapes) if str(n) not in found], [], sid)
            r = self.cli("study", "adopt", sid, "--owner", "lead", "--write", "--json")
            data = json.loads(r.stdout)["data"]
            self.assertEqual((data["features"], len(data["skipped"])), ([], len(shapes)), sid)
        self.write(self.beh(evidence=[ids["n0"]]), sid="S-read")  # the control: the author's own words are adopted
        self.assertEqual(len(self.adopt(sid="S-read")["features"]), 1)


class LanesTest(Base):
    def test_what_synth_writes_from_a_lane_is_adopted(self):
        """The words of the tool itself are never copied text: from the studies of four lanes to the plan."""
        import fixtures_archives as FA
        from bp.study import datafiles, mobile, source, web
        apk = FA.SNAGDESK_MANIFEST, FA.SNAGDESK_STRINGS, FA.SNAGDESK_TYPES
        for name, lane, make in (("har", web, lambda p: FT.make_har(p / "a.har")), ("js", web, lambda p: FT.write_bundle(p / "a.js")),
                                 ("site", web, lambda p: FT.make_site(p / "site")), ("repo", source, lambda p: FT.make_repo(p / "repo")),
                                 ("apk", mobile, lambda p: FA.make_apk(p / "a.apk", *apk)),
                                 ("ipa", mobile, lambda p: FA.make_ipa(p / "a.ipa", FA.IPA_INFO)),
                                 ("openapi", datafiles, lambda p: FT.make_openapi_json(p / "a.json")), ("graphql", datafiles, lambda p: FT.make_graphql(p / "a.graphql")),
                                 ("proto", datafiles, lambda p: FT.make_proto(p / "a.proto"))):
            with self.subTest(name):
                folder = self.tmp / name
                folder.mkdir()
                make(folder)
                sid = "S-" + name
                engine.run_study(self.root, lane.LANE, next(folder.iterdir()), study_id=sid, lanes=[lane], authorization=LICENCE)
                self.run_cmd("synth", sid=sid)
                made = self.read(sid)
                self.assertTrue(made)
                for how in ({}, {"basis": "observed", "uncertainty": "low"}):
                    self.write(*[dict(b, status="reviewed", then=OWN, **how) for b in made], sid=sid)
                    self.assertEqual(self.check(sid=sid)["errors"], [])
                    data = self.adopt(sid=sid)
                    self.assertEqual([s for s in data["skipped"] if not s["reason"].startswith("its area has no letter")], [])
                    self.assertTrue(data["features"])


class PackageTest(unittest.TestCase):
    def test_the_package_scan(self):
        """1.2: no way to run or import anything by name, and only modules above this one."""
        for path in SOURCES:
            text = path.read_text(encoding="utf-8")
            for bad in ("subprocess", "os.system", "ctypes", "importlib", "exec(", "eval(", "compile(", "__import__",
                        "registry", "urllib", "socket", "git_ls_files"):
                self.assertNotIn(bad, text, path.name)
            ast.parse(text, feature_version=(3, 10))

    def test_every_finding_has_a_code(self):
        calls = [n for n in ast.walk(ast.parse(SOURCES[0].read_text(encoding="utf-8")))
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("E", "W")]
        self.assertGreater(len(calls), 8)
        for n in calls:
            self.assertIn("code", [k.arg for k in n.keywords])


# ------------------------------------------------------------------------------------------------ damaged input

class DamageSweepTest(Base):
    """10.7 item 1: every field of 6.11 and every key these modules read, with every JSON type, through every reader."""

    def setUp(self):
        super().setUp()
        self.seed()
        with mock.patch.object(TE, "OWN_SOURCES", SOURCES):
            self.extra = TE.keys_read()
        good = self.beh(given="g", mustNot="m", uncertaintyNote="n", test={"path": "a", "name": "t"},
                        enforcedAt=[{"path": "a", "line": 1, "symbol": "s"}])
        self.assertTrue(set(TE.behaviour_fields()) <= set(good))
        self.good = good
        self.items = [b if spot == ("id",) else dict(b, id=f"B-{n}")
                      for n, (spot, _, b) in enumerate(TE.damaged(good, self.extra))]

    def test_the_fields_are_generated(self):
        self.assertTrue({"area", "title", "given", "when", "then", "mustNot", "trigger", "key", "basis", "uncertainty",
                         "uncertaintyNote", "evidence", "status", "criteria", "from", "superseded"} <= set(self.extra))
        self.assertGreater(len(self.items), 500)

    def test_every_reader(self):
        self.write(*self.items, *TE.JSON_VALUES)
        data = self.check()
        self.assertTrue(data["errors"])
        for write in (False, True):
            got = self.adopt(write=write)
        adopted = {i for f in got["features"] for i in f["source"]["behaviours"]}
        bad = {e["entry"].rsplit("/", 1)[-1] for e in data["errors"]}
        self.assertTrue(adopted)
        self.assertFalse(adopted & bad)
        self.assert_valid()
        self.run_cmd("check", json=False), self.run_cmd("adopt", json=False)
        self.assertEqual(self.run_cmd("synth")[1]["added"], 1)
        self.assertEqual(len(self.read()), len(self.items) + len(TE.JSON_VALUES) + 1)

    def test_every_wrong_type_is_an_error_or_skipped_alone(self):
        for field in ("area", "title", "when", "then", "trigger", "basis", "uncertainty", "status", "evidence", "id"):
            for value in TE.JSON_VALUES:
                if isinstance(value, str) and value.strip() and field in ("area", "title", "when", "then"):
                    continue
                self.write(dict(self.good, **{field: value}))
                self.assertEqual(self.adopt()["features"], [], (field, value))

    def test_damaged_records_and_plans(self):
        rec = evidence.load(self.root, "S-app")[0]
        path = self.root / ".blueprint/studies/S-app/evidence.jsonl"
        shaped = [r if evidence.shape_ok(r) else rec for _, _, r in TE.damaged(rec, self.extra)]
        lines = [dict(r, id="ev-%016x" % n) for n, r in enumerate(shaped)]
        path.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
        self.write(self.beh(evidence=[r["id"] for r in lines]))
        self.check(), self.adopt(), self.run_cmd("synth")
        plan = self.plan(roster=roster("lead"), features=[
            {"id": "F-snags", "title": "T", "statement": "S", "kind": "add", "owner": "lead", "draft": True,
             "criteria": [{"id": "C1", "scenario": "s", "action": "a", "expected": "e", "from": "S-x/B-x"}]}],
            unknowns=[{"id": "U-a", "question": "q", "severity": "low", "status": "open", "from": "S-x/B-y"}])
        for spot, value, new in TE.damaged(plan):
            if spot[0] in ("features", "unknowns", "roster"):
                self.plan_path.write_text(json.dumps(new), encoding="utf-8")
                before = self.plan_path.read_bytes()
                try:
                    with contextlib.redirect_stderr(io.StringIO()):
                        self.adopt(write=True)
                except BlueprintError as e:
                    self.assertIn(e.error, ("bad-shape", "unknown-roster", "plan-invalid"), (spot, value))
                    self.assertEqual(self.plan_path.read_bytes(), before)

    def test_no_command_exits_70(self):
        self.write(*self.items, *TE.JSON_VALUES)
        for args in (["study", "check", "S-app"], ["study", "adopt", "S-app", "--owner", "lead", "--write", "--json"],
                     ["study", "synth", "S-app"], ["study", "show", "S-app"], ["status"]):
            r = S.run_script(S.LAUNCHER, [*args, "--root", self.root], self.root)
            self.assertIn(r.returncode, (0, 1), f"{args}: {r.stderr[-2000:]}")
            self.assertNotIn("unexpected error", r.stderr)


if __name__ == "__main__":
    unittest.main()
