"""W2-E: the evidence store (contract 5): records and content-derived ids, digests, freshness in all four states,
storage under the state lock (parallel writers lose nothing), damaged input, the export bundle, import, the hooks
that give validate the evidence ids and the map its Studies tab, and the `evidence` command.

CLI tests run the launcher of a copy of the skill holding the core and this workstream's files (and the stand-ins a
test names), so they hold whatever sibling modules exist; in-process tests call this workstream's functions directly.
"""
import argparse
import ast
import contextlib
import copy
import functools
import io
import json
import os
import pickle
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest import mock

import support as S

import fixtures_archives as FA
import fixtures_text as FT
from bp import core, evidence
from bp.core import BlueprintError
from bp.study import engine, safety
from bp.version import TOOL_VERSION

from test_study_core import (BS, LANES, MOBILE, OWN_SOURCES, SOURCE, STUB_SOURCE, TempProject, isolated_launcher, leaks,
                             machine_strings, project_text)

DIG = "sha256:" + "ab" * 32


def rec(**kw):
    args = dict(study="S-a", kind="note.fact", key="k", claim="A fact.", basis="observed",
                source={"artifact": ".", "path": "a.txt", "line": 1, "offset": None, "digest": DIG, "excerpt": None},
                by="agent:lead")
    args.update(kw)
    by = args.pop("by")
    return evidence.make_record(args.pop("study"), args.pop("kind"), args.pop("key"), args.pop("claim"),
                                args.pop("basis"), args.pop("source"), by=by, **args)


class RecordTest(unittest.TestCase):
    def test_the_id_is_the_fact_not_the_wording(self):
        a = rec()
        self.assertRegex(a["id"], r"^ev-[0-9a-f]{16}$")
        for other in (rec(claim="Said another way."), rec(study="S-b"), rec(by="tool:web@9.9.9"),
                      rec(data={"x": 1}), rec(limitations=["one"]), rec(links=["ev-" + "0" * 16]),
                      rec(coverage="partial"), rec(at="2027-01-01T00:00:00Z")):
            self.assertEqual(other["id"], a["id"])
        src = dict(a["source"])
        for change in ({"line": 2}, {"path": "b.txt"}, {"digest": "sha256:" + "cd" * 32}, {"offset": 3},
                       {"artifact": "x.apk"}):
            self.assertNotEqual(rec(source=dict(src, **change))["id"], a["id"], change)
        for change in ({"kind": "note.other"}, {"key": "k2"}, {"basis": "inferred"}):
            self.assertNotEqual(rec(**change)["id"], a["id"], change)
        expect = core.content_id("ev-", {"kind": "note.fact", "key": "k", "basis": "observed", "artifact": ".",
                                         "path": "a.txt", "line": 1, "offset": None, "digest": DIG}, 16)
        self.assertEqual(a["id"], expect)

    def test_unsourced_notes_keep_their_claim_in_the_id(self):
        src = {"artifact": ".", "path": None, "line": None, "offset": None, "digest": None, "excerpt": None}
        one, two = rec(source=src, claim="First note."), rec(source=src, claim="Second note.")
        self.assertNotEqual(one["id"], two["id"])
        self.assertEqual(evidence.record_id(one), one["id"])
        self.assertFalse(evidence.edited(one))
        self.assertTrue(evidence.edited(dict(one, claim="hand edited")))

    def test_strings_are_scrubbed_cut_and_cleaned(self):
        secret = FT.SECRETS["aws-key"]
        r = rec(key="k " + secret, claim=f"Uses {secret}\nacross lines.", data={"v": secret, secret: [secret, 1.5],
                                                                               "nan": float("nan")},
                source={"artifact": ".", "path": "a.txt", "line": 3, "offset": None, "digest": DIG,
                        "excerpt": "x " * 75 + secret + " y" * 150},
                limitations=["see " + secret, "see " + secret])
        blob = json.dumps(r)
        self.assertNotIn(secret, blob)
        self.assertEqual(r["claim"], "Uses <secret:aws-key> across lines.")
        self.assertEqual(r["data"]["nan"], None)
        self.assertLessEqual(len(r["source"]["excerpt"]), 160)
        self.assertEqual(r["limitations"], ["see <secret:aws-key>"])
        long = rec(key="k" * 250, claim="c" * 400)
        self.assertEqual((len(long["key"]), len(long["claim"])), (200, 300))
        self.assertIn("key cut to 200 characters", long["limitations"])
        self.assertIn("claim cut to 300 characters", long["limitations"])
        sur = rec(key="k\ud800", claim="c\udfff.")
        json.dumps(sur, ensure_ascii=False).encode("utf-8")
        self.assertEqual(sur["key"], "k\ufffd")

    def test_data_over_4_kb_is_trimmed_with_a_limitation(self):
        r = rec(data={"a": "x" * 3000, "b": list(range(2000)), "c": {"deep": "y" * 5000}, "d": 1})
        self.assertLessEqual(len(core.canonical_json(r["data"])), 4096)
        self.assertIn("data trimmed", r["limitations"])
        self.assertEqual(r["data"]["a"], "x" * 3000)
        self.assertTrue(r["data"]["b"])
        deep = {}
        cur = deep
        for _ in range(60):
            cur["n"] = {}
            cur = cur["n"]
        self.assertIn("data trimmed", rec(data=deep)["limitations"])
        self.assertNotIn("data trimmed", rec(data={"small": 1})["limitations"])

    def test_wrong_fields_are_refused(self):
        for kw in ({"kind": "Bad"}, {"kind": "a"}, {"kind": "a.b\n"}, {"basis": "seen"}, {"coverage": "all"},
                   {"by": "someone"}, {"by": "tool:Web@1"}, {"study": "S-Bad"}, {"key": " "}, {"claim": ""},
                   {"links": ["ev-1"]}, {"data": [1]},
                   {"source": {"artifact": "/abs/x.apk", "path": None, "line": None, "offset": None, "digest": None}},
                   {"source": {"artifact": ".", "path": "/etc/x", "line": None, "offset": None, "digest": None}},
                   {"source": {"artifact": ".", "path": "a/../../x", "line": None, "offset": None, "digest": None}},
                   {"source": {"artifact": ".", "path": "C:/x", "line": None, "offset": None, "digest": None}},
                   {"source": {"artifact": ".", "path": "a\\b", "line": None, "offset": None, "digest": None}},
                   {"source": {"artifact": ".", "path": "a", "line": 0, "offset": None, "digest": None}},
                   {"source": {"artifact": ".", "path": "a", "line": True, "offset": None, "digest": None}},
                   {"source": {"artifact": ".", "path": "a", "line": None, "offset": None, "digest": "sha256:x"}},
                   {"source": {"artifact": ".", "path": "a", "line": None, "offset": None, "digest": None, "x": 1}}):
            with self.assertRaises(ValueError, msg=kw):
                rec(**kw)

    def test_validate_record(self):
        good = rec()
        self.assertEqual(evidence.validate_record(good), [])
        self.assertEqual(evidence.validate_record(dict(good, superseded=True)), [])
        bad = dict(good)
        del bad["kind"]
        self.assertIn("kind is not of the form lane.name", evidence.validate_record(bad))
        self.assertTrue(evidence.validate_record(dict(good, data={"x": "y" * 5000})))
        self.assertTrue(evidence.validate_record(dict(good, source=dict(good["source"], path="/abs"))))
        self.assertTrue(evidence.validate_record(dict(good, superseded="yes")))
        self.assertEqual(evidence.validate_record(5), ["the record is not an object"])


class StoreTest(TempProject):
    def write_lines(self, sid, lines):
        folder = self.root / ".blueprint/studies" / sid
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "evidence.jsonl").write_bytes("".join(lines).encode("utf-8"))

    def test_damaged_lines_are_skipped_and_the_first_of_two_ids_wins(self):
        a, b = rec(), rec(key="k2")
        lines = [json.dumps(a) + "\n", "\n", json.dumps(dict(a, claim="second copy")) + "\n",
                 '{"id": "ev-0000000000000000", "x": NaN}\n', '{"id": "ev-1111111111111111", "x": 1e999}\n',
                 '{"id": "ev-2222222222222222", "s": "\\ud800"}\n', '{"id": "not-an-id"}\n', "[1, 2]\n",
                 "[" * 100_000 + "\n", '{"id": "ev-3333333333333333", "kind"\n', json.dumps(b)[:-5]]
        self.write_lines("S-a", lines)
        recs, bad = evidence.load_info(self.root, "S-a")
        self.assertEqual([r["id"] for r in recs], [a["id"]])
        self.assertEqual(recs[0]["claim"], "A fact.")
        self.assertEqual(bad, 8)
        self.assertEqual(evidence.all_ids(self.root), {a["id"]})

    def test_a_line_without_the_minimum_shape_is_malformed(self):
        good = rec()
        bad = []
        for change in ({"kind": None}, {"kind": ["a"]}, {"kind": {"a": 1}}, {"kind": "Bad"}, {"key": 5},
                       {"claim": None}, {"basis": "seen"}, {"basis": ["observed"]}, {"source": "x"}, {"source": None}):
            r = dict(good, **change)
            r["id"] = "ev-%016x" % (len(bad) + 1)
            bad.append(r)
        only_id = {"id": "ev-00000000000000ff"}
        no_kind = dict(good, id="ev-00000000000000fe")
        del no_kind["kind"]
        self.write_lines("S-a", [json.dumps(r) + "\n" for r in bad + [only_id, no_kind, good]])
        recs, malformed = evidence.load_info(self.root, "S-a")
        self.assertEqual([r["id"] for r in recs], [good["id"]])
        self.assertEqual(malformed, len(bad) + 2)
        self.assertFalse(evidence.shape_ok(no_kind))
        self.assertTrue(evidence.shape_ok(good))

    def test_add_dedups_makes_s_notes_and_repairs_a_cut_line(self):
        r = rec(study="S-notes")
        stored, added = evidence.add(self.root, "S-notes", r)
        self.assertTrue(added)
        self.assertFalse(evidence.add(self.root, "S-notes", r)[1])
        study = evidence.load_study(self.root, "S-notes")
        self.assertEqual((study["kind"], study["target"]["own"], study["counts"]["evidence"]), ("notes", True, 1))
        path = self.root / ".blueprint/studies/S-notes/evidence.jsonl"
        with open(path, "ab") as f:
            f.write(b'{"id": "ev-99')  # a crash in the middle of a line
        evidence.add(self.root, "S-notes", rec(study="S-notes", key="k3"))
        lines = path.read_bytes().split(b"\n")
        self.assertEqual(lines[-1], b"")
        self.assertEqual(len(evidence.load(self.root, "S-notes")), 2)
        with self.assertRaises(BlueprintError) as cm:
            evidence.add(self.root, "S-other", rec(study="S-other"))
        self.assertEqual(cm.exception.error, "study-not-found")
        self.assertIn("event", (self.root / ".blueprint/log.jsonl").read_text(encoding="utf-8"))

    def test_writes_are_atomic_sorted_and_never_through_a_link(self):
        recs = [rec(key=f"k{i}") for i in range(5)]
        evidence.write_study_records(self.root, "S-w", recs + recs[:2])
        got = evidence.load(self.root, "S-w")
        self.assertEqual([r["id"] for r in got], sorted(r["id"] for r in recs))
        folder = self.root / ".blueprint/studies/S-w"
        self.assertEqual([p.name for p in folder.iterdir()], ["evidence.jsonl"])
        outside = self.tmp / "outside"
        outside.mkdir()
        link = self.root / ".blueprint/studies/S-link"
        if not FA._link(link, outside, True):  # a symlink, or a junction on Windows
            self.skipTest("cannot make a symlink or junction here")
        with self.assertRaises(BlueprintError) as cm:
            evidence.write_study_records(self.root, "S-link", recs)
        self.assertEqual(cm.exception.error, "write-failed")
        self.assertEqual(list(outside.iterdir()), [])
        self.assertNotIn("S-link", evidence.study_ids(self.root))

    def test_a_held_lock_is_state_busy_and_writes_nothing(self):
        holder = subprocess.Popen([S.PY, "-B", "-c", "import sys,time; sys.path.insert(0, sys.argv[1]);"
                                   "from bp import core; from pathlib import Path\n"
                                   "with core.state_lock(Path(sys.argv[2])):\n print('held', flush=True); time.sleep(30)",
                                   str(S.SCRIPTS), str(self.root)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        with mock.patch.dict(os.environ, {"BLUEPRINT_LOCK_TIMEOUT": "0.3"}):
            with self.assertRaises(BlueprintError) as cm:
                evidence.add(self.root, "S-notes", rec(study="S-notes"))
        self.assertEqual(cm.exception.error, "state-busy")
        self.assertFalse((self.root / ".blueprint/studies").exists())

    def test_sixteen_parallel_adds_lose_nothing(self):
        launcher = isolated_launcher({})
        procs = [subprocess.Popen([S.PY, str(launcher), "evidence", "add", "--kind", "note.par", "--key", f"k{i}",
                                   "--claim", f"Parallel fact {i}.", "--basis", "inferred", "--root", str(self.root)],
                                  cwd=str(self.root), env=S.tool_env(BLUEPRINT_LOCK_TIMEOUT="120"),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(16)]
        for p in procs:
            out, err = p.communicate(timeout=300)
            self.assertEqual(p.returncode, 0, err)
        text = (self.root / ".blueprint/studies/S-notes/evidence.jsonl").read_text(encoding="utf-8")
        lines = [x for x in text.split("\n") if x]
        self.assertEqual(len(lines), 16)
        self.assertEqual({json.loads(x)["key"] for x in lines}, {f"k{i}" for i in range(16)})
        self.assertEqual(evidence.load_study(self.root, "S-notes")["counts"]["evidence"], 16)
        self.assertEqual(len((self.root / ".blueprint/log.jsonl").read_text(encoding="utf-8").splitlines()), 16)


class DamagedStudyTest(TempProject):
    def test_a_damaged_study_json_is_a_named_error_and_nothing_changes(self):
        engine.run_study(self.root, "source", self.root, study_id="S-d", lanes=[])
        path = self.root / ".blueprint/studies/S-d/study.json"
        for bad in (b"{broken", b"\xff\xfe", b"[]", b'{"id": "S-x"}', b'{"id": "S-d", "kind": "source", "target": 5}',
                    b'{"id": "S-d", "kind": "source", "target": {"name": "x", "own": "yes"}}',
                    b'{"id": "S-d", "kind": "source", "target": {"name": "x", "own": true, "path": "/abs"}}',
                    b'{"id": "S-d", "kind": "source", "x": NaN}', b"[" * 50_000):
            path.write_bytes(bad)
            with self.assertRaises(BlueprintError) as cm:
                evidence.load_study(self.root, "S-d")
            self.assertEqual(cm.exception.error, evidence.BAD_STUDY, bad[:30])
            self.assertEqual(path.read_bytes(), bad)
            r = self.cli("study", "show", "S-d", "--json", extra={})
            self.assertEqual((r.returncode, json.loads(r.stdout)["error"]["code"]), (1, "bad-study"))
            self.assertNotIn("Traceback", r.stderr)
            r = self.cli("study", "list", extra={})
            self.assertEqual(r.returncode, 0)
            self.assertIn("warning: .blueprint/studies/S-d/study.json", r.stderr)
            self.assertEqual(path.read_bytes(), bad)

    def test_a_damaged_behaviours_json_stops_export(self):
        engine.run_study(self.root, "source", self.root, study_id="S-d", lanes=[])
        (self.root / ".blueprint/studies/S-d/behaviours.json").write_text("{nope", encoding="utf-8")
        with self.assertRaises(BlueprintError) as cm:
            evidence.export_bundle(self.root)
        self.assertEqual(cm.exception.error, "bad-study")


class FreshnessTest(TempProject):
    def test_a_folder_study_in_all_four_states(self):
        self.put("src/a.js", "a\r\n")
        self.put("src/b.js", "b\n")
        self.put("src/c.js", "c\n")
        engine.run_study(self.root, "source", self.root / "src", authorization="The project lead allowed this.",
                         lanes=[SOURCE])
        study = evidence.load_study(self.root, "S-src")
        recs = {r["key"]: r for r in evidence.load(self.root, "S-src")}
        self.assertEqual(study["target"]["path"], "src")
        self.put("src/a.js", "a\n")  # only the line ending changed: the proof rule still says fresh
        self.put("src/b.js", "b changed\n")
        (self.root / "src/c.js").unlink()
        states = evidence.freshness_all(self.root, study, list(recs.values()))
        self.assertEqual({k: states[r["id"]] for k, r in recs.items()},
                         {"a.js": "fresh", "b.js": "stale", "c.js": "missing"})
        note = rec(study="S-src", source={"artifact": ".", "path": None, "line": None, "offset": None, "digest": None})
        self.assertEqual(evidence.freshness(self.root, study, note), "unknown")
        self.assertEqual(evidence.freshness(self.root, study, {"id": "x"}), "unknown")
        weird = dict(recs["a.js"], source=dict(recs["a.js"]["source"], path="../outside.js"))
        self.assertEqual(evidence.freshness(self.root, study, weird), "unknown")
        shutil.rmtree(self.root / "src")
        self.assertEqual(set(evidence.freshness_all(self.root, study, list(recs.values())).values()), {"missing"})

    def test_an_archive_study_its_members_and_nested_members(self):
        inner = FA.zip_bytes([FA.ZipEntry("AndroidManifest.xml", "m1")])
        FA.make_xapk(self.root / "app.xapk", {"base.apk": inner}, files={"manifest.json": "{}"})
        engine.run_study(self.root, "mobile", self.root / "app.xapk", own=True, lanes=[MOBILE])
        study = evidence.load_study(self.root, "S-app")
        recs = {r["key"]: r for r in evidence.load(self.root, "S-app")}
        self.assertEqual(set(recs), {"base.apk!/AndroidManifest.xml", "manifest.json"})
        self.assertEqual(set(evidence.freshness_all(self.root, study, list(recs.values())).values()), {"fresh"})
        changed = FA.zip_bytes([FA.ZipEntry("AndroidManifest.xml", "m2")])
        FA.make_xapk(self.root / "app.xapk", {"base.apk": changed}, files={"manifest.json": "{}"})
        states = evidence.freshness_all(self.root, study, list(recs.values()))
        self.assertEqual(states[recs["base.apk!/AndroidManifest.xml"]["id"]], "stale")
        self.assertEqual(states[recs["manifest.json"]["id"]], "fresh")
        FA.make_xapk(self.root / "app.xapk", {"base.apk": changed})
        self.assertEqual(evidence.freshness(self.root, study, recs["manifest.json"]), "missing")
        (self.root / "app.xapk").unlink()
        self.assertEqual(evidence.freshness(self.root, study, recs["manifest.json"]), "missing")

    def test_a_target_outside_the_project_needs_target_and_unknown_suffixes_need_a_resolver(self):
        p = FA.make_apk(self.tmp / "vendor.apk", FA.SNAGDESK_MANIFEST, None, None, files={"assets/x.blob": "x"})
        engine.run_study(self.root, "mobile", p, own=True, lanes=[MOBILE])
        study = evidence.load_study(self.root, "S-vendor")
        recs = evidence.load(self.root, "S-vendor")
        self.assertEqual(set(evidence.freshness_all(self.root, study, recs).values()), {"unknown"})
        self.assertEqual(set(evidence.freshness_all(self.root, study, recs, target=p).values()), {"fresh"})
        nested = dict(recs[0], source=dict(recs[0]["source"], path="assets/x.blob!/inside.txt"))
        study_changed = dict(study, target=dict(study["target"], digest=None))  # no fast path
        self.assertEqual(evidence.freshness(self.root, study_changed, nested, target=p), "unknown")
        calls = []

        def blob(outer, inner, budget):
            calls.append(inner)
            if inner != "inside.txt":
                raise safety.Skip(safety.MISSING)
            return b"inner bytes"
        nested["source"]["digest"] = core.sha256_bytes(b"inner bytes")
        self.assertEqual(evidence.freshness(self.root, study_changed, nested, target=p, resolvers={".blob": blob}),
                         "fresh")
        nested["source"]["path"] = "assets/x.blob!/gone.txt"
        self.assertEqual(evidence.freshness(self.root, study_changed, nested, target=p, resolvers={".blob": blob}),
                         "missing")
        self.assertEqual(calls, ["inside.txt", "gone.txt"])


class BundleTest(TempProject):
    def make_store(self):
        self.put("src/a.js", "a\n" + FT.SECRETS["slack"] + "\n")
        engine.run_study(self.root, "source", self.root, study_id="S-one", lanes=[SOURCE])
        evidence.add(self.root, "S-notes", rec(study="S-notes"))
        (self.root / ".blueprint/studies/S-one/behaviours.json").write_text(json.dumps(
            {"study": "S-one", "behaviours": [{"id": "B-0123456789ab", "status": "candidate"}]}), encoding="utf-8")

    def test_export_is_byte_identical_and_sorted(self):
        self.make_store()
        out1, out2 = self.tmp / "one.json", self.tmp / "two.json"
        r1 = self.cli("evidence", "export", "--out", out1, extra={})
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self.cli("evidence", "export", "--out", out2, extra={}).returncode, 0)
        self.assertEqual(out1.read_bytes(), out2.read_bytes())
        self.assertRegex(r1.stdout, r"^Wrote 2 studies, \d+ records to ")
        bundle = json.loads(out1.read_text(encoding="utf-8"))
        self.assertEqual(list(bundle), ["format", "tool", "studies", "records", "behaviours"])
        self.assertEqual((bundle["format"], bundle["tool"]), ("app-blueprint-evidence/1", TOOL_VERSION))
        self.assertEqual([s["id"] for s in bundle["studies"]], ["S-notes", "S-one"])
        self.assertEqual([r["id"] for r in bundle["records"]], sorted(r["id"] for r in bundle["records"]))
        self.assertEqual(bundle["behaviours"][0]["study"], "S-one")
        self.assertNotIn(FT.SECRETS["slack"], out1.read_text(encoding="utf-8"))
        only = evidence.export_bundle(self.root, ["S-notes"])
        self.assertEqual([s["id"] for s in only["studies"]], ["S-notes"])
        self.assertEqual(self.cli("evidence", "export", "--out", out1, "--study", "S-zzz", extra={}).returncode, 1)

    def test_import_merges_and_counts(self):
        self.make_store()
        bundle = evidence.export_bundle(self.root)
        other = TempProject()
        other.setUp()
        self.addCleanup(other.doCleanups)
        counts = evidence.import_bundle(other.root, bundle)
        self.assertEqual(counts["studies"], {"added": 2, "duplicate": 0, "conflict": 0, "malformed": 0})
        self.assertEqual(counts["records"]["added"], len(bundle["records"]))
        self.assertEqual(counts["behaviours"]["added"], 1)
        again = evidence.import_bundle(other.root, bundle)
        self.assertEqual((again["added"], again["conflict"], again["malformed"]), (0, 0, 0))
        self.assertEqual(again["duplicate"], 2 + len(bundle["records"]) + 1)
        changed = json.loads(json.dumps(bundle))
        changed["studies"][0]["at"] = "2000-01-01T00:00:00Z"
        changed["records"][0]["claim"] = "Another claim."
        changed["behaviours"][0]["behaviours"][0]["status"] = "reviewed"
        bad = dict(changed["records"][1])
        del bad["kind"]
        changed["records"].append(bad)
        changed["records"].append(dict(changed["records"][1], study="S-elsewhere"))
        third = evidence.import_bundle(other.root, changed)
        self.assertEqual(third["studies"]["conflict"], 1)
        self.assertEqual(third["records"]["conflict"], 1)
        self.assertEqual(third["records"]["malformed"], 2)
        self.assertEqual(third["behaviours"]["conflict"], 1)
        self.assertEqual(evidence.load(other.root, "S-one")[0]["claim"], evidence.load(self.root, "S-one")[0]["claim"])

    def test_a_file_that_is_not_a_bundle_is_refused(self):
        cases = [b"", b"not json", b'{"format": "rea"}', b'{"format": "app-blueprint-evidence/1", "records": 5}',
                 b'{"format": "app-blueprint-evidence/1", "x": NaN}', b"[" * 100_000, b"\xff\xfe",
                 b'{"format": "app-blueprint-evidence/1", "s": "\\ud800"}']
        for i, data in enumerate(cases):
            p = self.put(f"b{i}.json", data, self.tmp)
            r = self.cli("evidence", "import", p, "--json", extra={})
            self.assertEqual(r.returncode, 1, data[:20])
            self.assertEqual(json.loads(r.stdout)["error"]["code"], "bad-bundle")
            self.assertNotIn("Traceback", r.stderr)
        r = self.cli("evidence", "import", self.tmp / "none.json", "--json", extra={})
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "bad-bundle")
        self.assertFalse((self.root / ".blueprint/studies").exists())

    def test_import_through_the_cli(self):
        self.make_store()
        out = self.tmp / "b.json"
        self.assertEqual(self.cli("evidence", "export", "--out", out, extra={}).returncode, 0)
        other = TempProject()
        other.setUp()
        self.addCleanup(other.doCleanups)
        r = other.cli("evidence", "import", out, "--json", extra={})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["data"]["conflict"], 0)
        r = other.cli("evidence", "import", out, extra={})
        self.assertIn("0 added", r.stdout)


class EvidenceCommandTest(TempProject):
    def test_add_list_show_stale(self):
        self.put("docs/a.md", "line one\n" + FT.SECRETS["github-token"] + " here\n")
        r = self.cli("evidence", "add", "--kind", "note.doc", "--key", "a", "--claim", "The doc says so.", "--basis",
                     "observed", "--path", "docs/a.md", "--line", "2", "--by", "lead", "--limitation", "only line 2",
                     "--json", extra={})
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["command"], "evidence add")
        got = out["data"]["record"]
        self.assertEqual((got["study"], got["by"], got["coverage"]), ("S-notes", "agent:lead", "unknown"))
        self.assertEqual(got["source"]["path"], "docs/a.md")
        self.assertEqual(got["source"]["digest"], core.proof_digest(self.root / "docs/a.md"))
        self.assertEqual(got["source"]["excerpt"], "<secret:github-token> here")
        r = self.cli("evidence", "add", "--kind", "note.idea", "--key", "x", "--claim", "An idea.", "--basis",
                     "inferred", "--link", got["id"], extra={})
        self.assertRegex(r.stdout, r"^Recorded ev-[0-9a-f]{16} in S-notes\.")
        r = self.cli("evidence", "list", extra={})
        self.assertIn(f"{got['id']}  observed  The doc says so.", r.stdout)  # no freshness without --stale
        rows = json.loads(self.cli("evidence", "list", "--json", extra={}).stdout)["data"]["records"]
        self.assertEqual({x["freshness"] for x in rows}, {None})
        self.put("docs/a.md", "changed\n")
        r = self.cli("evidence", "list", "--stale", "--json", extra={})
        rows = json.loads(r.stdout)["data"]["records"]
        self.assertEqual([(x["id"], x["freshness"]) for x in rows], [(got["id"], "stale")])
        self.assertIn("⚠ stale", self.cli("evidence", "list", "--stale", extra={}).stdout)
        r = self.cli("evidence", "show", got["id"], "--json", extra={})
        self.assertEqual(json.loads(r.stdout)["data"]["freshness"], "stale")
        self.assertIn("excerpt: <secret:github-token> here", self.cli("evidence", "show", got["id"], extra={}).stdout)
        r = self.cli("evidence", "stale", "--json", extra={})
        self.assertEqual(json.loads(r.stdout)["data"]["studies"]["S-notes"], {"fresh": 0, "stale": 1, "missing": 0,
                                                                             "unknown": 1})
        self.assertEqual(self.cli("evidence", "stale", extra={}).returncode, 0)
        self.assertEqual(self.cli("evidence", "stale", "--strict", extra={}).returncode, 1)
        r = self.cli("evidence", "list", "--kind", "note.idea", "--json", extra={})
        self.assertEqual(len(json.loads(r.stdout)["data"]["records"]), 1)

    def test_refusals(self):
        def code(*args):
            r = self.cli(*args, "--json", extra={})
            return r.returncode, json.loads(r.stdout)["error"]["code"] if r.stdout.strip() else None
        base = ("evidence", "add", "--key", "k", "--claim", "c", "--basis", "observed")
        self.assertEqual(code(*base, "--kind", "Bad"), (64, "usage"))
        self.assertEqual(code(*base, "--kind", "a.b", "--study", "s-x"), (64, "usage"))
        self.assertEqual(code(*base, "--kind", "a.b", "--study", "S-none"), (1, "study-not-found"))
        self.assertEqual(code(*base, "--kind", "a.b", "--line", "3"), (64, "usage"))
        self.assertEqual(code(*base, "--kind", "a.b", "--path", "../../etc/passwd"), (64, "usage"))
        self.assertEqual(code(*base, "--kind", "a.b", "--link", "ev-1"), (64, "usage"))
        self.assertEqual(code(*base, "--kind", "a.b", "--link", "ev-" + "0" * 16), (1, "evidence-not-found"))
        self.assertEqual(code(*base, "--kind", "a.b", "--by", "two words"), (64, "usage"))
        self.assertEqual(code("evidence", "add", "--kind", "a.b", "--key", "k" * 201, "--claim", "c", "--basis",
                              "observed"), (64, "usage"))
        self.assertEqual(code("evidence", "show", "ev-zz"), (1, "evidence-not-found"))
        self.assertEqual(code("evidence", "show", "ev-" + "1" * 16), (1, "evidence-not-found"))
        self.assertEqual(code("evidence", "stale", "--target", "x"), (64, "usage"))
        self.assertEqual(code("evidence", "list", "--study", "S-none"), (1, "study-not-found"))
        r = self.cli("evidence", "add", "--kind", "a.b", "--key", "k", "--claim", "c", "--basis", "seen", extra={})
        self.assertEqual(r.returncode, 2)
        self.assertFalse((self.root / ".blueprint/studies").exists())
        r = self.cli("evidence", "add", "--kind", "a.b", "--key", "k", "--claim", "c", "--basis", "observed",
                     "--study", "S-x; rm -rf /", extra={})
        self.assertNotIn("rm -rf", r.stderr.split("next:", 1)[-1])

    def test_evidence_stale_with_a_target_outside_the_project(self):
        p = FA.make_apk(self.tmp / "vendor.apk", FA.SNAGDESK_MANIFEST, None, None, files={"a.txt": "a"})
        engine.run_study(self.root, "mobile", p, own=True, lanes=[MOBILE])
        r = self.cli("evidence", "stale", "--study", "S-vendor", "--strict", "--json", extra={})
        self.assertEqual(r.returncode, 0)  # unknown (cannot tell) is counted, never a failure
        self.assertEqual(json.loads(r.stdout)["data"]["studies"]["S-vendor"]["unknown"], 2)
        r = self.cli("evidence", "stale", "--study", "S-vendor", "--target", p, "--json", extra={})
        self.assertEqual(json.loads(r.stdout)["data"]["studies"]["S-vendor"]["fresh"], 2)
        FA.make_apk(p, FA.SNAGDESK_MANIFEST, None, None, files={"a.txt": "b"})
        r = self.cli("evidence", "stale", "--study", "S-vendor", "--target", p, "--strict", extra={})
        self.assertEqual(r.returncode, 1)
        self.assertIn("⚠ stale", r.stdout)

    def test_missing_fails_closed_like_stale(self):
        self.put("docs/a.md", "a\n")
        self.put("docs/b.md", "b\n")
        for name in ("a", "b"):
            self.assertEqual(self.cli("evidence", "add", "--kind", "note.doc", "--key", name, "--claim", "A doc.",
                                      "--basis", "observed", "--path", f"docs/{name}.md", extra={}).returncode, 0)
        self.assertEqual(self.cli("evidence", "stale", "--strict", extra={}).returncode, 0)
        (self.root / "docs/a.md").unlink()
        r = self.cli("evidence", "stale", "--strict", "--json", extra={})
        self.assertEqual(r.returncode, 1)
        data = json.loads(r.stdout)["data"]
        self.assertEqual((data["studies"]["S-notes"]["missing"], data["stale"]["S-notes"]), (1, []))
        self.assertEqual(len(data["missing"]["S-notes"]), 1)
        self.assertIn("⚠ missing", self.cli("evidence", "stale", extra={}).stdout)
        self.put("docs/b.md", "b changed\n")
        r = self.cli("evidence", "list", "--stale", "--json", extra={})
        self.assertEqual(sorted(x["freshness"] for x in json.loads(r.stdout)["data"]["records"]), ["missing", "stale"])
        text = self.cli("evidence", "list", "--stale", extra={}).stdout
        self.assertIn("⚠ missing", text)
        self.assertIn("⚠ stale", text)

    def test_the_three_answers_for_readers(self):
        self.assertEqual(evidence.CHANGED, ("stale", "missing"))
        self.assertEqual([evidence.is_changed(s) for s in ("fresh", "stale", "missing", "unknown", None)],
                         [False, True, True, False, False])
        self.assertTrue(evidence.all_changed(["stale", "missing"]))
        self.assertTrue(evidence.all_changed(["missing"]))
        for states in ([], ["stale", "unknown"], ["stale", "fresh"], ["unknown"]):
            self.assertFalse(evidence.all_changed(states), states)


class PrivateCoreHelperTest(unittest.TestCase):
    """evidence.write_text depends on core._retry_windows (private) until the core offers a public atomic text
    writer: fail loudly if it disappears or changes its call shape."""

    def test_retry_windows_still_has_the_shape_write_text_uses(self):
        import inspect
        self.assertTrue(callable(getattr(core, "_retry_windows", None)), "core._retry_windows is gone")
        params = list(inspect.signature(core._retry_windows).parameters.values())
        self.assertEqual([(p.name, p.kind) for p in params[:2]],
                         [("fn", inspect.Parameter.POSITIONAL_OR_KEYWORD), ("args", inspect.Parameter.VAR_POSITIONAL)])
        self.assertEqual(core._retry_windows(lambda a, b: a + b, 2, 3), 5)
        calls = []
        self.assertIsNone(core._retry_windows(lambda: calls.append(1)))
        self.assertEqual(calls, [1])


class HooksTest(TempProject):
    def test_validate_context_and_context(self):
        self.assertEqual(evidence.validate_context(None, {}), {})
        self.assertEqual(evidence.validate_context(self.root, {}), {"evidenceIds": set()})
        r, _ = evidence.add(self.root, "S-notes", rec(study="S-notes"))
        for plan in ({}, None, {"unknowns": [{"id": "U-a", "evidenceFor": [r["id"]]}]}):  # whatever the plan cites
            self.assertEqual(evidence.validate_context(self.root, plan), {"evidenceIds": {r["id"]}})
        ctx = {"studies": []}
        evidence.context(self.root, {}, {}, ctx)
        self.assertEqual([s["id"] for s in ctx["studies"]], ["S-notes"])
        s = ctx["studies"][0]
        self.assertEqual(set(s), {"id", "kind", "target", "authorization", "tool", "at", "coverage", "counts",
                                  "behaviours"})
        self.assertEqual(s["target"], {"name": ".", "own": True})
        self.assertEqual(s["behaviours"], {"candidate": 0, "reviewed": 0, "rejected": 0})
        payload = evidence.map_payload(ctx)
        self.assertEqual(list(payload), ["studies"])
        payload["studies"][0]["id"] = "changed"
        self.assertEqual(ctx["studies"][0]["id"], "S-notes")
        self.assertEqual(evidence.map_payload({}), {"studies": []})
        self.assertEqual(evidence.map_payload({"studies": "x"}), {"studies": []})

    def test_the_context_reads_only_study_json(self):
        """M6: the context hook (status, claim, mark, sync, task, export, render) never opens a target, hashes a file
        or parses evidence.jsonl, and carries no freshness."""
        self.put("src/a.js", "a" * 1000 + "\n")
        engine.run_study(self.root, "source", self.root, study_id="S-b", lanes=[SOURCE])
        boom = mock.Mock(side_effect=AssertionError("must not be called from the context"))
        with mock.patch.object(evidence, "load", boom), mock.patch.object(evidence, "load_info", boom), \
                mock.patch.object(evidence, "freshness_check", boom), mock.patch.object(core, "proof_digest", boom), \
                mock.patch.object(safety, "read_file", boom), mock.patch.object(safety, "SafeZip", boom):
            ctx = {}
            evidence.context(self.root, {}, {}, ctx)
        s = ctx["studies"][0]
        self.assertNotIn("freshness", s)
        self.assertEqual(s["counts"]["evidence"], evidence.load_study(self.root, "S-b")["counts"]["evidence"])
        big = self.root / ".blueprint/studies/S-b/behaviours.json"
        big.write_text(json.dumps({"study": "S-b", "behaviours": [{"id": "B-x", "status": "reviewed",
                                                                    "pad": "x" * 2_000_000}]}), encoding="utf-8")
        ctx = {}
        evidence.context(self.root, {}, {}, ctx)
        self.assertIsNone(ctx["studies"][0]["behaviours"])

    def test_validate_warns_only_for_evidence_that_is_not_in_the_store(self):
        unknowns = (S.PACKAGE / "unknowns.py")
        if not unknowns.exists():
            self.skipTest("the unknowns module (W1-U) is not in this tree")
        launcher = isolated_launcher({"unknowns.py": unknowns.read_text(encoding="utf-8")})
        r = self.cli("evidence", "add", "--kind", "note.a", "--key", "a", "--claim", "A.", "--basis", "inferred",
                     "--json", launcher=launcher)
        known = json.loads(r.stdout)["data"]["record"]["id"]
        plan = {"version": 2, "app": {"name": "T"}, "files": [],
                "unknowns": [{"id": "U-a", "question": "Q?", "severity": "low", "status": "open",
                              "evidenceFor": [known, "ev-" + "f" * 16]}]}
        (self.root / ".blueprint/blueprint.json").write_text(json.dumps(plan), encoding="utf-8")
        r = self.cli("validate", "--json", launcher=launcher)
        warnings = json.loads(r.stdout)["data"]["warnings"]
        flagged = [w["message"] for w in warnings if w["code"] == "unknown-evidence"]
        self.assertEqual(len(flagged), 1, warnings)
        self.assertIn("ev-" + "f" * 16, flagged[0])

    def test_accept_takes_an_id_of_the_store_and_refuses_an_unknown_one(self):
        """The real accept (W3-V) reads evidenceIds through validate_context; no unknown of the plan cites evidence."""
        rels = ("records.py", "features.py", "commands/records.py")
        if not all((S.PACKAGE / rel).exists() for rel in rels):
            self.skipTest("the records module (W3-V) is not in this tree")
        import test_records as R
        launcher = isolated_launcher({rel: (S.PACKAGE / rel).read_text(encoding="utf-8") for rel in rels})
        plan = R.base_plan()
        self.assertEqual(plan["unknowns"], [])
        (self.root / ".blueprint/blueprint.json").write_text(json.dumps(plan), encoding="utf-8")
        for rel in R.ALL_FILES:
            self.put(rel, "x\n")

        def run(*args):
            return self.cli(*args, launcher=launcher)
        for args in (["verify", "--run"], ["verify", "--feature", R.FID, "--run", "--by", "evaluator"]):
            r = run(*args)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run("evidence", "add", "--kind", "note.seen", "--key", "snag", "--claim", "The snag shows its title.",
                "--basis", "observed", "--json")
        real, unknown = json.loads(r.stdout)["data"]["record"]["id"], "ev-" + "f" * 16
        accept = ["accept", R.FID, "--by", "evaluator", "--mode", "cli", "--result", "C3=pass", "--json", "--evidence"]
        path = self.root / ".blueprint/verification" / f"{R.FID}.jsonl"
        before = path.read_bytes()
        for cited in ([unknown], [real, "--evidence", unknown]):
            r = run(*accept, *cited)
            self.assertEqual((r.returncode, json.loads(r.stdout)["error"]["code"]), (1, "evidence-not-found"), r.stdout)
        self.assertEqual(path.read_bytes(), before)
        r = run(*accept, real)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["data"]["record"]["evidence"], [real])

    def test_the_map_carries_the_studies_and_nothing_names_this_machine(self):
        self.put("src/a.js", "a\n" + FT.SECRETS["jwt"] + "\n")
        p = FA.make_apk(self.tmp / "vendor.apk", FA.SNAGDESK_MANIFEST, None, None, files={"a.txt": "a"})
        self.assertEqual(self.cli("study", "source", self.root).returncode, 0)
        r = self.cli("study", "mobile", p, "--authorization", "Allowed by the vendor licence of 2026.")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cli("evidence", "add", "--kind", "note.a", "--key", "a", "--claim", "A note.", "--basis",
                                  "inferred", "--path", "src/a.js", "--line", "2").returncode, 0)
        r = self.cli("render", "--force")  # the test plan is a sketch; the map is what is checked
        self.assertEqual(r.returncode, 0, r.stderr)
        html = (self.root / ".blueprint/map.html").read_text(encoding="utf-8")
        self.assertIn('"studies": [{"id": "S-notes"', html)
        self.assertIn("id: 'studies'", html)
        texts = project_text(self.root)
        self.assertTrue(any(n.endswith("evidence.jsonl") for n in texts))
        machine = machine_strings(self.tmp, self.root)
        for name, text in texts.items():
            self.assertEqual(leaks(text, machine), [], name)
            for value in (FT.SECRETS["jwt"], json.dumps(FT.SECRETS["jwt"])[1:-1]):
                self.assertNotIn(value, text, name)


# ------------------------------------------------------------------------------------------------ review round 1

DAMAGED_LINES = [
    '{"id": "ev-0000000000000001"}', '{"id": "ev-0000000000000002", "kind": ["a"]}',
    '{"id": "ev-0000000000000003", "kind": {"a": 1}}', '{"id": "ev-0000000000000004", "kind": null}',
    '{"id": "ev-0000000000000005", "kind": "a.b", "key": 5, "claim": "c", "basis": "observed", "source": {}}',
    '{"id": "ev-0000000000000006", "kind": "a.b", "key": "k", "claim": null, "basis": "observed", "source": {}}',
    '{"id": "ev-0000000000000007", "kind": "a.b", "key": "k", "claim": "c", "basis": "x", "source": {}}',
    '{"id": "ev-0000000000000008", "kind": "a.b", "key": "k", "claim": "c", "basis": "observed", "source": "x"}',
    '{"id": "ev-0000000000000009", "kind": "a.b", "key": "k", "claim": "c", "basis": "observed", "source": null}',
    '{"id": "ev-000000000000000a", "kind": "a.b", "key": "k", "claim": "c", "basis": "observed", "source": {}, '
    '"data": [1], "superseded": "yes", "links": "ev-1"}',
    '{"id": "ev-000000000000000b", "x": NaN}', '{"id": "ev-000000000000000c", "s": "\\ud800"}', "[" * 900,
    '{"id": "ev-000000000000000d", "n": ' + "9" * 4000 + "}", '{"id": "ev-000000000000000e", "kind": "a.b", "ke',
    "\ufeff{}", "not json at all",
]


class PreExistingCommandsTest(TempProject):
    """B1: nothing inside .blueprint/studies/ makes a command that existed before this PR fail or record an incident.
    Run with the real launcher, so whichever modules exist answer as they do without studies."""

    COMMANDS = (["status"], ["status", "--json"], ["export", "json"], ["render"], ["sync"],
                ["claim", "Cargo.toml", "--by", "cto-architect"], ["mark", "Cargo.toml", "built", "--by", "cto-architect"],
                ["task", "T-domain", "doing", "--by", "owner"], ["validate", "--json"])

    def project(self, damaged):
        from test_validate import v2_plan
        root = self.tmp / ("damaged" if damaged else "clean")
        (root / ".blueprint").mkdir(parents=True)
        (root / ".blueprint/blueprint.json").write_text(json.dumps(v2_plan()), encoding="utf-8")
        self.put("Cargo.toml", "[workspace]\n", root)
        r = S.run_script(S.LAUNCHER, ["evidence", "add", "--kind", "note.a", "--key", "a", "--claim", "A note.",
                                      "--basis", "inferred", "--root", root], root, env=S.tool_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        if damaged:
            with open(root / ".blueprint/studies/S-notes/evidence.jsonl", "ab") as f:
                f.write(("\n".join(DAMAGED_LINES) + "\n").encode("utf-8") + b"\xff\xfe broken bytes\n")
            other = root / ".blueprint/studies/S-other"
            other.mkdir()
            (other / "study.json").write_text(json.dumps({"id": "S-other", "kind": "source", "lanes": 5,
                                                          "target": {"name": "x", "own": True},
                                                          "coverage": {"missing": 5, "notes": 5, "skipped": 5}}),
                                              encoding="utf-8")
            (other / "evidence.jsonl").write_text("\n".join(DAMAGED_LINES), encoding="utf-8")
            (other / "behaviours.json").write_text('{"behaviours": 5}', encoding="utf-8")
        return root

    def test_damaged_studies_change_no_exit_status_and_record_no_incident(self):
        clean, damaged = self.project(False), self.project(True)
        for args in self.COMMANDS:
            want = S.run_script(S.LAUNCHER, args + ["--root", clean], clean, env=S.tool_env())
            got = S.run_script(S.LAUNCHER, args + ["--root", damaged], damaged, env=S.tool_env())
            self.assertEqual(got.returncode, want.returncode, f"{args}: {got.stderr}")
            for text in (got.stderr, got.stdout):
                self.assertNotIn("unexpected error", text, args)
                self.assertNotIn("incident", text.lower(), args)
                self.assertNotIn("Traceback", text, args)
        r = S.run_script(S.LAUNCHER, ["evidence", "add", "--kind", "note.b", "--key", "b", "--claim", "Another.",
                                      "--basis", "inferred", "--root", damaged], damaged, env=S.tool_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(evidence.load_study(damaged, "S-notes")["counts"]["evidence"],
                         len(evidence.load(damaged, "S-notes")))  # the lines of the minimum shape, nothing else
        for args in (["evidence", "list"], ["evidence", "stale"], ["study", "list"], ["study", "show", "S-other"],
                     ["evidence", "export", "--out", self.tmp / "b.json", "--study", "S-notes"]):
            r = S.run_script(S.LAUNCHER, args + ["--root", damaged], damaged, env=S.tool_env())
            self.assertIn(r.returncode, (0, 1), f"{args}: {r.stderr}")
            self.assertNotIn("Traceback", r.stderr)
            self.assertNotIn("unexpected error", r.stderr)


class ArchiveFreshnessTest(TempProject):
    def test_a_thousand_members_each_checked_and_one_changed_is_stale(self):
        """M1: each container is opened once per pass and listing is not charged against the file limit."""
        files = {f"m/{i:04d}.txt": f"member {i}\n" for i in range(1000)}
        FA.make_xapk(self.root / "big.zip", {}, files=files)
        self.assertEqual(self.cli("study", "mobile", self.root / "big.zip", "--own").returncode, 0)
        files["m/0000.txt"] = "changed\n"
        FA.make_xapk(self.root / "big.zip", {}, files=files)
        started = time.monotonic()
        r = self.cli("evidence", "stale", "--strict", "--json")
        took = time.monotonic() - started
        self.assertEqual(r.returncode, 1)
        counts = json.loads(r.stdout)["data"]["studies"]["S-big"]
        self.assertEqual(counts, {"fresh": 999, "stale": 1, "missing": 0, "unknown": 0})
        self.assertLess(took, 30)

    def test_each_archive_in_a_folder_is_read_once(self):
        """Contract 5.6: also through a resolver, whatever the order of the records, and with one archive held."""
        names = [f"m{i:02d}.txt" for i in range(12)]
        body = {arc: {n: f"{arc}{n} {'x' * 500}\n" for n in names} for arc in ("a", "b")}
        for suffix in (".blob", ".zip"):
            for arc in ("a", "b"):
                path = self.root / "src" / (arc + suffix)
                path.parent.mkdir(exist_ok=True)
                if suffix == ".zip":
                    with zipfile.ZipFile(path, "w") as z:
                        for n in names:
                            z.writestr(n, body[arc][n])
                else:
                    self.put("src/" + arc + suffix, json.dumps(body[arc]))
        study = {"id": "S-a", "target": {"path": "src", "digest": None, "size": None}}
        reads = []

        def resolve(data, inner, budget):
            reads.append(len(data))
            if inner not in names:
                raise safety.Skip(safety.MISSING)
            return json.loads(data)[inner].encode("utf-8")
        for suffix in (".blob", ".zip"):
            recs = [rec(study="S-a", key=f"{arc}{n}", source={
                "artifact": ".", "path": f"{arc}{suffix}!/{n}", "line": None, "offset": None, "excerpt": None,
                "digest": core.sha256_bytes(body[arc].get(n, "?").encode("utf-8")) if n != names[3] else DIG})
                for n in names + ["gone.txt"] for arc in ("a", "b")]  # the archives take turns
            size = sum((self.root / "src" / (arc + suffix)).stat().st_size for arc in ("a", "b"))
            budget = safety.Budget({"totalBytes": size + 100})
            states, unchecked = evidence.freshness_check(self.root, study, recs, resolvers={".blob": resolve}, budget=budget)
            self.assertEqual(unchecked, {}, suffix)
            self.assertEqual([states[r["id"]] for r in recs],
                             [s for n in names + ["gone.txt"] for s in
                              ["stale" if n == names[3] else "missing" if n == "gone.txt" else "fresh"] * 2], suffix)
            self.assertEqual(list(states), [r["id"] for r in recs])  # in the order of the records
            self.assertLessEqual(budget.bytes_read, size)
        self.assertEqual(len(reads), 26)

    def test_a_check_stopped_by_a_tool_limit_is_reported_and_fails_strict(self):
        p = FA.make_oversized_member_zip(self.root / "big.zip")
        engine.run_study(self.root, "mobile", p, own=True, lanes=[MOBILE])
        r = evidence.make_record("S-big", "stub.member", "big.bin", "A big member.", "observed",
                                 {"artifact": "big.zip", "path": "big.bin", "line": None, "offset": None,
                                  "digest": "sha256:" + "1" * 64, "excerpt": None}, by="agent:test")
        evidence.add(self.root, "S-big", r)
        FA.make_oversized_member_zip(self.root / "big.zip", size=64 * 1024 * 1024 + 2)  # not the fast path any more
        r1 = self.cli("evidence", "stale", "--json")
        data = json.loads(r1.stdout)["data"]
        self.assertEqual(r1.returncode, 0)
        self.assertEqual(data["notChecked"], {"S-big": {"count": 1, "limits": ["too-large"]}})
        self.assertIn("1 record not checked: too-large reached", self.cli("evidence", "stale").stdout)
        self.assertEqual(self.cli("evidence", "stale", "--strict").returncode, 1)
        r2 = self.cli("evidence", "list", "--stale", "--json")
        self.assertEqual(r2.returncode, 0)  # exit 1 belongs to evidence stale --strict only
        self.assertEqual(json.loads(r2.stdout)["data"]["notChecked"], {"S-big": {"count": 1, "limits": ["too-large"]}})
        states, unchecked = evidence.freshness_check(self.root, evidence.load_study(self.root, "S-big"),
                                                     evidence.load(self.root, "S-big"))
        self.assertEqual(list(unchecked.values()), ["too-large"])

    def test_a_stopped_budget_is_not_checked_and_not_available_is_only_unknown(self):
        self.put("src/a.js", "a\n")
        engine.run_study(self.root, "source", self.root / "src", tracked=True, lanes=[SOURCE])
        study = evidence.load_study(self.root, "S-src")
        recs = evidence.load(self.root, "S-src")
        states, unchecked = evidence.freshness_check(self.root, study, recs, budget=safety.Budget({"totalBytes": 1}))
        self.assertEqual(set(states.values()), {"unknown"})
        self.assertEqual(set(unchecked.values()), {"byte-limit"})
        outside = dict(study, target=dict(study["target"], path=None))
        states, unchecked = evidence.freshness_check(self.root, outside, recs)
        self.assertEqual((set(states.values()), unchecked), ({"unknown"}, {}))


class StudyShowShapesTest(TempProject):
    def test_wrong_shapes_in_study_json_show_as_empty(self):
        """m1."""
        engine.run_study(self.root, "source", self.root, study_id="S-s", lanes=[])
        path = self.root / ".blueprint/studies/S-s/study.json"
        study = json.loads(path.read_text(encoding="utf-8"))
        for change in ({"lanes": 5}, {"coverage": {"missing": 5, "notes": 5, "skipped": 5, "filesSeen": "x"}},
                       {"coverage": 5}, {"authorization": 5}, {"counts": 5}, {"tool": 5, "at": ["x"]},
                       {"coverage": {"skipped": {"binary": "x", "ratio": -1}, "stoppedBy": 5, "truncated": True}}):
            path.write_text(json.dumps(dict(study, **change)), encoding="utf-8")
            r = self.cli("study", "show", "S-s")
            self.assertEqual(r.returncode, 0, f"{change}: {r.stderr}")
            self.assertNotIn("Traceback", r.stderr)


class NextTextsTest(TempProject):
    def test_next_texts_run_in_a_project_initialised_by_an_older_tool(self):
        """m2: the copy lacks the evidence and study commands, so every next is the running launcher's form."""
        import shlex
        from test_validate import hermetic_launcher
        shutil.rmtree(self.root / ".blueprint")
        r = S.run_script(hermetic_launcher(), ["init", "--root", self.root], self.root, env=S.tool_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.root / ".blueprint/bin/bp/commands/evidence.py").exists())
        nexts = []
        for args in (["evidence", "show", "ev-" + "0" * 16], ["evidence", "list"], ["study", "show", "S-none"],
                     ["study", "list"]):
            r = self.cli(*args, extra={})
            text = r.stdout + r.stderr
            for line in text.splitlines():
                for marker in ("next: ", "with: ", "Start with: ", "Freshness: "):
                    if marker in line:
                        nexts.append(line.split(marker, 1)[1].split(" (", 1)[0])
        self.assertTrue(nexts)
        for cmd in nexts:
            self.assertNotIn(".blueprint/bin", cmd, cmd)
            if "<" in cmd:
                continue  # a placeholder the user fills in
            argv = shlex.split(cmd)
            self.assertEqual(argv[0], "python")
            r = subprocess.run([S.PY] + argv[1:], capture_output=True, text=True, encoding="utf-8", env=S.tool_env())
            self.assertNotIn("not-built", r.stdout + r.stderr, cmd)
            self.assertNotIn("is not built", r.stdout + r.stderr, cmd)


class AgentTextTest(TempProject):
    def test_by_is_scrubbed(self):
        """m3."""
        key = FT.SECRETS["aws-key"]
        r = self.cli("evidence", "add", "--kind", "note.a", "--key", "k", "--claim", "C.", "--basis", "inferred",
                     "--by", key, "--json", extra={})
        self.assertEqual(json.loads(r.stdout)["data"]["record"]["by"], "agent:<secret:aws-key>")

    def test_line_counts_line_feeds_only(self):
        """n3."""
        self.put("a.txt", b"one\r\ntwo\x0bstill two\r\nthree\n")
        for line, want in ((1, "one"), (2, "two still two"), (3, "three")):
            r = self.cli("evidence", "add", "--kind", "note.a", "--key", f"k{line}", "--claim", "C.", "--basis",
                         "observed", "--path", "a.txt", "--line", line, "--json", extra={})
            self.assertEqual(json.loads(r.stdout)["data"]["record"]["source"]["excerpt"], want)

    def test_the_private_core_and_learn_names_still_have_their_shape(self):
        from bp import learn
        self.assertTrue(hasattr(learn, "_RX_WINPATH") and hasattr(learn, "_RX_UNIXPATH"))
        self.assertTrue(learn._RX_WINPATH.search("C:\\Users\\x\\y"))
        self.assertTrue(learn._RX_UNIXPATH.search("/home/x/y"))


class ImportRound1Test(TempProject):
    make_store = BundleTest.make_store

    def bundle(self):
        self.make_store()
        return evidence.export_bundle(self.root)

    def other(self):
        o = TempProject()
        o.setUp()
        self.addCleanup(o.doCleanups)
        return o

    def snapshot(self, root):
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in (root / ".blueprint").rglob("*") if p.is_file()
                and "state.lock" not in p.name}

    def test_all_or_nothing(self):
        """m6: a damaged behaviours.json met while planning writes nothing at all."""
        bundle = self.bundle()
        o = self.other()
        evidence.import_bundle(o.root, {"format": evidence.FORMAT, "studies": [bundle["studies"][1]]})
        (o.root / ".blueprint/studies/S-one/behaviours.json").write_text("{nope", encoding="utf-8")
        before = self.snapshot(o.root)
        with self.assertRaises(BlueprintError) as cm:
            evidence.import_bundle(o.root, bundle)
        self.assertEqual(cm.exception.error, "bad-study")
        after = {k: v for k, v in self.snapshot(o.root).items() if k != ".blueprint/log.jsonl"}
        self.assertEqual(after, {k: v for k, v in before.items() if k != ".blueprint/log.jsonl"})

    def test_nothing_is_merged_into_a_conflict_and_secrets_are_refused(self):
        bundle = self.bundle()
        o = self.other()
        changed = json.loads(json.dumps(bundle))
        changed["studies"][1]["kind"] = "web"  # S-one differs: conflict
        evidence.import_bundle(o.root, {"format": evidence.FORMAT, "studies": [changed["studies"][1]]})
        counts = evidence.import_bundle(o.root, bundle)
        n_one = sum(1 for r in bundle["records"] if r["study"] == "S-one")
        self.assertEqual(counts["studies"]["conflict"], 1)
        self.assertEqual(counts["records"]["conflict"], n_one)
        self.assertEqual(counts["behaviours"]["conflict"], 1)
        self.assertEqual(evidence.load(o.root, "S-one"), [])
        planted = dict(bundle["records"][0], key="k " + FT.SECRETS["aws-key"], study="S-notes")
        o2 = self.other()
        c2 = evidence.import_bundle(o2.root, dict(bundle, records=[planted]))
        self.assertEqual(c2["records"]["malformed"], 1)
        for name, text in project_text(o2.root).items():
            self.assertNotIn(FT.SECRETS["aws-key"], text, name)

    def test_imported_studies_are_rebuilt_with_shapes_and_caps(self):
        bundle = self.bundle()
        s = dict(bundle["studies"][0], extra="dropped", lanes=5,
                 coverage={"missing": 5, "notes": [f"n{i}" for i in range(500)] + [5], "skipped": {"binary": 2, "x": 1},
                           "filesSeen": -3, "stoppedBy": "nope"},
                 authorization={"statement": "x\n" * 400, "by": 5})
        o = self.other()
        evidence.import_bundle(o.root, {"format": evidence.FORMAT, "studies": [s]})
        got = evidence.load_study(o.root, s["id"])
        self.assertNotIn("extra", got)
        self.assertEqual(got["lanes"], [])
        cov = got["coverage"]
        self.assertEqual((cov["missing"], len(cov["notes"]), cov["skipped"], cov["filesSeen"], cov["stoppedBy"]),
                         ([], 200, {"binary": 2}, 0, None))
        self.assertLessEqual(len(got["authorization"]["statement"]), 500)
        self.assertIsNone(got["authorization"]["by"])
        self.assertEqual(self.cli("study", "show", s["id"], extra={}).returncode, 0)


# ------------------------------------------------------------------------------------------------ review round 2

class StrictRound2Test(TempProject):
    """R2-M3: --strict fails on stale, missing, not checked (a limit, unreadable) and a damaged study.json; unknown is
    neutral only when the tool cannot look."""

    def study_zip(self):
        files = {f"m/{i:03d}.txt": f"member {i}\n" for i in range(20)}
        FA.make_xapk(self.root / "big.zip", {}, files=files)
        self.assertEqual(self.cli("study", "mobile", self.root / "big.zip", "--own").returncode, 0)

    def counts(self):
        r = self.cli("evidence", "stale", "--strict", "--json")
        return r.returncode, json.loads(r.stdout)["data"]

    def test_an_archive_replaced_by_garbage_is_stale(self):
        self.study_zip()
        (self.root / "big.zip").write_bytes(b"garbage\n")
        code, data = self.counts()
        self.assertEqual(code, 1)
        self.assertEqual(data["studies"]["S-big"]["stale"], 20)

    def test_a_member_that_no_longer_parses_is_stale(self):
        self.study_zip()
        z = FA.zip_bytes([FA.ZipEntry("m/000.txt", b"", method=8, compressed=b"\xff" * 24, usize=100, crc=1)] +
                         [FA.ZipEntry(f"m/{i:03d}.txt", f"member {i}\n") for i in range(1, 20)])
        (self.root / "big.zip").write_bytes(z)
        code, data = self.counts()
        self.assertEqual((code, data["studies"]["S-big"]["stale"], data["studies"]["S-big"]["fresh"]), (1, 1, 19))

    def test_a_file_replaced_by_a_folder_or_a_link_is_stale(self):
        self.put("src/a.js", "a\n")
        self.put("src/b.js", "b\n")
        engine.run_study(self.root, "source", self.root / "src", tracked=True, lanes=[SOURCE])
        (self.root / "src/a.js").unlink()
        (self.root / "src/a.js").mkdir()
        code, data = self.counts()
        self.assertEqual((code, data["studies"]["S-src"]["stale"]), (1, 1))
        shutil.rmtree(self.root / "src")
        self.put("src", "now a file\n")
        code, data = self.counts()
        self.assertEqual((code, data["studies"]["S-src"]["stale"]), (1, 2))

    def test_a_damaged_study_json_fails_strict_and_is_bad_study_when_named(self):
        self.put("src/a.js", "a\n")
        engine.run_study(self.root, "source", self.root / "src", tracked=True, lanes=[SOURCE])
        (self.root / ".blueprint/studies/S-src/study.json").write_text("{broken", encoding="utf-8")
        code, data = self.counts()
        self.assertEqual(code, 1)
        self.assertEqual(data["notChecked"]["S-src"]["limits"], ["damaged study.json"])
        r = self.cli("evidence", "stale", "--study", "S-src", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["error"]["code"]), (1, "bad-study"))

    def test_neutral_unknown_does_not_fail(self):
        p = FA.make_apk(self.tmp / "vendor.apk", FA.SNAGDESK_MANIFEST, None, None, files={"a.txt": "a"})
        engine.run_study(self.root, "mobile", p, own=True, lanes=[MOBILE])
        code, data = self.counts()
        self.assertEqual((code, data["notChecked"]), (0, {}))

    def test_many_members_with_a_small_file_limit(self):
        """The two surviving mutations of round 2: the archive is opened once per pass and listing it is not charged
        against the file limit, so 200 members check with a limit of 100 files."""
        files = {f"m/{i:03d}.txt": f"member {i}\n" for i in range(200)}
        p = FA.make_xapk(self.root / "many.zip", {}, files=files)
        engine.run_study(self.root, "mobile", p, own=True, lanes=[MOBILE])
        files["m/000.txt"] = "changed\n"
        FA.make_xapk(self.root / "many.zip", {}, files=files)
        study, recs = evidence.load_study(self.root, "S-many"), evidence.load(self.root, "S-many")
        opened = []
        real = safety.SafeZip.__init__

        def counting(self_, *a, **kw):
            opened.append(1)
            return real(self_, *a, **kw)
        with mock.patch.object(safety.SafeZip, "__init__", counting):
            states, unchecked = evidence.freshness_check(self.root, study, recs, budget=safety.Budget({"files": 100}))
        self.assertEqual(sorted(states.values()).count("fresh"), 199)
        self.assertEqual(list(states.values()).count("stale"), 1)
        self.assertEqual((unchecked, len(opened)), ({}, 1))


@unittest.skipIf(os.name == "nt" or not hasattr(os, "mkfifo"), "named pipes are a POSIX thing")
class FifoTest(TempProject):
    """Minor 1: a named pipe in place of a study file never blocks a command."""

    def test_a_fifo_is_ignored_and_counted_never_opened(self):
        engine.run_study(self.root, "source", self.root, study_id="S-a", lanes=[])
        fifo_study = self.root / ".blueprint/studies/S-fifo"
        fifo_study.mkdir()
        os.mkfifo(fifo_study / "study.json")
        os.unlink(self.root / ".blueprint/studies/S-a/evidence.jsonl")
        os.mkfifo(self.root / ".blueprint/studies/S-a/evidence.jsonl")
        for args in (["status"], ["render", "--force"], ["study", "list"], ["evidence", "list"], ["evidence", "stale"],
                     ["study", "show", "S-fifo"]):
            try:
                r = subprocess.run([S.PY, str(isolated_launcher(LANES))] + args + ["--root", str(self.root)],
                                   cwd=self.root, capture_output=True, text=True, env=S.tool_env(), timeout=30)
            except subprocess.TimeoutExpired:
                self.fail(f"{args} blocked on a named pipe")
            self.assertNotIn("Traceback", r.stderr, args)
        self.assertEqual(evidence.load_info(self.root, "S-a"), ([], 1))


class WriteFailureTest(TempProject):
    def test_import_prepares_every_file_first_and_says_what_was_written(self):
        """Minor 2."""
        BundleTest.make_store(self)
        bundle = evidence.export_bundle(self.root)
        other = TempProject()
        other.setUp()
        self.addCleanup(other.doCleanups)
        (other.root / ".blueprint/studies").mkdir()
        (other.root / ".blueprint/studies/S-one").write_text("in the way", encoding="utf-8")
        with self.assertRaises(BlueprintError) as cm:
            evidence.import_bundle(other.root, bundle)
        self.assertEqual(cm.exception.error, "write-failed")
        self.assertEqual([p.name for p in (other.root / ".blueprint/studies").iterdir()], ["S-one"])  # no empty folder
        other2 = TempProject()
        other2.setUp()
        self.addCleanup(other2.doCleanups)
        calls = []
        real = os.replace

        def flaky(a, b):
            calls.append(b)
            if len(calls) == 2:
                raise OSError(5, "input/output error")  # not PermissionError: that one is retried on Windows
            return real(a, b)
        with mock.patch.object(evidence.os, "replace", flaky):
            with self.assertRaises(BlueprintError) as cm:
                evidence.import_bundle(other2.root, bundle)
        msg = cm.exception.message
        self.assertIn("stopped part-way", msg)
        self.assertIn("written: ", msg)
        self.assertIn("not written: ", msg)
        self.assertNotIn("nothing was written", msg)
        self.assertEqual(list((other2.root / ".blueprint/studies").rglob("*.tmp")), [])

    def test_a_failed_import_leaves_no_folder_and_no_temp_file(self):
        """Every way to fail before the first file is in place: preparing a file, moving the first one."""
        BundleTest.make_store(self)
        bundle = evidence.export_bundle(self.root)
        for name in ("prepare", "move"):
            other = TempProject()
            other.setUp()
            self.addCleanup(other.doCleanups)
            studies = other.root / ".blueprint/studies"
            self.assertFalse(studies.exists())
            if name == "prepare":
                patch = mock.patch.object(evidence.secrets, "token_hex", side_effect=OSError(28, "disk full"))
            else:
                patch = mock.patch.object(evidence.os, "replace", side_effect=OSError(5, "input/output error"))
            with patch, self.assertRaises(BlueprintError) as cm:
                evidence.import_bundle(other.root, bundle)
            self.assertEqual(cm.exception.error, "write-failed", name)
            self.assertFalse(studies.exists(), name)

    def test_add_says_the_record_is_stored_when_the_count_cannot_be_updated(self):
        """Minor 3."""
        evidence.add(self.root, "S-notes", rec_for_tests("k1"))
        real = evidence.write_study_held
        state = {"fail": True}

        def failing(root, study):
            if state.pop("fail", False):
                raise BlueprintError("write-failed", "cannot write")
            return real(root, study)
        with mock.patch.object(evidence, "write_study_held", failing):
            with self.assertRaises(BlueprintError) as cm:
                evidence.add(self.root, "S-notes", rec_for_tests("k2"))
        self.assertEqual(cm.exception.error, "write-failed")
        self.assertIn("is stored", cm.exception.message)
        self.assertIn("stale until the next write", cm.exception.message)
        self.assertEqual(len(evidence.load(self.root, "S-notes")), 2)
        evidence.add(self.root, "S-notes", rec_for_tests("k3"))
        self.assertEqual(evidence.load_study(self.root, "S-notes")["counts"]["evidence"], 3)


def rec_for_tests(key):
    return evidence.make_record("S-notes", "note.x", key, "A claim.", "inferred",
                                {"artifact": ".", "path": None, "line": None, "offset": None, "digest": None},
                                by="agent:t")


# ------------------------------------------------------------------------------------------------ review round 3

HOME_SEG, USERS_SEG = "/" + "home", "/" + "Users"  # built from pieces: scan-private reads this file
ACCEPTED = ("GET /api/users returns a list", f"GET {HOME_SEG}/feed renders the feed", "GET /private/messages needs a login",
            "ASP.NET route /Users/{id} is mapped", "POST /media/upload stores a file",
            "see https://host/tmp/x and http://host/root/cause", "loads //cdn.example.com/lib.js",
            "it writes to ~/.cache by default", "the CLI reads $HOME to find its config",
            "on Windows it uses %USERPROFILE%", "the pattern is \\d+ and \\w in the source", "the line has //TODO in it",
            "see src/app/main.py and ../lib/x.js", "GET /tmpl/list and /rooted/a", "a ratio of 3:2",
            "the JSON string holds \\\\d+ and \\\\w")


class MachinePathRound3Test(TempProject):
    """R3-M1 and R3-M2: refusal rests only on facts about this machine. Everything is built under a temp folder; home,
    temp and the login name are monkeypatched."""

    def setUp(self):
        super().setUp()
        self.cmd = cmd = evidence
        self.home = self.tmp / "home" / "fakeuser"
        self.temp = self.tmp / "osTemp" / "Local"
        for d in (self.home, self.temp):
            d.mkdir(parents=True)
        isolated_launcher({})  # made once and shared: before the temp folder is patched, or it goes with this test
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                                         "TEMP": str(self.temp), "TMP": str(self.temp)}))
        stack.enter_context(mock.patch.object(tempfile, "tempdir", str(self.temp)))
        stack.enter_context(mock.patch.object(cmd, "_login_name", lambda: "fakeuser"))
        self.addCleanup(stack.close)

    def refused(self, text, root=None):
        return self.cmd.typed_path(root or self.root, text)

    def test_each_rule_refuses_and_routes_are_accepted(self):
        root, home, temp = self.root, self.home, self.temp
        rows = {"drive": "C:" + BS + "Users" + BS + "x", "drive forward": "d:/work/app", "one-letter scheme": "a:/b",
                "unc": BS * 2 + "fileserver" + BS + "share" + BS + "x", "device": BS * 2 + "?" + BS + "C:" + BS + "x",
                "device dot": BS * 2 + "." + BS + "pipe" + BS + "x",
                "login after home": HOME_SEG + "/fakeuser/notes.txt", "login after Users": "..\\..\\Users\\fakeuser\\x",
                "home posix": home.as_posix() + "/not-there.txt", "temp": str(temp) + BS + "other dir",
                "root quoted": '"' + root.as_posix() + '/src/a b.js"', "root end": "in " + root.as_posix(),
                "root full stop": "in " + root.as_posix() + "."}
        for name, text in rows.items():
            self.assertTrue(self.refused(f"Seen in {text} now."), name)
            self.assertTrue(self.refused(text), name)
        for ok in ACCEPTED:
            self.assertFalse(self.refused(ok), ok)
        self.assertTrue(leaks(rows["drive"]) and leaks(rows["unc"]) and leaks(rows["login after home"]))  # control

    def test_typed_text_is_judged_without_a_look_at_the_disk(self):
        boom = mock.Mock(side_effect=AssertionError("looked up"))
        self.refused("warm the cache")
        with mock.patch.object(os.path, "lexists", boom), mock.patch.object(os.path, "realpath", boom), \
                mock.patch.object(os, "lstat", boom), mock.patch.object(os, "stat", boom):
            for text in ("/etc/hosts", "//host/share/x", "/net/host/share", "file:////host/share/x"):
                self.assertFalse(self.refused(f"see {text} now"), text)

    def test_key_and_by_are_checked_too(self):
        base = ["evidence", "add", "--kind", "note.a", "--basis", "inferred", "--json"]
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "TEMP": str(self.temp), "TMP": str(self.temp),
               "USERNAME": "fakeuser", "USER": "fakeuser", "LOGNAME": "fakeuser"}
        for args in (base + ["--key", "C:" + BS + "Users" + BS + "x" + BS + "plan.txt", "--claim", "A claim."],
                     base + ["--key", "k", "--claim", "A claim.", "--by", "C:/Users/x"],
                     base + ["--key", "k", "--claim", "A claim.", "--limitation", HOME_SEG + "/fakeuser/x"],
                     base + ["--key", "k", "--claim", "see " + self.root.as_posix() + "/src"]):
            r = self.cli(*args, extra={}, **env)
            self.assertEqual(r.returncode, 64, f"{args}: {r.stdout}")
            self.assertIn("--path", json.loads(r.stdout)["error"]["message"])
        self.assertFalse((self.root / ".blueprint/studies").exists())
        for i, ok in enumerate(ACCEPTED):
            r = self.cli(*base, "--key", f"k{i} {ok}"[:200], "--claim", ok, "--by", "lead", extra={}, **env)
            self.assertEqual(r.returncode, 0, f"{ok}: {r.stdout}{r.stderr}")


class KnownFolderTest(TempProject):
    """Engine round A, item 1: a text names a place on this machine when it holds a known folder at a path start;
    nothing about the text is looked up. The folders are invented: the real ones lie in the user's own folder, which
    counts too."""

    BASE = "D:/bp-test" if os.name == "nt" else "/srv/bp-test"

    def setUp(self):
        super().setUp()
        self.app, self.home = Path(self.BASE + "/work/my app"), Path(self.BASE + "/people/Some User")
        self.temp, self.outside = Path(self.BASE + "/osTemp/Local"), Path(self.BASE + "/studied elsewhere")
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                                         "TEMP": str(self.temp), "TMP": str(self.temp)}))
        stack.enter_context(mock.patch.object(tempfile, "tempdir", str(self.temp)))
        self.addCleanup(stack.close)

    def names(self, text, *folders, root=None):
        return evidence.machine_path(root or self.app, text, folders)

    def hits(self, text, *paths, cut=False):
        """names_folder() for folders given by their text: the same on every system."""
        return evidence.names_folder(text, tuple(sorted(set().union(*map(evidence.path_forms, paths)))), cut)

    def test_the_same_bytes_give_the_same_answer_whether_or_not_the_file_exists(self):
        place = self.tmp / "srv" / "dep.js"
        texts = [place.as_posix(), f"import '{place.as_posix()}'", f"GET {place.parent.as_posix()}"]
        before = [self.names(t) for t in texts]
        place.parent.mkdir()
        place.write_text("x", encoding="utf-8")
        self.assertEqual(([self.names(t) for t in texts], before), ([False] * 3, [False] * 3))

    def test_nothing_about_the_text_is_looked_up(self):
        self.names("warm the cache")
        boom = mock.Mock(side_effect=AssertionError("looked up"))
        with mock.patch.object(os.path, "lexists", boom), mock.patch.object(os.path, "exists", boom), \
                mock.patch.object(os.path, "realpath", boom), mock.patch.object(os, "lstat", boom), \
                mock.patch.object(os, "stat", boom), mock.patch.object(evidence, "_short_name", boom):
            for text in ("/etc/hosts", self.app.as_posix() + "/x.js", BS * 2 + "host" + BS + "share", "/net/host/x"):
                self.names(text)

    def test_places_outside_the_known_folders_stay(self):
        for text in ("/etc/hosts", "GET /etc/hosts", "/usr/bin/env", "/dev/null", "/bin/sh", "GET /users/public",
                     "/users/default", "/tmp/x", "/", "", "C:" + BS, "C:/", "https://h/api/users",
                     "//cdn.example.com/x.js", HOME_SEG + "/someone-else/x", "D:" + BS + "work" + BS + "other",
                     BS * 2 + "server" + BS + "share", "~/x", "a/b", BS + "d+", self.outside.as_posix() + "/x"):
            self.assertFalse(self.names(text), text)

    def test_every_known_folder_and_what_may_stand_around_it(self):
        for folder in (self.app, self.home, self.temp, self.outside):
            p = folder.as_posix()
            slashed = p if p.startswith("/") else "/" + p
            for text in (p, p + "/", p + "/x.js", p + ".", p + ", and", f"'{p}'", f'"{p}/a b.js"', p + "?raw", p + "#a",
                         p + ":3:4", "file://" + slashed + "/x", "/@fs" + slashed + "/x", "!!raw-loader!" + p + "/x",
                         "npm:" + p, "see(" + p + ")", "cwd=" + p, "${" + p + "}", "`" + p + "${x}`", p.replace("/", BS),
                         p.replace("/", BS * 2), p.replace("/", BS + "/"), p.replace("/", "//"), p.replace("/", "/./"),
                         p.replace("/", "/.//./") + "/x", p + "/../other", f"{p}x then {p}", f"<path>{p}</path>",
                         "file://localhost" + slashed, "@fs" + slashed, f"GET {p}/x", f"a|{p}", f"a;{p},b",
                         "seen" + BS + "n" + p, "seen" + BS * 2 + "t" + p):
                self.assertTrue(self.names(text, self.outside), text)
            for text in (p + "x", p + "-old", p + "_2", p + ".bak", p + ".bak/x", p + "~1", p[:-1], p + "2/x"):
                self.assertFalse(self.hits(text, p), text)

    def test_a_match_counts_anywhere_but_inside_a_plain_relative_path(self):
        """Rule A."""
        bob = HOME_SEG + "/bob"
        for text in ("frontend/src/app/main.ts", "web/src/app/page.tsx", f"backup{bob}/x.js", f"src/{bob}/x", f"a_{bob}/x", f"_a{bob}/x",
                     f"a-{bob}", f"web/[id]{bob}", f"app/(group){bob}", f"web/[...slug]{bob}", f"web/$id{bob}", f"a/@fs{bob}",
                     f"a.b{bob}", f"a~{bob}", f"api{bob}", f"9{bob}", f"\u00e9{bob}", f"GET api{bob}", "ab" + "/.." * 3000 + bob,
                     "a" * 5000 + bob, f"x{bob} and y{bob} z/q{bob}", f"import 'web{bob}'", f"see(web{bob})", f"[web{bob}]", f"((web{bob}))", f"at f (web{bob}:1)", f"[see](web{bob})", f"{{web{bob},b}}",
                     bob[1:] + "/x", f"src{BS}app{bob}", f"C:web{bob}", f"a:b/c{bob}", bob + "by", f"see {bob}-2"):
            self.assertFalse(self.hits(text, "/src/app", bob), text)
        for text in ("'/src/app/x'", f'import "{bob}/x"', f"GET {bob}/proj", f"../..{bob}/x", f"./..{bob}", f"file://{bob}/x",
                     f"file://localhost{bob}", f"vscode://file{bob}", f"vscode-remote://wsl+ubuntu{bob}", f"webpack://app/{bob}",
                     f"http://localhost:5173/@fs{bob}/x.js", f"localhost:5173/@fs{bob}", f"@fs{bob}/x", f"/@fs{bob}",
                     f"!!raw-loader!{bob}/x", f"!!raw-loader!./..{bob}/x", f"-I{bob}/include", f"-L{bob}", f'"see{BS}n{bob}/x"',
                     f"see{BS}t{bob}", f"see{BS}r{bob}", f"see{BS}0{bob}", f'see{BS}"{bob}', f"see{BS}'{bob}", f"see{BS}u0022{bob}",
                     f"see{BS}n" + bob.replace("/", BS + "/"), f"/private{bob}", f"{BS * 2}wsl$" + f"/Ubuntu{bob}".replace("/", BS),
                     f"{BS * 2}wsl.localhost" + f"/Ubuntu{bob}".replace("/", BS), f"https://host{bob}", f"https://host/x{bob}",
                     f"https://me:pw@host{bob}", f"~{bob}", f"${{base}}{bob}", f"$HOME{bob}", f"**{bob}", f"/api{bob}", f".x{bob}",
                     f"(web)(../{bob[1:]} ..{bob})", f"[id]{bob}", f"{{base}}{bob}", f"[see](..{bob})", f"see({bob})", f"see[{bob}]", f"see(..{bob})", f"[x]({bob})", f"a,{bob}",
                     f"PATH=/bin:{bob}/bin", f"web{bob} and {bob}", f"web{bob}/x:{bob}", f"a\0{bob}", f"a\0..{bob}", "/.." * 3000 + bob,
                     "../" * 40 + bob[1:], f"/{'a' * 5000}{bob}", f"{BS}/home{BS}/bob"):
            self.assertTrue(self.hits(text, "/src/app", bob), text)
        folder = "D:/work" + BS + "n"  # its last segment reads like an escape
        for text in (folder, folder + "/x", folder + BS + "/x", f"see{BS}n{folder}/x"):
            self.assertTrue(self.hits(text, folder), text)

    def test_a_host_in_brackets(self):
        """PR #28 round 2: https://[::1]/home/<login>/x."""
        bob = HOME_SEG + "/bob"
        for host in ("[::1]", "[::]", "[fe80::a1]", "[2001:db8::1]", "[2001:DB8:0:0:0:0:2:f]", "[::ffff:10.0.0.1]", "[fe80::1%25eth0]",
                     "me:pw@[::1]", "[::1]:5173"):
            for text in (f"https://{host}{bob}/x", f"see http://{host}{bob}", f"//{host}{bob}", f"https://{host}/a{bob}"):
                self.assertTrue(self.hits(text, bob), text)
                self.assertFalse(self.hits(text.replace(bob, bob + "by"), bob), text)
        for text in (f"[::1]{bob}", f"GET [fe80::2]{bob}", f"https://[::1]/c{bob}"):
            self.assertTrue(self.hits(text, bob, "C:" + bob), text)
        for text in (f"x[::1]{bob}", f"web/[::1]{bob}", f"[a:b1]{bob}", f"[:1]{bob}", f"[::x1]{bob}", f"[::1]x{bob}", f"[a::b c]x{bob}",
                     f"https://[::1]:a/b{bob}", f"[::1] web{bob}", f"[::1]]a{bob}"):
            self.assertFalse(self.hits(text, bob), text)

    def test_a_colour_code_before_a_path(self):
        """PR #28 round 2: what a program prints in colour; ESC as it is, written out, or gone (a stored line)."""
        bob, esc = HOME_SEG + "/bob", chr(27)
        ends = ("[0m", "[1;32m", "[m", "[K", "[38;5;12m", "[38:2::1:2:3m", "[01m" + esc + "[K")
        for code in [esc + e for e in ends] + [chr(155) + "0m", esc + "[2J", esc + "[?25h", BS + "u001b[1;32m", BS + "x1b[0m", BS + "x1B[0m",
                                              BS + "033[1;31m", BS + "e[0m", BS + "u{1b}[0m", "%1b[1;32m", "^[[0m", "^[[1;32m"]:
            for text in (f"{code}{bob}/x", f"at {code}{bob}", f"seen{code}{bob}"):
                self.assertTrue(self.hits(text, bob), repr(text))
                self.assertFalse(self.hits(text.replace(bob, bob + "by"), bob), repr(text))
            self.assertTrue(self.hits(f"{code}/c{bob}", "C:" + bob), repr(code))
        for e in ends:
            for text in (f"{esc}{e}{bob}/x", f"at {esc}{e}{bob}/x"):
                self.assertTrue(self.hits(evidence.safety.one_line(text), bob), repr(text))
        for text in (f"{esc}[0mweb{bob}", f"{esc}[0m web{bob}", f"{esc}[1;32mweb{bob}{esc}[0m/x", f" [0mweb{bob}", f"web/[0m{bob}", f"x[1m{bob}",
                     f" [x1m{bob}", f" [0x{bob}", f" 0m{bob}", f"32m{bob}", f"web[id{bob}", f" [2J{bob}", f"m{bob}",
                     f"{esc}[0m {bob[1:]}", f"{esc}0m{bob}"):
            self.assertFalse(self.hits(text, bob), repr(text))

    def test_several_folders_give_what_each_alone_gives(self):
        """F1: the matches of all folders are visited in one pass; no folder changes the answer for another."""
        rng, bob = random.Random(12), HOME_SEG + "/bob"
        forms = (bob, "/p/q", "/p/q-r", "/s/app", "c:/p/q", "d:/w")
        parts = [bob, "/p/q", "-r", "/s/app", "/w", "C:", "/c", "/d", "a", "web", " ", "[", "]", "/", "(", ")", "@", ":", "5173", "..",
                 "http://", "x/" * 40, "[::1]", " [0m"]
        seen = set()
        for _ in range(4000):
            text = "".join(rng.choice(parts) for _ in range(rng.randrange(1, 14)))
            some, cut = tuple(rng.sample(forms, rng.randrange(2, 6))), rng.random() < .3
            want = any(evidence.names_folder(text, (f,), cut) for f in some)
            seen.add(want)
            self.assertEqual(evidence.names_folder(text, some, cut), want, (text, some, cut))
        self.assertEqual(seen, {True, False})

    def test_the_walk_back_gives_what_a_plain_one_gives(self):
        """The path around a match is walked in blocks and once; a slow walk is the measure."""
        rng, ends = random.Random(11), re.compile(r"[^\w.~+@%$#*()\[\]{}/-]|[\[({](?![\w\[({]|\.\.\.\w)|(?<=\])\(")

        def plain(t, p):
            while p and not ends.match(t, p - 1):
                p -= 1
            return p
        for _ in range(300):
            t = "".join(rng.choice(["a", "/", "(", "[", ")", "]", "...", ".", " ", ":", "b/" * rng.choice([1, 40, 300]), "/q/r"])
                        for _ in range(rng.randrange(1, 40)))
            text = evidence._PathText(t)
            for p in [rng.randrange(len(t) + 1) for _ in range(12)]:
                self.assertEqual(text._begin(p), plain(t, p), (t, p))

    def test_a_folder_on_a_drive(self):
        """Rule B, on every system."""
        me = USERS_SEG + "/me"
        for folder in ("C:" + me, "c:" + me.replace("/", BS), "/mnt/c" + me, "/cygdrive/c" + me, "/c" + me):
            forms = evidence.path_forms(folder)
            self.assertEqual(forms, {"c:" + me.lower()}, folder)
            for text in ("C:" + me, "c:" + me.upper() + "/x", ("C:" + me).replace("/", BS * 2), "/c" + me, "/mnt/c" + me, "/MNT/C" + me,
                         "/cygdrive/c" + me, f"{BS * 2}host{BS}c$" + me.replace("/", BS), "/host_mnt/c" + me, "../../mnt/c" + me,
                         "/run/desktop/mnt/host/c" + me, "file:///C:" + me, "file:///c%3A" + me, "/@fs/C:" + me, "-IC:" + me,
                         "at" + BS + "nC:" + me, "x/C:" + me, "webC:" + me, "see" + BS + "n/c" + me, "https://h/c" + me):
                self.assertTrue(evidence.names_folder(text, forms), (folder, text))
            for text in ("GET /users/me", "GET /api/users/me", me + "/x", "https://h" + me, "D:" + me, "/d" + me, "web/c" + me,
                         "web/mnt/c" + me, "C:" + me + "2", "/abc" + me, "c" + me, "$" + me, "c$" + me, "/cc$" + me, ":" + me,
                         "C:/x" + me, "d%3a" + me):
                self.assertFalse(evidence.names_folder(text, forms), (folder, text))
        self.assertTrue(self.hits("c:/proj/x", "C:/proj"))  # at any depth
        self.assertFalse(self.hits("GET /proj/x", "C:/proj"))

    def test_a_folder_without_a_drive_has_one_form(self):
        """Rule C: case counts on Linux only."""
        for any_case in (False, True):
            with mock.patch.object(evidence, "_ANY_CASE", any_case):
                for given in ("/srv/App", HOME_SEG + "/Bob"):
                    self.assertTrue(self.hits(f"see {given}/x", given))
                    self.assertEqual(self.hits(f"see {given.upper()}/x", given), any_case)
                    self.assertEqual(self.hits(f"see {given.lower()}/x", given), any_case)

    def test_the_depth_of_a_folder(self):
        """Rule D: the home folder is no exception."""
        for path in ("/", "/root", "/app", "/data", "/tmp/", "C:/", "/mnt/c", "/c", "/cygdrive/d/", "", "app/x", "~"):
            self.assertEqual(evidence.path_forms(path), set(), path)
        self.assertEqual(evidence.path_forms("/app/x"), {"/app/x"})
        with mock.patch.object(os.path, "expanduser", lambda p: "/root"), mock.patch.object(os.path, "abspath", str), \
                mock.patch.object(os.path, "realpath", str), mock.patch.object(evidence, "_short_name", lambda p: None):
            self.assertFalse(evidence.machine_path("/srv/bp-test/r", "see /root/.ssh/id"))

    def test_the_user_folder_around_a_known_folder(self):
        """Rule E."""
        for base in ("C:" + USERS_SEG, "/mnt/c" + USERS_SEG, "D:" + HOME_SEG, USERS_SEG, HOME_SEG):
            for known in (base + "/bob/a/b", base + "/bob"):
                self.assertTrue(self.hits(base + "/bob/other", known), known)
                self.assertFalse(self.hits(base + "/bobby/x", known), known)
                self.assertFalse(self.hits("GET /users/public", known), known)
            for shared in ("Public", "Shared", "Default", "Default User", "All Users", "public"):
                self.assertFalse(self.hits(f"{base}/{shared}/x", f"{base}/{shared}/p/q"), (base, shared))
                self.assertTrue(self.hits(f"{base}/{shared}/p/q", f"{base}/{shared}/p/q"), (base, shared))
        for known, other in (("/srv" + HOME_SEG + "/bob/p", "/srv" + HOME_SEG + "/bob/x"),
                             ("C:/x" + USERS_SEG + "/bob/p", "C:/x" + USERS_SEG + "/bob/x"), ("/srv/bob/p", "/srv/bob/x")):
            self.assertFalse(self.hits(other, known), known)
        with mock.patch.object(evidence, "_ANY_CASE", False):
            self.assertFalse(self.hits("GET /users/bob/x", "/users/bob/p"))  # no folder of users on Linux

    def test_a_folder_as_a_url_spells_it(self):
        """Rule F."""
        for folder in ("C:" + USERS_SEG + "/Jo Ann", "C:/work/caf\u00e9 (1)", "/srv/x/Jo Ann", "/srv/x/caf\u00e9 (1)", "/srv/x/a+b"):
            path = folder if folder[0] == "/" else "/" + folder
            spelled = {"file://" + urllib.parse.quote(path, safe=safe) for safe in ("/", "/:", "/:()", "/:()+")}
            for text in spelled | {re.sub("%..", lambda m: m.group(0).lower(), x) for x in spelled}:
                self.assertTrue(self.hits(text + "/x", folder), text)
                self.assertFalse(self.hits(text + "x", folder), text)
        self.assertEqual(evidence.path_forms("/srv/x"), {"/srv/x"})

    def test_a_text_that_was_cut_short(self):
        """Rule G: its end counts when it reaches into the folder's own name."""
        for folder in ("C:" + USERS_SEG + "/jordan", "/srv/x/jordan", "/srv/x/jo ann", "C:/jordan", "/srv/x/x/x"):
            parent, name = folder.rsplit("/", 1)
            for n in range(1, len(name)):
                text = f"see {parent}/{name[:n]}"
                self.assertEqual((self.hits(text, folder, cut=True), self.hits(text, folder)), (True, False), text)
                self.assertFalse(self.hits(text + "?", folder, cut=True), text)
                self.assertFalse(self.hits(f"web{re.sub('^C:', '/c', parent)}/{name[:n]}", folder, cut=True), text)
            for text in (f"see {parent}/", f"see {parent}", f"see {parent}/{name[0]}q", "see " + name[:2]):
                self.assertFalse(self.hits(text, folder, cut=True), text)
        self.assertTrue(self.hits("file:///srv/x/jo%2", "/srv/x/jo ann", cut=True))
        self.assertTrue(evidence.machine_path(self.app, self.app.as_posix()[:-1], cut=True))

    @unittest.skipUnless(os.name == "nt", "spellings of Windows")
    def test_device_and_share_paths(self):
        for given, want in ((BS * 2 + "?" + BS + "C:" + BS + "work" + BS + "Bob", {"c:/work/bob"}),
                            (BS * 2 + "?" + BS + "UNC" + BS + "host" + BS + "share" + BS + "p", {"/host/share/p"}),
                            (BS * 2 + "host" + BS + "share" + BS + "p", {"/host/share/p"})):
            self.assertEqual(evidence.path_forms(given), want)

    def test_a_folder_given_with_dots_or_relative(self):
        """abspath undoes them, also where the real path cannot be found."""
        with mock.patch.object(os.path, "realpath", side_effect=OSError(5, "no")), \
                mock.patch.object(evidence, "_short_name", lambda p: None):
            self.assertEqual(evidence.folder_forms([self.BASE + "/a/../deep/b"]), tuple(evidence.path_forms(self.BASE + "/deep/b")))
            self.assertEqual(evidence.folder_forms(["not/absolute", "", "~"]), ())
            self.assertTrue(self.names(os.path.join(os.getcwd(), "zz") + "/x", "zz"))

    @unittest.skipIf(os.name == "nt", "links need a right on Windows")
    def test_a_folder_typed_through_a_linked_parent(self):
        real = self.tmp / "real" / "app"
        real.mkdir(parents=True)
        os.symlink(self.tmp / "real", self.tmp / "link")
        typed = self.tmp / "link" / "app"
        for p in (typed, real):
            self.assertTrue(self.names(f"import '{p.as_posix()}/x.js'", typed), p)

    @unittest.skipUnless(os.name == "nt", "8.3 names are of Windows")
    def test_the_short_and_the_long_name(self):
        short = evidence._short_name(self.root)
        if not short or short.lower() == str(self.root).lower():
            self.skipTest("no 8.3 names on this volume")
        long = os.path.realpath(self.root)
        for given in (short, long):
            for text in (short, long):
                self.assertTrue(self.names("in " + text + BS + "x", root=given), (given, text))

    def test_a_folder_is_known_by_its_short_name_too(self):
        """The temp folder lies outside the home here, so no other known folder covers its 8.3 form (6.2)."""
        temp, short = self.BASE + "/Temporary Files/run", self.BASE + "/TEMPOR~1/run"
        with mock.patch.dict(os.environ, {"TEMP": temp, "TMP": temp}), mock.patch.object(tempfile, "tempdir", temp), \
                mock.patch.object(evidence, "_short_name",
                                  lambda path: short if str(path).replace(BS, "/") == temp else None):
            for text in (temp, short):
                self.assertTrue(self.names("in " + text + "/x"), text)
            self.assertFalse(self.names("in " + self.BASE + "/TEMPOR~2/run/x"))

    def test_the_folders_are_resolved_once(self):
        with mock.patch.object(evidence, "folder_forms", wraps=evidence.folder_forms) as build:
            for i in range(50):
                self.names(f"GET /x/{i}", Path(self.BASE + "/resolved/once"))
        self.assertEqual(build.call_count, 1)
        other = Path(self.BASE + "/another/home")
        with mock.patch.dict(os.environ, {"HOME": str(other), "USERPROFILE": str(other)}):
            self.assertTrue(self.names(other.as_posix()))  # another home is another list

    def test_spellings_that_are_not_covered(self):
        """Stated in the contract."""
        p = self.app.as_posix()
        self.assertFalse(self.names(p.replace("/", "%2F")))
        self.assertFalse(self.names(p.replace("/", BS + "u005c")))
        self.assertFalse(self.names(p.rsplit("/", 1)[0] + "/x/../" + self.app.name))
        self.assertFalse(self.names(p + "@host"))


class PublicHelperTest(unittest.TestCase):
    def test_the_old_private_names_still_work(self):
        for name in ("read_bytes", "bad_study", "safe_rel", "DRIVE_PATH", "CONTROL", "digest_of", "ensure_dir"):
            self.assertIs(getattr(evidence, name), getattr(evidence, "_" + name), name)


class AddedExcerptTest(TempProject):
    """Item 1 of the final round: the line evidence add reads is checked like any stored excerpt."""

    def add(self, text, line):
        self.put("src/a.js", text)
        r = self.cli("evidence", "add", "--kind", "note.a", "--key", f"k{line}", "--claim", "A claim.", "--basis", "observed",
                     "--path", "src/a.js", "--line", str(line), "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout)["data"]["record"], r.stderr

    def test_a_line_that_names_a_known_folder_is_not_kept(self):
        place = self.root.as_posix()
        text = f"one\nopen('{place}/x.js')\n{'k' * (161 - len(place))} {place}/x\n"
        rec, err = self.add(text, 2)
        self.assertEqual((rec["source"]["excerpt"], rec["source"]["path"], rec["source"]["line"]), (None, "src/a.js", 2))
        self.assertIn("warning: line 2 of src/a.js names a folder of this machine", err)
        self.assertNotIn(place, err)
        self.assertIsNone(self.add(text, 3)[0]["source"]["excerpt"])  # the cut takes its last two characters
        rec, err = self.add(text, 1)
        self.assertEqual((rec["source"]["excerpt"], err), ("one", ""))
        self.assertNotIn(place, "".join(project_text(self.root).values()))


    def test_an_excerpt_cut_inside_the_name_of_a_folder(self):
        """PR #28 round 2: at every place of the cut. The folder is invented: the real ones lie in one another."""
        from bp.commands import evidence as cmd
        place = "/work/bp-test/jordan"
        need = place.rfind("/") + 2
        with mock.patch.object(evidence, "known_folders", lambda root, folders=(): (place,)):
            for reach in range(1, len(place) + 1):  # so many characters of the place are kept
                line = "k" * (159 - reach) + " " + place[:reach]
                for rest, bare in ((place[reach:] + "/x.js", reach >= need), ("", reach == len(place))):  # cut; the line ends there
                    self.put("src/a.js", f"{line}{rest}\n")
                    with contextlib.redirect_stderr(io.StringIO()) as err:
                        got = cmd._source(self.root, "src/a.js", 1)
                    self.assertEqual((got["excerpt"], got["line"], got["digest"] is None), (None if bare else line, 1, False), (reach, rest))
                    self.assertEqual("names a folder of this machine" in err.getvalue(), bare, (reach, rest))


class RecordFieldTypesTest(TempProject):
    """Minor: wrong types at every key of a record that passes the minimum shape never crash show, list, stale or
    export."""

    def test_every_key_with_wrong_types(self):
        good = evidence.make_record("S-notes", "note.x", "k", "A claim.", "observed",
                                    {"artifact": ".", "path": "a.txt", "line": 1, "offset": None,
                                     "digest": "sha256:" + "a" * 64, "excerpt": "x"}, by="agent:t")
        evidence.add(self.root, "S-notes", good)
        lines = []
        for i, (key, value) in enumerate([(k, v) for k in ("limitations", "links", "data", "by", "at", "coverage",
                                                           "superseded", "study")
                                          for v in (5, None, "x", [1, None], {"a": 1}, True)]):
            lines.append(json.dumps(dict(good, id="ev-%016x" % (i + 1), **{key: value})))
        for k in ("artifact", "path", "line", "offset", "digest", "excerpt"):
            for j, v in enumerate((5, ["x"], {"a": 1}, True, -1)):
                rid = "ev-%016x" % (1000 + j * 10 + len(k))
                lines.append(json.dumps(dict(good, id=rid, source=dict(good["source"], **{k: v}))))
        with open(self.root / ".blueprint/studies/S-notes/evidence.jsonl", "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        ids = [json.loads(x)["id"] for x in lines]
        from bp.commands import evidence as cmd
        for i in ids:  # every record, in this process
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cmd._show(argparse.Namespace(id=i, json=False, cmd="evidence"), self.root)
            self.assertIn(i, out.getvalue())
            self.assertNotRegex(out.getvalue(), r"(?m) (line|offset) (?![0-9-]+( |$))\S")
        for args in [["evidence", "show", i] for i in ids[::20]] + [["evidence", "list"], ["evidence", "list", "--stale"],
                                                                     ["evidence", "stale"],
                                                                     ["evidence", "export", "--out", self.tmp / "b.json"]]:
            r = self.cli(*args, extra={})
            self.assertIn(r.returncode, (0, 1), f"{args}: {r.stderr}")
            self.assertNotIn("Traceback", r.stderr, args)
            self.assertNotIn("unexpected error", r.stderr, args)


class FreshnessRound3Test(TempProject):
    def study(self):
        p = FA.make_apk(self.root / "a.apk", FA.SNAGDESK_MANIFEST, None, None, files={"assets/x.blob": "x"})
        engine.run_study(self.root, "mobile", p, own=True, lanes=[MOBILE])
        study = dict(evidence.load_study(self.root, "S-a"))
        study["target"] = dict(study["target"], digest=None)  # no fast path
        rec = [r for r in evidence.load(self.root, "S-a") if r["key"] == "assets/x.blob"][0]
        return study, rec

    def test_a_resolver_that_raises_a_parse_error_makes_the_record_stale(self):
        study, rec = self.study()
        nested = dict(rec, source=dict(rec["source"], path="assets/x.blob!/in.txt", digest="sha256:" + "1" * 64))

        def broken(outer, inner, budget):
            raise ValueError("not a blob")
        states, unchecked = evidence.freshness_check(self.root, study, [nested], resolvers={".blob": broken})
        self.assertEqual((states[nested["id"]], unchecked), ("stale", {}))

    def test_a_file_that_cannot_be_read_is_not_checked(self):
        self.put("src/a.js", "a\n")
        engine.run_study(self.root, "source", self.root / "src", tracked=True, lanes=[SOURCE])
        study, recs = evidence.load_study(self.root, "S-src"), evidence.load(self.root, "S-src")
        with mock.patch.object(evidence._Hashes, "proof_digest", side_effect=PermissionError(13, "denied")):
            states, unchecked = evidence.freshness_check(self.root, study, recs)
        self.assertEqual(set(states.values()), {"unknown"})
        self.assertEqual(set(unchecked.values()), {evidence.UNREADABLE})


@unittest.skipIf(os.name == "nt" or not hasattr(os, "mkfifo"), "named pipes are a POSIX thing")
class FifoAppendTest(TempProject):
    def test_evidence_add_on_a_fifo_evidence_file_returns(self):
        evidence.add(self.root, "S-notes", rec_for_tests("k1"))
        path = self.root / ".blueprint/studies/S-notes/evidence.jsonl"
        path.unlink()
        os.mkfifo(path)
        try:
            r = subprocess.run([S.PY, str(isolated_launcher({})), "evidence", "add", "--kind", "note.x", "--key", "k2",
                                "--claim", "C.", "--basis", "inferred", "--root", str(self.root)], cwd=self.root,
                               capture_output=True, text=True, env=S.tool_env(), timeout=30)
        except subprocess.TimeoutExpired:
            self.fail("evidence add blocked on a named pipe")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("not a regular file", r.stderr)


class StoredSecretGuardTest(unittest.TestCase):
    def test_make_record_refuses_a_value_that_still_holds_a_secret(self):
        """Normalising comes before scrubbing, so no input reaches this guard today; test it directly by making
        scrubbing a no-op."""
        with mock.patch.object(safety, "final", lambda t: t):
            with self.assertRaises(ValueError):
                evidence.make_record("S-a", "note.x", "k", "Uses " + FT.SECRETS["aws-key"], "observed",
                                     {"artifact": ".", "path": None, "line": None, "offset": None, "digest": None},
                                     by="agent:t")


# ------------------------------------------------------------------------------------------------ review round 4

JSON_VALUES = (None, True, False, 5, -1.5, "x", "", [], ["x"], [{"a": [1]}], {}, {"a": 1}, {"a": {"b": ["x"]}})


def keys_read():
    """Every key this workstream's sources name in a .get("k"), a ["k"], a "k" in x, a loop over literal
    names or a dict literal: a new field that any reader uses is in the sweep the day it is written."""
    out = set()
    for path in OWN_SOURCES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            found = []
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                found = node.args[:1]
            elif isinstance(node, ast.Subscript):
                found = [node.slice]
            elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                found = [node.left]
            elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.iter, (ast.Tuple, ast.List)):
                found = node.iter.elts  # for k in ("a", "b"): x.get(k)
            elif isinstance(node, ast.Dict):
                found = [k for k in node.keys if k is not None]
            out.update(n.value for n in found if isinstance(n, ast.Constant) and isinstance(n.value, str)
                       and re.fullmatch(r"[A-Za-z]{2,20}", n.value))
    return sorted(out)


def behaviour_fields():
    """The fields of a behaviour record as the contract's table (6.11) names them; () when the contract is not in this
    tree (then the keys the sources read are swept)."""
    contract = S.SKILL.parent / "maintainers" / "design" / "v2-contract.md"
    if not contract.is_file():
        return ()
    text = contract.read_text(encoding="utf-8").split("### 6.11 ", 1)[1].split("\n### ", 1)[0]
    return tuple(re.findall(r"(?m)^\| `(\w+)` \|", text))


def places(obj, at=()):
    """Every place in a JSON value: the path of each member and list entry, at any depth."""
    for k, v in obj.items() if isinstance(obj, dict) else enumerate(obj) if isinstance(obj, list) else ():
        yield at + (k,)
        yield from places(v, at + (k,))


def damaged(obj, extra=()):
    """(place, value, copy of obj with value there) for every place of obj, and every key of extra at its top level and
    in each of its objects, times every JSON value."""
    spots = set(places(obj))
    inner = [()] + [p for p in spots if isinstance(functools.reduce(lambda o, k: o[k], p, obj), dict)]
    spots |= {p + (k,) for p in inner for k in extra}
    for spot in sorted(spots, key=str):
        for value in JSON_VALUES:
            new = copy.deepcopy(obj)
            holder = functools.reduce(lambda o, k: o[k], spot[:-1], new)
            holder[spot[-1]] = copy.deepcopy(value)
            yield spot, value, new


class DamageSweepTest(TempProject):
    """R4-B1: every key of behaviours.json, study.json and an evidence record with every JSON type, through every reader
    of this workstream and every command that existed before it. The fields come from real objects, the contract's
    table and the sources, never from a list kept here."""

    @classmethod
    def setUpClass(cls):
        extra = keys_read()
        base = {"artifact": "a.zip", "path": "in.txt", "line": 1, "offset": 3, "digest": "sha256:" + "a" * 64,
                "excerpt": "x"}
        rec = evidence.make_record("S-d", "note.x", "k", "A claim.", "observed", base, {"count": 1, "from": ["x"]},
                                   ["a limit"], links=["ev-" + "1" * 16], by="agent:t", at="2026-01-01T00:00:00Z")
        rec["superseded"] = False
        beh = {k: "x" for k in behaviour_fields()}
        beh.update(id="B-x", status="reviewed", evidence=[rec["id"]], trigger={"kind": "route", "key": "GET /x"},
                   enforcedAt=[{"path": "a", "line": 1, "symbol": "s"}], test={"path": "a", "name": "t"})
        study = dict(evidence.notes_study(), id="S-d", kind="source")
        study["counts"] = {"evidence": 1, "byKind": {"note.x": 1}, "secrets": 0}
        study["coverage"] = dict(evidence.empty_coverage(), skipped={"binary": 1}, missing=["x"], notes=["n"])
        cls.study = study
        cls.records = [r if spot == ("id",) else dict(r, id="ev-%016x" % n)
                       for n, (spot, _, r) in enumerate(damaged(rec, extra), 1)]
        cls.behaviours = [b if spot == ("id",) else dict(b, id=f"B-{n}")
                          for n, (spot, _, b) in enumerate(damaged(beh, extra), 1)]
        cls.studies = [s if spot == ("id",) else dict(s, id=f"S-d{n}")
                       for n, (spot, _, s) in enumerate(damaged(study), 1)]  # one folder each: the real places only
        cls.more_studies = [s for _, _, s in damaged(study, extra)]  # and every key the sources read, in this process

    def damage(self, root):
        """Every damaged record, behaviour and study in the store of one project. behaviours.json stays under the
        size up to which the map reads it."""
        base = root / ".blueprint/studies"
        base.mkdir(parents=True, exist_ok=True)

        def folder(sid, study):
            d = base / sid
            d.mkdir()
            (d / "study.json").write_text(json.dumps(study), encoding="utf-8")
            return d
        for n in range(0, len(self.records), 500):
            sid = f"S-r{n}"
            text = "".join(json.dumps(r) + "\n" for r in self.records[n:n + 500])
            (folder(sid, dict(self.study, id=sid)) / "evidence.jsonl").write_text(text, encoding="utf-8")
        for n in range(0, len(self.behaviours), 500):
            sid = f"S-b{n}"
            path = folder(sid, dict(self.study, id=sid)) / "behaviours.json"
            path.write_text(json.dumps({"study": sid, "behaviours": self.behaviours[n:n + 500]}), encoding="utf-8")
            self.assertLess(path.stat().st_size, evidence.BEHAVIOURS_SMALL)
        for n, value in enumerate(JSON_VALUES):  # the whole file, and each of its two keys
            for part, obj in (("f", value), ("s", {"study": value, "behaviours": []}), ("l", {"behaviours": value})):
                sid = f"S-w{part}{n}"
                (folder(sid, dict(self.study, id=sid)) / "behaviours.json").write_text(json.dumps(obj), encoding="utf-8")
            (folder(f"S-ws{n}x", value) / "evidence.jsonl").write_text(json.dumps(value) + "\n", encoding="utf-8")
        for n, s in enumerate(self.studies, 1):
            folder(f"S-d{n}", s)
        graph = {"files": ["a"], "imports": {"a": ["b"]}, "unresolved": {"a": ["c"]}, "routes": {"a": ["GET /"]},
                 "tests": ["a"]}  # the shape of 6.4: every value at every place, and files that are no JSON
        bodies = [json.dumps(v) for v in JSON_VALUES] + [json.dumps(g) for _, _, g in damaged(graph)]
        bodies += ["", "{nope", "[" * 100000, "\ufeff{}", '{"files": NaN}', "\x00\x01"]
        for n, body in enumerate(bodies):
            (folder(f"S-g{n}", dict(self.study, id=f"S-g{n}")) / "graph.json").write_text(body, encoding="utf-8")
        (folder("S-gdir", dict(self.study, id="S-gdir")) / "graph.json").mkdir()
        odd = [lambda p: os.symlink(root / "nowhere", p)] + ([os.mkfifo] if hasattr(os, "mkfifo") else [])
        for n, make in enumerate(odd):
            try:
                make(folder(f"S-godd{n}", dict(self.study, id=f"S-godd{n}")) / "graph.json")
            except OSError:
                pass  # links need a right this Windows account may not have

    def test_the_fields_are_generated(self):
        for key in ("status", "evidence", "id", "digest", "coverage", "superseded", "authorization"):
            self.assertIn(key, keys_read())
        if behaviour_fields():
            self.assertGreaterEqual(len(behaviour_fields()), 15)
            self.assertTrue({"id", "status", "evidence", "trigger"} <= set(behaviour_fields()))
        self.assertTrue(any(b["status"] == ["x"] for b in self.behaviours))
        self.assertTrue(any(isinstance(b["id"], dict) for b in self.behaviours))

    def test_every_reader_in_process(self):
        self.damage(self.root)
        ctx = {}
        evidence.context(self.root, {}, {}, ctx)
        json.dumps(evidence.map_payload(ctx))
        ids = evidence.validate_context(self.root, {"unknowns": []})["evidenceIds"]
        self.assertIn(next(r["id"] for r in self.records if evidence.shape_ok(r)), ids)
        for r in self.records:
            evidence.validate_record(r), evidence.edited(r), evidence.counts_of([r]), evidence.record_id(r)
            evidence.freshness_check(self.root, self.study, [r] if evidence.shape_ok(r) else [], target=self.root)
        for b in self.behaviours:
            self.assertIn(sum(evidence.behaviour_counts([b]).values()), (0, 1))
        for s in self.more_studies:
            evidence.rebuild_study(s)
            if not evidence._study_problem("S-d", s):
                json.dumps(evidence.summary(s, []))
                evidence.freshness_check(self.root, s, [])
        from bp.commands import evidence as ecmd, study as scmd
        for r in filter(evidence.shape_ok, self.records):
            with mock.patch.object(ecmd, "_studies", lambda root, sid: [("S-d", self.study)]), \
                    mock.patch.object(evidence, "load", lambda root, sid, r=r: [r]), \
                    contextlib.redirect_stdout(io.StringIO()):
                ecmd._show(argparse.Namespace(id=r["id"], json=False, cmd="evidence show"), self.root)
        for s in self.more_studies:
            if not evidence._study_problem("S-d", s):
                with mock.patch.object(evidence, "load_study", lambda root, sid, s=s: s), \
                        contextlib.redirect_stdout(io.StringIO()):
                    scmd._show(argparse.Namespace(study=s["id"], json=False, cmd="study show"), self.root)

    def test_import_of_and_into_damage(self):
        bundle = {"format": evidence.FORMAT, "studies": [self.study] + self.studies,
                  "records": [dict(r, study="S-d") if isinstance(r.get("study"), str) else r for r in self.records],
                  "behaviours": [{"study": "S-d", "behaviours": self.behaviours}]
                  + [{"study": v, "behaviours": v} for v in JSON_VALUES] + list(JSON_VALUES)}
        evidence.import_bundle(self.root, bundle)
        path = self.root / ".blueprint/studies/S-d/behaviours.json"
        path.write_text(json.dumps({"study": "S-d", "behaviours": self.behaviours + list(JSON_VALUES)}), encoding="utf-8")
        counts = evidence.import_bundle(self.root, dict(bundle, behaviours=[
            {"study": "S-d", "behaviours": [{"id": "B-new", "status": "candidate"}]}]))
        self.assertEqual(counts["behaviours"]["added"], 1)
        evidence.export_bundle(self.root, ["S-d"])

    def test_the_new_commands_on_a_damaged_store(self):
        self.damage(self.root)
        self.put("src/a.js", "a\n")
        for args in (["evidence", "list"], ["evidence", "list", "--stale", "--json"], ["evidence", "stale", "--strict"],
                     ["evidence", "export", "--study", "S-r0", "--study", "S-b0", "--out", self.tmp / "b.json"],
                     ["evidence", "add", "--kind", "note.a", "--key", "k", "--claim", "C.", "--basis", "inferred"],
                     ["study", "list"], ["study", "list", "--json"], ["study", "show", "S-b0"],
                     ["study", "show", "S-g0"], ["study", "show", "S-gdir"],
                     ["study", "source", self.root, "--id", "S-r0", "--replace"],
                     ["study", "source", self.root, "--id", "S-g0", "--replace"],
                     ["study", "source", self.root, "--id", "S-gdir", "--replace"]):
            r = self.cli(*args)
            self.assertIn(r.returncode, (0, 1), f"{args}: {r.stderr[-2000:]}")
            for text in (r.stdout, r.stderr):
                self.assertNotIn("Traceback", text[-4000:], args)
                self.assertNotIn("unexpected error", text[-4000:], args)

    def test_every_earlier_command_answers_as_in_a_clean_twin(self):
        from test_validate import v2_plan
        commands = [["status"], ["status", "--json"], ["export", "json"], ["validate", "--json"], ["validate"]]
        plan, files = v2_plan(), ("Cargo.toml",)
        if (S.PACKAGE / "records.py").exists():
            import test_records as R
            plan, files = R.base_plan(), R.ALL_FILES
            commands += [["verify", "--run"], ["verify", "--feature", R.FID, "--run", "--by", "evaluator"],
                         ["accept", R.FID, "--by", "evaluator", "--mode", "cli", "--result", "C3=pass"]]
        commands += [["claim", "Cargo.toml", "--by", "cto-architect"], ["mark", "Cargo.toml", "built", "--by",
                     "cto-architect"], ["task", "T-domain", "doing", "--by", "owner"], ["sync"], ["render"], ["status"]]
        twins = []
        for name in ("clean", "damaged"):  # names of one length, so nothing is cut or wrapped differently
            root = self.tmp / f"{name:_<8}"
            (root / ".blueprint").mkdir(parents=True)
            (root / ".blueprint/blueprint.json").write_text(json.dumps(plan), encoding="utf-8")
            for rel in files:
                self.put(rel, "x\n", root)
            twins.append(root)
        self.damage(twins[1])

        def answer(root, args):
            r = S.run_script(S.LAUNCHER, args + ["--root", root], root, env=S.tool_env())
            text = r.stdout + "\n--\n" + r.stderr
            for form in (str(root), root.as_posix(), json.dumps(str(root))[1:-1]):
                text = text.replace(form, "<root>")
            text = re.sub(r"\d{4}-\d\d-\d\dT[0-9:.+Z-]+", "<time>", text)
            return r.returncode, re.sub(r"\b\d+(\.\d+)? ?m?s\b|\b(ve|vr)-[0-9a-f]+|sha256:[0-9a-f]+", "<n>", text)
        for args in commands:
            want, got = answer(twins[0], args), answer(twins[1], args)
            self.assertEqual(want[0], 0, f"{args}: {want[1][-2000:]}")  # the command does its work, not a refusal
            self.assertEqual(got[0], want[0], f"{args}: {got[1][-2000:]}")
            self.assertEqual(got[1], want[1], args)
        self.assertTrue((twins[1] / ".blueprint/map.html").is_file())


class LazyIdsTest(TempProject):
    """R4-m5: the ids are read only when something asks."""

    def test_nothing_is_read_until_it_is_asked(self):
        r, _ = evidence.add(self.root, "S-notes", rec(study="S-notes"))
        real, other = evidence.load_info, "ev-" + "f" * 16
        uses = {"in": lambda x: self.assertTrue(r["id"] in x and other not in x), "len": lambda x: self.assertEqual(len(x), 1),
                "iter": lambda x: self.assertEqual(list(x), [r["id"]]), "bool": lambda x: self.assertTrue(x),
                "eq": lambda x: self.assertTrue(x == {r["id"]} and {r["id"]} == x and not x != {r["id"]}),
                "minus": lambda x: self.assertEqual({r["id"], other} - x, {other}),
                "and": lambda x: self.assertEqual(x & {r["id"], other}, {r["id"]}),
                "subset": lambda x: self.assertTrue(x.issuperset([r["id"]]) and {r["id"]} <= x),
                "copy": lambda x: self.assertEqual(copy.copy(x), {r["id"]}), "repr": lambda x: self.assertIn(r["id"], repr(x))}
        for name, use in uses.items():
            with mock.patch.object(evidence, "load_info", side_effect=real) as spy:
                ids = evidence.validate_context(self.root, {"unknowns": [{"id": "U-a", "evidenceFor": []}]})["evidenceIds"]
                self.assertIsInstance(ids, set)
                self.assertEqual(spy.call_count, 0, name)
                use(ids)
                use(ids)
                self.assertEqual(spy.call_count, 1, name)

    def test_what_a_reader_may_do_with_unread_ids(self):
        """The documented rule: membership, iteration and len on the object itself (and what is built from them) answer
        as the full set does, whichever comes first. set(ids) and methods of another set are outside the rule."""
        r, _ = evidence.add(self.root, "S-notes", rec(study="S-notes"))
        full, other = {r["id"]}, "ev-" + "f" * 16
        uses = (lambda x: r["id"] in x, lambda x: other in x, lambda x: other not in x, len, bool, list, sorted, tuple,
                lambda x: [i for i in x], lambda x: [i for i in (r["id"], other) if i not in x], lambda x: dict.fromkeys(x),
                lambda x: x == full, lambda x: full == x, lambda x: full - x, lambda x: {other} | x, lambda x: x.copy(),
                copy.deepcopy, lambda x: pickle.loads(pickle.dumps(x)))
        for n, use in enumerate(uses):
            ids = evidence.validate_context(self.root, {})["evidenceIds"]
            self.assertIsInstance(ids, evidence.LazyIds)
            self.assertEqual(use(ids), use(set(full)), n)

    def test_a_plan_that_cites_evidence_gets_a_plain_set(self):
        """unknowns copies the ids with set(ids), which takes a set's own table and calls no method of a subclass: a
        lazy set would copy as empty and every cited id would be reported missing."""
        r, _ = evidence.add(self.root, "S-notes", rec(study="S-notes"))
        for key in ("evidenceFor", "evidenceAgainst"):
            for cited in ([r["id"]], ["ev-" + "f" * 16], "ev-x", {"a": 1}):
                ids = evidence.validate_context(self.root, {"unknowns": [5, {"id": "U-a", key: cited}]})["evidenceIds"]
                self.assertIs(type(ids), set)
                self.assertEqual(set(ids), {r["id"]})

    def test_the_commands_do_not_open_the_records(self):
        """A plan that cites nothing: validate, with every module of this tree, never reads evidence.jsonl."""
        from bp import validate
        from test_validate import v2_plan
        evidence.add(self.root, "S-notes", rec(study="S-notes"))
        plan = v2_plan()
        for u in plan["unknowns"]:
            u.pop("evidenceFor", None), u.pop("evidenceAgainst", None)
        with mock.patch.object(evidence, "load_info", side_effect=AssertionError("read")):
            validate.validate_findings(plan, root=self.root)


class PathRound4Test(TempProject):
    """R4-m1, m2, m4 and m6."""

    def test_item_4_is_a_folder_of_this_user_not_a_route(self):
        for login in ("me", "admin", "bob"):
            for ok in ("GET /users/me returns the profile", "/users/admin", "/api/users/admin/posts", "/users/bob/roles",
                       USERS_SEG + "/" + login, HOME_SEG + "/" + login, HOME_SEG + "/" + login + " x",
                       HOME_SEG + "/" + login + "/", HOME_SEG + "/" + login + "/ x",
                       "/my" + HOME_SEG[1:] + "/" + login + "/x", HOME_SEG + "/" + login + "2/x"):
                self.assertFalse(evidence._login_hit(ok, login), (login, ok))
        for login in ("admin", "bob"):
            for bad in (HOME_SEG + "/" + login + "/x", "C:" + USERS_SEG + "/" + login + "/x", f"({HOME_SEG}/{login}/x)",
                        "..{0}..{0}Users{0}{1}{0}x".format(BS, login), "Users{0}{1}{0}x".format(BS * 2, login)):
                self.assertTrue(evidence._login_hit(bad, login), (login, bad))
        self.assertFalse(evidence._login_hit(HOME_SEG + "/me/x", "me"))  # a login name of two characters
        self.assertFalse(evidence._login_hit(HOME_SEG + "//x", None))
        self.assertEqual(evidence._login_hit(HOME_SEG + "/BOB/x", "bob"), os.name == "nt")

    def test_the_authorization_statement_is_checked(self):
        self.put("src/a.js", "a\n")
        apk = FA.make_apk(self.root / "a.apk", FA.SNAGDESK_MANIFEST, None, None)
        share = BS * 2 + "localhost" + BS + "C$" + BS + "My App" + BS + "licence"
        for text in (f"The licence is at {share}", "The licence is in C:" + BS + "My Docs" + BS + "l.txt",
                     f"The owner agreed, see {self.root.as_posix()}/l.txt"):
            for args in (["study", "mobile", apk], ["study", "capture", apk], ["study", "import", apk, "--from", "rea"]):
                r = self.cli(*args, "--authorization", text, "--json")
                out = json.loads(r.stdout)["error"]
                self.assertEqual((r.returncode, out["code"]), (64, "usage"), (args, text, r.stdout))
                self.assertIn("in words", out["message"])
            with self.assertRaises(BlueprintError) as cm:
                engine.run_study(self.root, "mobile", apk, authorization=text, lanes=[MOBILE])
            self.assertEqual(cm.exception.error, "usage")
        self.assertFalse((self.root / ".blueprint/studies").exists())
        self.assertEqual(self.cli("study", "mobile", apk, "--authorization", "The vendor allows it, see /users/me.")
                         .returncode, 0)


class StudyRound4Test(TempProject):
    def test_a_credential_like_target_path_is_not_stored(self):
        """R4-m3."""
        key = FT.SECRETS["aws-key"]
        self.put(f"src/{key}/a.js", "a\n")
        s = engine.run_study(self.root, "source", self.root / "src" / key, study_id="S-k", tracked=True, lanes=[SOURCE])
        self.assertEqual(s["target"]["path"], "src/<secret:aws-key>")
        for name, text in project_text(self.root).items():
            self.assertNotIn(key, text, name)
        records = evidence.load(self.root, "S-k")
        self.assertTrue(records)
        states, unchecked = evidence.freshness_check(self.root, s, records)  # the target cannot be located: neutral
        self.assertEqual((set(states.values()), unchecked), ({"unknown"}, {}))
        states, _ = evidence.freshness_check(self.root, s, records, target=self.root / "src" / key)
        self.assertEqual(set(states.values()), {"fresh"})
        planted = dict(s, target=dict(s["target"], path=f"src/{key}"))
        self.assertEqual(evidence.rebuild_study(planted)["target"]["path"], "src/<secret:aws-key>")

    def test_every_write_of_a_study_holds_the_lock(self):
        self.put("src/a.js", "a\n")
        seen = []

        def watch(owner, name):
            real = getattr(owner, name)

            def spy(*args, **kw):
                seen.append((name, bool(core._HELD)))
                return real(*args, **kw)
            return mock.patch.object(owner, name, spy)
        with watch(evidence, "write_records_held"), watch(evidence, "write_study_held"), \
                watch(evidence, "sharing_held"), watch(evidence, "write_text"), watch(evidence, "append_held"), \
                watch(evidence.Writes, "commit"):
            for replace in (False, True):
                engine.run_study(self.root, "source", self.root / "src", tracked=True, lanes=[SOURCE], replace=replace)
            evidence.add(self.root, "S-notes", rec(study="S-notes"))
            evidence.write_study_records(self.root, "S-notes", evidence.load(self.root, "S-notes"))
            other = TempProject()
            other.setUp()
            self.addCleanup(other.doCleanups)
            evidence.import_bundle(other.root, evidence.export_bundle(self.root))
        self.assertEqual({n for n, _ in seen}, {"write_records_held", "write_study_held", "sharing_held", "write_text",
                                                "append_held", "commit"})
        self.assertEqual([n for n, held in seen if not held], [])

    def test_a_whole_target_that_cannot_be_read_is_not_checked_and_fails_strict(self):
        apk = FA.make_apk(self.root / "a.apk", FA.SNAGDESK_MANIFEST, None, None, files={"assets/x.blob": "x"})
        engine.run_study(self.root, "mobile", apk, own=True, lanes=[MOBILE])
        study, recs = evidence.load_study(self.root, "S-a"), evidence.load(self.root, "S-a")
        with mock.patch.object(evidence._Hashes, "raw_digest", side_effect=PermissionError(13, "denied")):
            states, unchecked = evidence.freshness_check(self.root, study, recs)
            self.assertEqual(set(states.values()), {"unknown"})
            self.assertEqual(unchecked, {r["id"]: evidence.UNREADABLE for r in recs})
            from bp.commands import evidence as cmd
            args = argparse.Namespace(study=None, target=None, strict=True, json=True, cmd="evidence stale")
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
                cmd._stale(args, self.root)
        self.assertEqual(cm.exception.code, 1)


TAB = S.SKILL / "assets" / "tab-studies.js"
HARNESS = r"""
const fs = require('fs');
function node(tag) {
  return { tag: tag, children: [], attrs: {}, className: '', textContent: '',
    setAttribute: function (k, v) { this.attrs[k] = String(v); }, appendChild: function (c) { this.children.push(c); return c; } };
}
global.document = { createElement: node, createTextNode: function (t) { return { text: String(t) }; } };
function text(n) { return n.text !== undefined ? n.text : (n.textContent || '') + n.children.map(text).join(' '); }
global.BP_TABS = [];
require('vm').runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
if (BP_TABS.length !== 1 || BP_TABS[0].id !== 'studies') throw new Error('the tab did not register once as studies');
const H = { el: function (t, a, k) { const n = node(t); if (a) for (const x in a) { if (x === 'text') n.textContent = a[x];
  else if (x === 'cls') n.className = a[x]; else n.setAttribute(x, a[x]); }
  (k || []).forEach(function (c) { if (c != null) n.appendChild(typeof c === 'string' ? document.createTextNode(c) : c); }); return n; } };
const out = [];
for (const D of JSON.parse(fs.readFileSync(0, 'utf8'))) {
  const host = node('section');
  out.push({ label: BP_TABS[0].label(D), text: (BP_TABS[0].render(host, D, H), text(host)) });
}
console.log(JSON.stringify(out));
"""


class TabTest(unittest.TestCase):
    def run_tab(self, payloads):
        r = subprocess.run(["node", "-e", HARNESS, "--", str(TAB)], input=json.dumps(payloads), capture_output=True,
                           text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_source_is_plain_and_offline(self):
        src = TAB.read_text(encoding="utf-8")
        self.assertIn("id: 'studies'", src)
        for bad in ("http://", "https://", "fetch(", "XMLHttpRequest", "import ", "require(", "innerHTML",
                    "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "WebSocket", "sendBeacon", "url("):
            self.assertNotIn(bad, src, bad)
        self.assertNotIn("</script", src.lower())
        from bp.views.render import tab_scripts
        self.assertTrue(any("id: 'studies'" in t for t in tab_scripts()))

    @unittest.skipUnless(shutil.which("node"), "node is not installed (the tab is run in node)")
    def test_it_draws_studies_and_never_throws(self):
        study = {"id": "S-acme", "kind": "mobile", "target": {"name": "acme.apk", "own": False},
                 "authorization": {"statement": "The vendor's licence allows analysis."}, "tool": "1.9.1",
                 "at": "2027-01-02T03:04:05Z",
                 "coverage": {"filesSeen": 10, "filesScanned": 8, "filesSkipped": 2, "skipped": {"binary": 2},
                              "missing": ["sources/"], "truncated": True, "stoppedBy": "time-limit"},
                 "counts": {"evidence": 42, "secrets": 1},
                 "behaviours": {"candidate": 3, "reviewed": 1, "rejected": 0}}
        outs = self.run_tab([{"studies": [study]}, {}, {"studies": []}, {"studies": "x"},
                             {"studies": [None, 5, [], {"id": 3, "target": "x", "coverage": {"skipped": {"__proto__": 1}},
                                                        "counts": {"evidence": "NaN"}, "freshness": None, "kind": "__proto__"}]}])
        text = outs[0]["text"]
        self.assertEqual(outs[0]["label"], "Studies (1)")
        for want in ("S-acme", "mobile app", "acme.apk", "not own: not committed", "42 records", "1 secrets redacted",
                     "evidence stale", "1 of 4 reviewed", "8 of 10 files read", "2 skipped (2 binary)",
                     "stopped by time-limit", "missing: sources/", "The vendor's licence allows analysis.", "2027-01-02"):
            self.assertIn(want, text)
        for o in outs[1:4]:
            self.assertIn("No studies yet", o["text"])
            self.assertEqual(o["label"], "Studies")
        self.assertIn("(no id)", outs[4]["text"])


if __name__ == "__main__":
    unittest.main()
