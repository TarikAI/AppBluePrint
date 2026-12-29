"""W2-D: the desktop lane (study/desktop.py) and the asar reader (study/asar.py), contract 6.6.

Good and hostile archives come from fixtures_archives; the rest is built here. Only this lane is used, so the tests
hold whether the other study lanes exist or not. Every secret-looking value is built from pieces."""
import ast
import itertools
import json
import random
import re
import shutil
import struct
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

import support as S

import fixtures_archives as FA
import fixtures_text as FT
from bp import evidence
from bp.study import asar, desktop, engine, jsscan, safety
from test_study_core import isolated_launcher, leaks, machine_strings, worst_cases

OWN_SOURCES = [S.PACKAGE / "study" / "desktop.py", S.PACKAGE / "study" / "asar.py"]
LANE_FILES = {f"study/{n}.py": (S.PACKAGE / "study" / f"{n}.py").read_text(encoding="utf-8")
              for n in ("desktop", "asar", "jsscan")}
RESOLVERS = {".asar": asar.resolve}
UTF8 = safety.UTF8_NOTE
FIVE_MIB = 5 * 2 ** 20
EMAIL = "planted.person" + "@" + "mail.example.test"


def entry(size=5, offset="0", **more):
    return dict({"size": size, "offset": offset}, **more)


def raw_asar(tree, data=b"hello"):
    return FA._asar_assemble(tree, data)


def package(**fields):
    return json.dumps(dict({"name": "demo", "version": "1.0.0"}, **fields))


def window(preferences):
    return "new BrowserWindow({ webPreferences: { " + preferences + " } });\n"


class Project(unittest.TestCase):
    """A planned project in a folder whose path has spaces and non-ASCII letters; targets lie outside it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bp desk é ü "))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.project("proj")
        self.n = 0

    def project(self, name):
        root = self.tmp / name
        (root / ".blueprint").mkdir(parents=True)
        (root / ".blueprint" / "blueprint.json").write_text(
            json.dumps({"version": 2, "app": {"name": "T"}, "files": []}), encoding="utf-8")
        return root

    def put(self, rel, data):
        p = self.tmp / "in" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p

    def study(self, target, root=None, sid=None, **kw):
        self.n += 1
        root = root or self.root
        record = engine.run_study(root, "desktop", target, study_id=sid or f"S-t{self.n}", own=True, lanes=[desktop],
                                  **kw)
        without_scan(record["coverage"])
        return record, evidence.load(root, record["id"])

    def app(self, files, **kw):
        """(coverage, records) of a study of an app.asar that holds files."""
        self.n += 1
        study, records = self.study(FA.make_asar(self.tmp / "in" / f"a{self.n}" / "app.asar", files, **kw))
        return study["coverage"], records

    def js(self, text, **files):
        return self.app(dict({"package.json": package(), "m.js": text}, **files))

    def stored(self, root=None):
        root = root or self.root
        return "\n".join(p.read_text(encoding="utf-8") for p in sorted((root / ".blueprint").rglob("*"))
                         if p.is_file())


def without_scan(coverage):
    """The coverage without the note that every study with a script, a page or a package.json has."""
    if desktop.SCAN in coverage["notes"]:
        coverage["notes"].remove(desktop.SCAN)
    return coverage


def run_lane(path, limits=None, root=None):
    """The lane alone, with the engine's Target and Emitter and nothing written: (coverage, records, budget)."""
    budget = safety.Budget(limits)
    target = engine.Target(path, budget)
    em = engine.Emitter("S-fuzz", target.name, budget, "tool:desktop@1")
    target.on_skip, target.on_note = em.skip, em.note
    try:
        desktop.run(target, em, {"projectRoot": root})
    except safety.Stop as e:
        em.coverage["stoppedBy"] = e.stoppedBy
    records, coverage = em.finish()
    return without_scan(coverage), records, budget


def keys(records, kind):
    return sorted(r["key"] for r in records if r["kind"] == kind)


def data(records, kind):
    return sorted((r["key"], r["data"]) for r in records if r["kind"] == kind)


def embedded(path):
    return "aws-key" + "@" + path  # in pieces: the private-data scan takes the whole for an e-mail address


def one(records, kind, key=None):
    found = [r for r in records if r["kind"] == kind and key in (None, r["key"])]
    if len(found) != 1:
        raise AssertionError(f"{len(found)} records {kind} {key}")
    return found[0]


# ------------------------------------------------------------------------------------------------ the reader

class ReaderTest(Project):
    def listed(self, blob, budget=None):
        skips = []
        files = list(asar.iter_files(blob, budget or safety.Budget(), lambda *a: skips.append(a)))
        return files, skips

    def test_header_files_and_bytes_from_bytes_and_from_a_path(self):
        files = {"b.js": "bee", "a.js": "a", "lib/deep/c.js": "sea", "z/y.txt": ""}
        path = FA.make_asar(self.tmp / "in" / "app.asar", files, unpacked=["lib/deep/c.js"])
        blob = path.read_bytes()
        for source in (path, blob, bytearray(blob), memoryview(blob)):
            tree, start = asar.read_header(source)
            self.assertEqual((sorted(tree["files"]), start), (["a.js", "b.js", "lib", "z"],
                                                              8 + struct.unpack_from("<I", blob, 4)[0]))
            got = list(asar.iter_files(source, safety.Budget()))
            self.assertEqual([(e[0], e[1], e[3]) for e in got],
                             [("a.js", 1, False), ("b.js", 3, False), ("z/y.txt", 0, False), ("lib/deep/c.js", 3, True)])
            self.assertIsNone(got[-1][2])
            for e in got[:-1]:
                self.assertEqual(asar.read_file(source, e, 10), files[e[0]].encode())
                self.assertEqual(blob[e[2]:e[2] + e[1]], files[e[0]].encode())
            with self.assertRaises(safety.Skip) as caught:
                asar.read_file(source, got[-1], 10)
            self.assertEqual(caught.exception.reason, "unsupported")
        self.assertIsInstance(asar.read_file(bytearray(blob), got[0], 1), bytes)

    def test_read_file_checks_the_cap_and_the_bounds(self):
        blob = raw_asar({"files": {"a": entry()}})
        found = self.listed(blob)[0][0]
        self.assertEqual(asar.read_file(blob, found, 5), b"hello")
        with self.assertRaises(safety.Skip) as caught:
            asar.read_file(blob, found, 4)
        self.assertEqual(caught.exception.reason, "too-large")
        for bad in (("a", 6, found[2], False), ("a", 5, found[2] + 1, False), ("a", 5, -5, False),
                    ("a", -1, found[2], False)):
            with self.assertRaises(ValueError):
                asar.read_file(blob, bad, 100)

    def test_a_damaged_header(self):
        good = raw_asar({"files": {"a": entry()}})
        first, header, payload, length = struct.unpack_from("<4I", good)

        def head(a=first, b=header, c=payload, d=length):
            return struct.pack("<4I", a, b, c, d) + good[16:]
        cases = {"empty": b"", "short": good[:15], "cut": good[:20], "first": head(a=5), "zeros": bytes(64),
                 "json past the header": head(d=header + 1), "header past the end": head(b=len(good) - 7),
                 "json past the end": head(b=2 ** 32 - 1, d=2 ** 32 - 1), "utf-8": good.replace(b'"a"', b'"\xff"'),
                 "no files": raw_asar({}), "files is a list": raw_asar({"files": []}), "a list": raw_asar([]),
                 "bad json": FA._asar_assemble(None, b"", raw=b'{"files":')}
        for name, blob in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    asar.read_header(blob)
                with self.assertRaises(ValueError):
                    asar.resolve(blob, "a", safety.Budget())
        self.assertEqual(asar.read_header(head())[1], 8 + header)
        whole = raw_asar({"files": {}}, b"")  # the data may be empty: it then begins at the end
        self.assertEqual(asar.read_header(whole)[1], len(whole))

    def test_the_limits_are_these(self):
        self.assertEqual((asar.DEPTH, asar.NAME_MAX, asar.PATH_MAX, asar.JSON_VALUES), (64, 255, 1024, 2_000_000))
        self.assertEqual((desktop.NAME_MAX, desktop.DEPENDENCIES_BYTES, desktop.OBJECT_MAX, desktop.SHARE,
                          desktop.FACTS_MAX, desktop._VALUE_MAX), (200, 3000, 2 ** 20, 4, 10_000, 2048))
        self.assertEqual([f[0] for f in asar.iter_files(raw_asar({"files": {"a": 1, "b": entry()}}), safety.Budget())],
                         ["b"])  # without a skip function

    def test_the_header_limits(self):
        blob = raw_asar({"files": {"a": entry()}})
        length = struct.unpack_from("<4I", blob)[3]
        with mock.patch.dict(safety.LIMITS, asarHeader=length):
            asar.read_header(blob)
        with mock.patch.dict(safety.LIMITS, asarHeader=length - 1), self.assertRaises(safety.Skip) as caught:
            asar.read_header(blob)
        self.assertEqual((caught.exception.reason, "size limit" in caught.exception.note), ("too-large", True))
        for tree, count in (({"files": {"a": {"x": [1, 2]}}}, 5), ({"files": {}, "x": [[], []]}, 7)):
            blob = raw_asar(tree)
            with mock.patch.object(asar, "JSON_VALUES", count):
                asar.read_header(blob)
            with mock.patch.object(asar, "JSON_VALUES", count - 1), self.assertRaises(safety.Skip) as caught:
                asar.read_header(blob)
            self.assertEqual(caught.exception.reason, "limit")

    def test_entries_that_do_not_fit(self):
        good = {"plain": entry(), "zero": entry(0, "5"), "exec": entry(executable=True), "flag": entry(unpacked=False),
                "digits": entry(1, "0" * 19 + "4"), "beside": {"size": 9, "unpacked": True}}
        bad = {"none": None, "list": [], "text": "x", "no-size": {"offset": "0"}, "size-true": entry(True),
               "size-float": entry(1.0), "size-text": entry("5"), "negative": entry(-1), "no-offset": {"size": 1},
               "offset-number": entry(1, 0), "offset-negative": entry(1, "-1"), "offset-hex": entry(1, "0x1"),
               "offset-empty": entry(1, ""), "offset-digits": entry(1, "\u0661"), "offset-long": entry(1, "0" * 21),
               "offset-super": entry(1, "\u00b2"), "past": entry(6), "past-offset": entry(1, "5"),
               "unpacked-text": entry(unpacked="yes"), "unpacked-size": {"size": -1, "unpacked": True},
               "files-list": {"files": []}, "huge": entry(10 ** 30)}
        blob = raw_asar({"files": dict(good, **bad)})
        files, skips = self.listed(blob)
        self.assertEqual({f[0] for f in files}, set(good))
        self.assertEqual({(p, r) for p, r, _ in skips}, {(n, "malformed") for n in bad})
        for name in bad:
            with self.subTest(name=name), self.assertRaises((ValueError, safety.Skip)):
                asar.resolve(blob, name, safety.Budget())
        for name in ("past", "offset-hex", "size-true", "none"):
            with self.assertRaises(ValueError):
                asar.resolve(blob, name, safety.Budget())

    def test_names(self):
        bad = ["..", ".", "", "a/b", "/a", "a\\b", "a\0b", "a\nb", "a\x1fb", "a\x7fb", "a\x85b", "a\u2028b", "a\u2029b",
               "\ud800", "a\udfffb", "C:", "c:x"]
        good = ["...", "a..b", "[...slug].js", "..a", "cc:x", "1:x", "é.js", " a", "a!", "CON"]
        blob = raw_asar({"files": {n: entry() for n in good + bad}})
        files, skips = self.listed(blob)
        self.assertEqual({f[0] for f in files}, set(good))
        self.assertEqual([(p, r) for p, r, _ in skips], [(".", "unsafe-path")] * len(bad))
        for name in bad:
            if "/" not in name:
                with self.subTest(name=name), self.assertRaises(safety.Skip) as caught:
                    asar.resolve(blob, name, safety.Budget())
                self.assertEqual(caught.exception.reason, "unsafe-path")

    def test_long_names_and_paths(self):
        n255, n256 = "n" * 255, "m" * 256
        blob = raw_asar({"files": {n255: entry(), n256: entry()}})
        files, skips = self.listed(blob)
        self.assertEqual(([f[0] for f in files], skips), ([n255], [(".", "limit", asar.TOO_LONG)]))
        tree = {"files": {"f" * 4: entry(), "g" * 5: entry()}}
        for letter in "abcd":
            tree = {"files": {letter * 254: tree}}
        files, skips = self.listed(raw_asar(tree))
        self.assertEqual(([len(f[0]) for f in files], [s[1] for s in skips]), ([1024], ["limit"]))

    def test_links_folders_and_depth(self):
        blob = raw_asar({"files": {"l": {"link": "../x"}, "both": {"link": "x", "files": {"in": entry()}},
                                   "bang!": {"files": {"in": entry()}}, "d": {"files": {"in": entry()}}}})
        files, skips = self.listed(blob)
        self.assertEqual([f[0] for f in files], ["d/in"])
        self.assertEqual(skips, [("bang!", "unsupported", asar.BANG), ("both", "symlink", None), ("l", "symlink", None)])
        tree = {"files": {"f": entry()}}
        for _ in range(64):
            tree = {"files": {"d": tree}}
        files, skips = self.listed(raw_asar(tree))
        self.assertEqual((files, [(s[1], s[2]) for s in skips]), ([], [("depth", safety.deeper_note(64))]))
        files, skips = self.listed(raw_asar(tree["files"]["d"]))
        self.assertEqual(([f[0].count("/") for f in files], skips), ([63], []))
        with self.assertRaises(RecursionError):
            asar.read_header(FA._asar_assemble(None, b"", raw=b'{"files":' + b"[" * 100000 + b"]" * 100000 + b"}"))

    def test_the_entry_limit_and_the_order(self):
        blob = raw_asar({"files": {"d": {"files": {f"f{i}": entry() for i in range(5)}}, "z": entry(), "y": 1}})
        for limit, want, over in ((3, ["z"], True), (5, ["z", "d/f0", "d/f1"], True),
                                  (8, ["z"] + [f"d/f{i}" for i in range(5)], False)):
            files, skips = self.listed(blob, safety.Budget({"archiveEntries": limit}))
            self.assertEqual([f[0] for f in files], want)
            self.assertEqual([s for s in skips if s[1] == "limit"],
                             [(".", "limit", asar.TOO_MANY.format(limit))] if over else [])

    def test_the_time_is_checked_while_listing(self):
        blob = raw_asar({"files": {f"f{i}": entry() for i in range(1024)}})
        calls = []
        real = safety.Budget.check_time
        with mock.patch.object(safety.Budget, "check_time", lambda self: calls.append(1) or real(self)):
            list(asar.iter_files(blob, safety.Budget()))
        self.assertGreaterEqual(len(calls), 6)
        late = safety.Budget(clock=iter([0] + [9999] * 9).__next__)
        with self.assertRaises(safety.Stop):
            next(asar.iter_files(blob, late))
        with self.assertRaises(safety.Stop):
            asar.resolve(blob, "f1", safety.Budget(clock=iter([0] + [9999] * 9).__next__))

    def test_resolve(self):
        blob, _ = FA.asar_bytes({"a/b.js": "bee", "c.js": "sea", "u.js": "you"}, {"u.js"}, {"l": "c.js"})
        budget = safety.Budget()
        self.assertEqual(asar.resolve(blob, "a/b.js", budget), b"bee")
        self.assertEqual(asar.resolve(bytearray(blob), "c.js", budget), b"sea")
        for name, reason in (("a/x.js", safety.MISSING), ("x/b.js", safety.MISSING), ("c.js/x", safety.MISSING),
                             ("a", "unsupported"), ("l", "symlink"), ("l/x", "symlink"), ("u.js", "unsupported"),
                             ("../c.js", "unsafe-path"), ("a//b.js", "unsafe-path")):
            with self.subTest(name=name), self.assertRaises(safety.Skip) as caught:
                asar.resolve(blob, name, budget)
            self.assertEqual(caught.exception.reason, reason)
        with self.assertRaises(safety.Skip) as caught:
            asar.resolve(blob, "c.js", safety.Budget({"memberBytes": 2}))
        self.assertEqual(caught.exception.reason, "too-large")

    def test_resolve_reads_a_header_once_and_never_an_old_one(self):
        one_, two = raw_asar({"files": {"a": entry()}}), raw_asar({"files": {"a": entry(4)}})
        with mock.patch.object(asar.json, "loads", wraps=json.loads) as loads:
            asar._LAST[:] = [None, None]
            for _ in range(5):
                self.assertEqual(asar.resolve(one_, "a", safety.Budget()), b"hello")
            self.assertEqual(loads.call_count, 1)
            self.assertEqual(asar.resolve(two, "a", safety.Budget()), b"hell")
            self.assertEqual(asar.resolve(one_[:-5] + b"HELLO", "a", safety.Budget()), b"HELLO")
        with self.assertRaises(ValueError):  # the same header over less data
            asar.resolve(one_[:-1], "a", safety.Budget())


# ------------------------------------------------------------------------------------------------ the lane

FACTS = {
    "desktop.exposed-api": {"api.closeTicket": {}, "api.listTickets": {}},
    "desktop.protocol": {"snagdesk": {}},
    "desktop.setting": {"contextIsolation": {"value": "false"}, "nodeIntegration": {"value": "true"},
                        "webSecurity": {"value": "false"}},
    "desktop.package": {"snagdesk-desktop@3.4.5": {"main": "main.js", "dependencies": ["electron-updater", "ws"]}},
    "web.api-call": {"ANY /v1/tickets": {"host": "api.example.test"}},
}
IPC = [("app:ready", "main", "send"), ("tickets:close", "main", "on"), ("tickets:close", "preload", "send"),
       ("tickets:list", "main", "handle"), ("tickets:list", "preload", "invoke")]


class FixtureTest(Project):
    def assertFacts(self, records, prefix):
        for kind, want in FACTS.items():
            self.assertEqual(data(records, kind), sorted(want.items()), kind)
        self.assertEqual(sorted((r["key"], r["data"]["side"], r["data"]["style"]) for r in records
                                if r["kind"] == "desktop.ipc"), IPC)
        self.assertEqual(data(records, "desktop.process"), sorted(
            (role + ":" + prefix + path, {}) for role, path in (
                ("main", "main.js"), ("preload", "preload.js"), ("renderer", "renderer/index.html"),
                ("renderer", "renderer/renderer.js"))))
        self.assertEqual(sorted((r["key"], r["source"]["path"]) for r in records if r["kind"] == "desktop.updater"),
                         [("autoUpdater", prefix + "main.js"), ("electron-updater", prefix + "main.js"),
                          ("electron-updater", prefix + "package.json")])
        self.assertEqual({r["kind"] for r in records} - set(FACTS),
                         {"desktop.ipc", "desktop.process", "desktop.updater"})
        for r in records:
            self.assertIn(r["kind"], desktop.KINDS)
            side = [desktop.SIDE_NAMED] if r["data"].get("side") == "preload" else []
            self.assertEqual((r["coverage"], r["limitations"], r["basis"], r["by"].split("@")[0]),
                             ("complete", side, "observed", "tool:desktop"))

    def test_an_archive_and_the_three_folder_layouts(self):
        archive = FA.make_asar(self.tmp / "in/one/app.asar", FA.ELECTRON_FILES)
        packed = self.tmp / "in/packed"
        FA.make_asar(packed / "resources/app.asar", FA.ELECTRON_FILES)
        for rel, text in FA.ELECTRON_FILES.items():
            self.put("plain/resources/app/" + rel, text)
        FA.make_asar(self.tmp / "in/bundle/Demo.app/Contents/Resources/app.asar", FA.ELECTRON_FILES)
        for target, prefix in ((archive, ""), (packed, "resources/app.asar!/"),
                               (self.tmp / "in/plain", "resources/app/"),
                               (self.tmp / "in/bundle", "Demo.app/Contents/Resources/app.asar!/"),
                               (self.tmp / "in/bundle/Demo.app", "Contents/Resources/app.asar!/")):
            with self.subTest(prefix=prefix):
                self.assertTrue(desktop.detect(target))
                study, records = self.study(target)
                self.assertFacts(records, prefix)
                cov = study["coverage"]
                self.assertEqual((cov["skipped"], cov["notes"], cov["missing"]), ({}, [], []))
                members = 5 + (prefix != "resources/app/")  # and the archive
                self.assertEqual((cov["filesSeen"], cov["filesScanned"]), (members, members))
                states = evidence.freshness_all(self.root, study, records, target, RESOLVERS)
                self.assertEqual(set(states.values()), {"fresh"})

    def test_lines_excerpts_and_digests(self):
        _, records = self.app(FA.ELECTRON_FILES)
        want = {("desktop.ipc", "app:ready"): (8, 'webContents.send("app:ready"'),
                ("desktop.protocol", "snagdesk"): (3, 'setAsDefaultProtocolClient("snagdesk"'),
                ("desktop.setting", "webSecurity"): (6, "webSecurity: false"),
                ("desktop.updater", "autoUpdater"): (12, "autoUpdater.setFeedURL("),
                ("desktop.process", "preload:preload.js"): (5, 'preload "/preload.js" nodeIntegration: true'),
                ("desktop.process", "main:main.js"): (None, "main.js"),
                ("desktop.process", "renderer:renderer/renderer.js"): (1, '<script src="renderer.js'),
                ("desktop.exposed-api", "api.listTickets"): (3, 'listTickets ipcRenderer.invoke("tickets:list"')}
        for (kind, key), (line, excerpt) in want.items():
            r = one(records, kind, key)
            self.assertEqual((r["source"]["line"], r["source"]["excerpt"]), (line, excerpt))
        self.assertEqual([r["source"]["excerpt"] for r in records if r["key"] == "electron-updater"
                          and r["source"]["path"] == "main.js"], ['require("electron-updater"'])
        for r in records:
            text = FA.ELECTRON_FILES[r["source"]["path"]]
            self.assertEqual(r["source"]["digest"], evidence.sha256_bytes(text.encode()))
            self.assertIsNone(r["source"]["offset"])
        self.assertEqual({r["source"]["path"] for r in records if r["kind"] == "desktop.process"},
                         {"package.json", "main.js", "renderer/index.html"})

    def test_unpacked_files(self):
        path = FA.make_asar(self.tmp / "in/app/resources/app.asar", FA.ELECTRON_FILES,
                            unpacked=["renderer/renderer.js", "preload.js"])
        study, records = self.study(path)
        cov = study["coverage"]
        self.assertEqual((cov["skipped"], cov["notes"]), ({"unsupported": 2}, [desktop.UNPACKED]))
        self.assertEqual((cov["filesSeen"], cov["filesScanned"]), (6, 4))
        self.assertNotIn("desktop.exposed-api", {r["kind"] for r in records})
        self.assertEqual(one(records, "desktop.process", "preload:preload.js")["limitations"], [])
        study, records = self.study(self.tmp / "in/app")
        cov = study["coverage"]
        self.assertEqual((cov["skipped"], cov["notes"]), ({}, []))
        beside = "resources/app.asar.unpacked/"
        self.assertEqual(one(records, "desktop.exposed-api", "api.listTickets")["source"]["path"], beside + "preload.js")
        one(records, "desktop.process", f"preload:{beside}preload.js")
        self.assertEqual({r["data"]["side"] for r in records if r["source"]["path"] == beside + "preload.js"
                          and r["kind"] == "desktop.ipc"}, {"preload"})
        self.assertEqual(one(records, "web.api-call")["source"]["path"], beside + "renderer/renderer.js")
        (self.tmp / "in/app" / beside / "preload.js").unlink()
        states = evidence.freshness_all(self.root, study, records, self.tmp / "in/app", RESOLVERS)
        gone = {r["id"] for r in records if r["source"]["path"] == beside + "preload.js"}
        self.assertEqual({i for i, s in states.items() if s == "missing"}, gone)
        study, _ = self.study(self.tmp / "in/app")
        self.assertEqual((study["coverage"]["skipped"], study["coverage"]["notes"]), ({"error": 1}, [desktop.NOT_THERE]))

    def test_an_unpacked_folder_that_is_a_link(self):
        path = self.tmp / "in/esc/resources/app.asar"
        try:
            FA.make_asar_hostile(path, "unpacked-escape")
        except FA.SymlinkUnavailable as e:
            self.skipTest(str(e))
        (self.tmp / "in/esc/resources/app.asar.outside/leak.js").write_text('ipcMain.on("leak")', encoding="utf-8")
        study, records = self.study(self.tmp / "in/esc")
        self.assertEqual(records, [])
        self.assertEqual(study["coverage"]["skipped"], {"error": 1, "symlink": 1})

    def test_a_page_in_the_archive_and_beside_it(self):
        self.put("pg/resources/app.asar", raw_asar({"files": {"p.html": entry()}}))
        self.put("pg/resources/app.asar.unpacked/p.html", "")
        self.assertEqual(keys(run_lane(self.tmp / "in/pg")[1], "desktop.process"),
                         ["renderer:resources/app.asar!/p.html", "renderer:resources/app.asar.unpacked/p.html"])

    def test_the_archive_and_the_folder_beside_it_both_hold_a_file(self):
        self.put("two/resources/app.asar", raw_asar(
            {"files": {"x.js": entry(18), "d": {"files": {"z.js": entry(1, "17")}}}}, b'ipcMain.on("in");  '))
        self.put("two/resources/app.asar.unpacked/x.js", 'ipcMain.on("beside")')
        self.put("two/resources/app.asar.unpacked/d/z.js", window("preload: 'q.js'"))
        self.put("two/resources/app.asar.unpacked/p.html", "<script>ipcMain.on('page')</script>")
        self.put("two/resources/app/y.js", 'ipcMain.on("folder")')
        _, records = self.study(self.tmp / "in/two")
        self.assertEqual(keys(records, "desktop.process")[0], "preload:resources/app.asar!/d/q.js")
        self.assertEqual({r["key"]: r["source"]["path"] for r in records if r["kind"] == "desktop.ipc"},
                         {"in": "resources/app.asar!/x.js", "beside": "resources/app.asar.unpacked/x.js",
                          "page": "resources/app.asar.unpacked/p.html", "folder": "resources/app/y.js"})

    def test_an_archive_that_cannot_be_read_leaves_what_lies_beside_it(self):
        self.put("bad/resources/app.asar", b"junk" * 9)
        self.put("bad/resources/app.asar.unpacked/x.js", 'ipcMain.on("beside")')
        study, records = self.study(self.tmp / "in/bad")
        self.assertEqual(keys(records, "desktop.ipc"), ["beside"])
        self.assertEqual((study["coverage"]["skipped"], study["coverage"]["missing"]), ({"malformed": 1}, []))
        self.put("alone/resources/app.asar.unpacked/x.js", 'ipcMain.on("beside")')
        study, records = self.study(self.put("alone/resources/app/package.json", package()).parents[2])
        self.assertEqual((keys(records, "desktop.ipc"), study["coverage"]["missing"]), (["beside"], []))

    def test_every_hostile_archive(self):
        want = {"traversal": "unsafe-path", "separator": "unsafe-path", "slash": "unsafe-path", "nul-name": "unsafe-path",
                "offset-oob": "malformed", "size-oob": "malformed", "json-too-long": "malformed",
                "offset-negative": "malformed", "offset-hex": "malformed", "too-deep": "depth", "link-outside": "symlink",
                "bad-json": "malformed"}
        for kind, reason in want.items():
            with self.subTest(kind=kind):
                study, records = self.study(FA.make_asar_hostile(self.tmp / "in" / kind / "app.asar", kind))
                self.assertEqual((records, study["coverage"]["skipped"]), ([], {reason: 1}))
        for name, blob, reason in (("empty", b"", "malformed"), ("binary", bytes(range(256)) * 9, "malformed"),
                                   ("deep", FA._asar_assemble(None, b"", raw=b"[" * 100000), "depth")):
            with self.subTest(name=name):
                study, records = self.study(self.put(name + ".asar", blob))
                cov = study["coverage"]
                self.assertEqual((records, cov["skipped"], cov["missing"]), ([], {reason: 1}, []))
                self.assertEqual(cov["notes"], [desktop.WHY[reason]])

    def test_an_archive_cut_at_every_place(self):
        blob = FA.asar_bytes(FA.ELECTRON_FILES)[0]
        start = asar.read_header(blob)[1]
        for n in list(range(0, start, 97)) + [start - 1]:
            cov, records, _ = run_lane(self.put("cut.asar", blob[:n]))
            self.assertEqual((records, cov["skipped"]), ([], {"malformed": 1}), n)
        cov, records, _ = run_lane(self.put("cut.asar", blob[:-10]))
        self.assertEqual(cov["skipped"], {"malformed": 1})
        self.assertIn("desktop.package", {r["kind"] for r in records})

    def test_a_large_archive(self):
        path = FA.make_asar(self.tmp / "in/app.asar", {"package.json": package()})
        size = path.stat().st_size
        cov, records, _ = run_lane(path, {"totalBytes": size})
        self.assertEqual((cov["skipped"], len(records)), ({}, 1))
        cov, records, _ = run_lane(path, {"totalBytes": size - 1})
        self.assertEqual(records, [])
        self.assertTrue(cov["skipped"] == {"too-large": 1} or cov["stoppedBy"] == "byte-limit")

    def test_an_archive_past_a_limit_is_not_said_to_lack_anything(self):
        path = FA.make_asar(self.tmp / "in/app.asar", {"m.js": ""})
        self.assertEqual(run_lane(path)[0]["missing"], ["package.json"])
        with mock.patch.object(asar, "JSON_VALUES", 1):
            cov, _, _ = run_lane(path)
        self.assertEqual((cov["skipped"], cov["missing"]), ({"limit": 1}, []))

    def test_the_folders_that_are_no_app(self):
        self.put("deep/a/b/c/resources/app.asar", b"")
        self.put("deep/readme.txt", b"")
        self.put("deep/more.txt", b"")
        self.assertFalse(desktop.detect(self.tmp / "in/deep"))
        cov, records, _ = run_lane(self.tmp / "in/deep")
        self.assertEqual((records, cov["missing"]), ([], ["resources/app.asar or resources/app/"]))
        self.assertEqual(cov["notes"], [desktop.DEEPER.format(1)])
        self.put("own/resources/app.asar.unpacked/x.js", b"")
        self.put("own/resources/other/app/x.js", b"")
        self.assertFalse(desktop.detect(self.tmp / "in/own"))
        self.assertEqual(run_lane(self.tmp / "in/own")[0]["missing"], ["resources/app.asar or resources/app/"])
        self.put("file/resources/app", b"")  # a file named app, a folder named app.asar
        self.put("file/resources/app.asar/x", b"")
        self.assertFalse(desktop.detect(self.tmp / "in/file"))
        cov, records, _ = run_lane(self.tmp / "in/file")
        self.assertEqual((records, cov["skipped"], cov["missing"]), ([], {}, ["resources/app.asar or resources/app/"]))
        self.assertTrue(desktop.detect(self.put("X.ASAR", b"")))
        self.assertFalse(desktop.detect(self.put("x.asar.txt", b"")))
        self.put("inner/a/Contents/resources/app/x", b"")
        self.assertTrue(desktop.detect(self.tmp / "in/inner"))
        self.assertTrue(desktop.detect(self.tmp / "in/inner/a"))
        self.assertFalse(desktop.detect(self.tmp / "in"))
        self.assertFalse(desktop.detect(self.tmp / "in/none"))
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError):
            self.assertFalse(desktop.detect(self.tmp / "in/inner"))

    def test_detect_follows_no_link(self):
        real = self.put("real/x/resources/app/package.json", package()).parents[3]
        for rel, target in (("l1/x", real / "x"), ("l2/resources", real / "x/resources")):
            link = self.tmp / "in" / rel
            link.parent.mkdir(parents=True)
            if not FA._link(link, target, True):
                self.skipTest("no links here")
            self.assertFalse(desktop.detect(link.parent))
        self.assertTrue(desktop.detect(real))

    def test_places_at_each_depth_in_any_letter_case(self):
        for i, base in enumerate(("RESOURCES/APP/", "x/Resources/App/", "x/y/resources/app/")):
            self.put(f"case{i}/{base}m.js", 'ipcMain.on("x")')
            _, records, _ = run_lane(self.tmp / f"in/case{i}")
            self.assertEqual([r["source"]["path"] for r in records], [base + "m.js"])
        FA.make_asar(self.tmp / "in/up/Resources/App.asar", {"m.js": 'ipcMain.on("x")', "u.js": 'ipcMain.on("u")'},
                     unpacked=["u.js"])
        cov, records, _ = run_lane(self.tmp / "in/up")
        self.assertEqual((keys(records, "desktop.ipc"), cov["skipped"]), (["u", "x"], {}))

    def test_the_file_limit_studies_what_was_listed(self):
        for i in range(9):
            self.put(f"many/resources/app/m{i}.js", f'ipcMain.on("c{i}")')
        self.assertEqual(run_lane(self.tmp / "in/many")[0]["missing"], ["resources/app/package.json"])
        cov, records, _ = run_lane(self.tmp / "in/many", {"files": 4})
        self.assertEqual((keys(records, "desktop.ipc"), cov["stoppedBy"]), (["c0", "c1", "c2", "c3"], "file-limit"))
        self.assertEqual(cov["missing"], [])  # not all was listed: nothing is said to be missing
        for i in range(3):
            self.put(f"later/a{i}", "")
        self.assertEqual(run_lane(self.tmp / "in/later", {"files": 2})[0]["missing"], [])
        self.assertEqual(len(run_lane(self.tmp / "in/later")[0]["missing"]), 1)
        blob = FA.asar_bytes({f"m{i}.js": f'ipcMain.on("c{i}")' for i in range(9)})[0]
        cov, records, _ = run_lane(self.put("many.asar", blob), {"files": 4})
        self.assertEqual((keys(records, "desktop.ipc"), cov["stoppedBy"]), (["c0", "c1", "c2"], "file-limit"))
        blob = FA.asar_bytes({f"m{i}.txt": "" for i in range(9)}, {f"m{i}.txt" for i in range(9)})[0]
        cov, _, budget = run_lane(self.put("side.asar", blob), {"files": 4})
        self.assertEqual((budget.files_seen, cov["stoppedBy"]), (4, "file-limit"))

    def test_fresh_stale_missing_and_damaged(self):
        def build(files):
            FA.make_asar(self.tmp / "in/s/resources/app.asar", files)
        build(FA.ELECTRON_FILES)
        target = self.tmp / "in/s"
        study, records = self.study(target)

        def states():
            out = {}
            for r in records:
                out.setdefault(r["source"]["path"].split("!/")[1], set()).add(
                    evidence.freshness_all(self.root, study, records, target, RESOLVERS)[r["id"]])
            return out
        names = {r["source"]["path"].split("!/")[1] for r in records}
        self.assertEqual(states(), {n: {"fresh"} for n in names})
        files = dict(FA.ELECTRON_FILES, **{"main.js": "changed", "added.js": "x"})
        del files["preload.js"]
        build(files)
        self.assertEqual(states(), dict({n: {"fresh"} for n in names}, **{"main.js": {"stale"},
                                                                          "preload.js": {"missing"}}))
        (target / "resources/app.asar").write_bytes(b"damaged archive, not an asar")
        self.assertEqual(states(), {n: {"stale"} for n in names})


class PackageTest(Project):
    def pack(self, doc, **files):
        text = doc if isinstance(doc, (str, bytes)) else json.dumps(doc)
        return self.app(dict({"package.json": text}, **files))

    def test_the_record_of_odd_documents(self):
        cases = [({"name": "a"}, "a", {"main": None, "dependencies": []}, [desktop.NO_VERSION]),
                 ({"name": "a", "version": "2", "main": "x.js", "dependencies": {"z": 1, "@s/b": "1"}}, "a@2",
                  {"main": "x.js", "dependencies": ["@s/b", "z"]}, []),
                 ({"name": "a", "version": 2, "main": 3, "dependencies": ["x"]}, "a",
                  {"main": None, "dependencies": []}, [desktop.NO_VERSION])]
        for doc, key, want, limits in cases:
            _, records = self.pack(doc)
            r = one(records, "desktop.package")
            self.assertEqual((r["key"], r["data"], r["limitations"], r["coverage"]), (key, want, limits, "complete"))
        for doc in ({}, {"name": ""}, {"name": 1}, {"name": " "}, {"name": "x" * 201}, {"name": "a\nb"},
                    {"name": "/opt/x"}, {"name": "a.b" + "@" + "mail.example.test"}):
            cov, records = self.pack(doc)
            self.assertEqual(records, [], doc)
            self.assertTrue(any("no usable name" in n for n in cov["notes"]))
        self.assertEqual(keys(self.pack({"name": "x" * 200})[1], "desktop.package"), ["x" * 200])

    def test_empty_fields_are_not_counted(self):
        cov, records = self.pack({"name": "a", "version": "", "main": ""})
        self.assertEqual((cov["notes"], one(records, "desktop.package")["data"]["main"]), ([], None))

    def test_an_app_below_a_folder_named_like_a_secret(self):
        k = FT.SECRETS["aws-key"]
        self.put(f"sec/{k}/resources/app/package.json", package(main="main.js"))
        self.put(f"sec/{k}/resources/app/main.js", window("preload: 'main.js'"))
        self.put(f"sec/{k}/resources/app/p.html", "")
        study, records = self.study(self.tmp / "in/sec")
        self.assertEqual((keys(records, "desktop.process"), keys(records, "desktop.package")), ([], ["demo@1.0.0"]))
        self.assertIn(desktop.LEFT["secret"].format(3), study["coverage"]["notes"])
        self.assertNotIn(k, self.stored())

    def test_documents_that_are_none(self):
        for text, reason in (("", "malformed"), ("[]", "malformed"), ("{", "malformed"), (b"\x00\x01", "binary"),
                             ("[" * 100000, "depth"), ("9" * 5000, "malformed"), (b"\xff" * 9, "malformed")):
            cov, records = self.pack(text, **{"m.js": 'ipcMain.on("x")'})
            self.assertEqual((cov["skipped"], keys(records, "desktop.ipc")), ({reason: 1}, ["x"]))
            self.assertEqual(cov["notes"], [desktop.WHY[reason]])
        cov, records = self.app({"m.js": 'ipcMain.on("x")', "sub/package.json": package()})
        self.assertEqual((cov["missing"], [r["kind"] for r in records]), (["package.json"], ["desktop.ipc"]))
        self.put("p/resources/app/m.js", "")
        self.assertEqual(run_lane(self.tmp / "in/p")[0]["missing"], ["resources/app/package.json"])
        _, records = self.pack('{"name":"a","n":' + "9" * 5000 + ',"f":' + "1" * 5000 + ".5}")
        self.assertEqual(keys(records, "desktop.package"), ["a"])

    def test_replaced_bytes_make_it_partial(self):
        doc = json.dumps({"name": "a", "version": "1", "x": "?", "main": "m.js"}).encode()
        _, records = self.pack(doc.replace(b"?", b"\xff"), **{"m.js": ""})
        for r in records:
            self.assertEqual((r["coverage"], r["limitations"][0]), ("partial", UTF8))
        self.assertEqual(len(records), 2)

    def test_many_dependencies_are_cut(self):
        names = [f"package-{i:04d}" for i in range(600)]
        cov, records = self.pack({"name": "a", "version": "1", "dependencies": dict.fromkeys(names, "1")})
        r = one(records, "desktop.package")
        kept = r["data"]["dependencies"]
        self.assertEqual(kept, names[:len(kept)])
        self.assertEqual(len(kept), 3000 // 15)
        self.assertEqual((r["coverage"], r["limitations"]), ("partial", ["400 more dependency names not kept"]))
        self.assertIn(desktop.LEFT["names"].format(400), cov["notes"])

    def test_main(self):
        cases = [("main.js", "main.js", True), ("./dist/main.js", "dist/main.js", True), ("dist/main", "dist/main.js", True),
                 ("lib", "lib/index.js", True), ("a/../main.js", "main.js", True), ("esm", "esm", False),
                 ("com", "com", False), ("gone.js", "gone.js", False), ("..", None, None), ("../x.js", None, None),
                 ("/abs/x.js", None, None), ("C:/x/main.js", None, None), ("..\\x.js", None, None),
                 ("file:///x.js", None, None), ("dist\\main.js", "dist/main.js", True), ("C:\\x.js", None, None),
                 ("\\\\host\\x.js", None, None), ("data", "data.json", True), ("bin", "bin.node", True),
                 ("both", "both.js", True), ("main.js/", "main.js", True), ("pkg", "pkg/x.js", True),
                 ("pkg2/", "pkg2/sub/index.js", True), ("pkg3", "pkg3/index.js", True), ("pkg4", "pkg4", False),
                 ("pkg5", "pkg5/index.js", True), ("pkg6", "pkg6/index.js", True), ("pkg7", "pkg7/a.json", True)]
        files = dict.fromkeys(("main.js", "dist/main.js", "lib/index.js", "esm.mjs", "com.cjs", "data.json", "bin.node",
                               "both.js", "both/index.js", "pkg/x.js", "pkg/index.js", "pkg2/sub/index.js",
                               "pkg3/index.js", "pkg4/inner/deep.js", "pkg5/index.js", "pkg6/index.js",
                               "pkg7/a.json"), "")
        for folder, text in (("pkg", '{"main": "x.js"}'), ("pkg2", '{"main": ".\\\\sub"}'), ("pkg3", '{"main": "gone"}'),
                             ("pkg4", '{"main": "inner"}'), ("pkg4/inner", '{"main": "deep.js"}'), ("pkg5", '{"main": 1}'),
                             ("pkg6", "[" * 100000), ("pkg7", '{"main": "a"}')):
            files[folder + "/package.json"] = text
        for main, path, there in cases:
            with self.subTest(main=main):
                cov, records = self.pack({"name": "a", "version": "1", "main": main}, **files)
                self.assertEqual(keys(records, "desktop.process"), [f"main:{path}"] if path else [])
                if path:
                    r = one(records, "desktop.process")
                    self.assertEqual((r["limitations"], r["claim"]),
                                     ([] if there else [desktop.NOT_IN_APP], f"The main process runs {path}."))
                    self.assertEqual(one(records, "desktop.package")["data"]["main"], main.replace("\\", "/"))
                else:
                    self.assertTrue(cov["notes"])

    def test_main_is_the_folder_of_the_app(self):
        for main in (".", "./", ".\\"):
            cov, records = self.pack({"name": "a", "version": "1", "main": main}, **{"index.js": ""})
            self.assertEqual((keys(records, "desktop.process"), cov["notes"]), (["main:index.js"], []))
            cov, records = self.pack({"name": "a", "version": "1", "main": main})
            self.assertEqual((keys(records, "desktop.process"), cov["notes"]), ([], [desktop.LEFT["built"].format(1)]))

    def test_the_package_of_a_folder_counts_against_the_bytes_of_the_archive(self):
        shared = json.dumps({"main": "x.js", "pad": " " * 200000}).encode()
        size = len(shared)
        tree = {"files": dict({f"d{i}": {"files": {"package.json": entry(size), "x.js": entry(0)}} for i in range(30)},
                              **{"m.js": entry(2000, str(size))})}
        text = "".join(window(f"preload: 'd{i}'") for i in range(30)).ljust(2000)
        tree["files"]["m.js"]["size"] = len(text)
        _, records, _ = run_lane(self.put("room.asar", raw_asar(tree, shared + text.encode())))
        found = [r for r in records if r["kind"] == "desktop.process"]
        self.assertEqual(len(found), 30)
        self.assertEqual(sum(not r["limitations"] for r in found), desktop.SHARE)

    def test_the_updater_dependency(self):
        _, records = self.pack({"name": "a", "dependencies": {"electron-updater": "1"}})
        r = one(records, "desktop.updater")
        self.assertEqual((r["key"], r["source"]["path"], r["source"]["excerpt"]),
                         ("electron-updater", "package.json", "electron-updater"))
        _, records = self.pack({"name": "a", "dependencies": {"electron-updater-x": "1"},
                                "devDependencies": {"electron-updater": "1"}})
        self.assertEqual(keys(records, "desktop.updater"), [])


class ScriptTest(Project):
    def test_ipc(self):
        text = ("ipcMain.handle('a', f); ipcMain?.on( `b` ,f); ipcRenderer\n.invoke(\"c\"); ipcRenderer.send('d');\n"
                "w.webContents.send('e'); win.webContents?.send('f')\n"
                "ipcMain.send('no1'); ipcRenderer.handle('no2'); ipcRenderer.on('no3'); webContents.on('no4');\n"
                "myipcMain.on('no5'); $ipcMain.on('no6'); ipcMain.on(no7); ipcMain.on(''); ipcMain.once('no8')\n"
                "x.ipcMain.on('g'); ipcMain.on('two words'); ipcMain.on('user:${id}');")
        cov, records = self.js(text)
        self.assertEqual(sorted((r["key"], r["data"]["side"], r["data"]["style"]) for r in records
                                if r["kind"] == "desktop.ipc"),
                         [("a", "main", "handle"), ("b", "main", "on"), ("c", "renderer", "invoke"),
                          ("d", "renderer", "send"), ("e", "main", "send"), ("f", "main", "send"), ("g", "main", "on"),
                          ("two words", "main", "on")])
        self.assertEqual(cov["notes"], [desktop.LEFT["built"].format(1)])
        r = one(records, "desktop.ipc", "c")
        self.assertEqual((r["source"]["line"], r["claim"]), (1, "The renderer side uses the channel c (invoke)."))

    def test_names_built_by_code(self):
        cov, records = self.js("ipcMain.on('user:' + id); ipcMain.on('a' /* x */ + b); ipcMain.on(`job:${a.id}`);\n"
                               "ipcMain.on(`x:${f(1)}`); ipcMain.on(`y:${a}:${b}`); ipcMain.on(`z:${`q`}`);\n"
                               "ipcMain.on('<b>'); ipcMain.on('" + "n" * 201 + "'); ipcMain.on('" + "n" * 200 + "')")
        self.assertEqual(keys(records, "desktop.ipc"), ["job:{id}", "n" * 200, "x:{param}", "y:{a}:{b}"])
        self.assertIn(desktop.LEFT["built"].format(5), cov["notes"])
        self.assertNotIn("f(1)", self.stored())
        self.assertEqual(one(records, "desktop.ipc", "x:{param}")["source"]["excerpt"][:22], "ipcMain.on(`x:${****}`")
        self.assertIn("job:${a.id}", one(records, "desktop.ipc", "job:{id}")["source"]["excerpt"])

    def test_a_literal_that_is_only_part_of_the_argument(self):
        for text, count in (("ipcMain.handle('app:'.concat(id), f)", 1), ("ipcMain.on('a'.replace('a','b'), f)", 1),
                            ("ipcRenderer.send('x' || y)", 1), ("ipcMain.on('a' /* , */ /* ) */ + b)", 1),
                            ("ipcMain.on('a' ? b : c)", 1), ("ipcMain.on('a'", 1), ("ipcMain.on('a'[0])", 1),
                            ("app.setAsDefaultProtocolClient('my'.concat(n))", 1),
                            ("registerSchemesAsPrivileged([{'scheme':'b'+x},{scheme:'c'.concat(y)}])", 2),
                            ("registerSchemesAsPrivileged([{scheme:'b'])", 1),
                            ("contextBridge.exposeInMainWorld('api', {a:1}.b)", 1),
                            ("contextBridge.exposeInMainWorld('api', {a:1} || {b:1})", 1),
                            ("contextBridge.exposeInMainWorld('api'.concat(x), {a:1})", 1)):
            with self.subTest(text=text):
                cov, records = self.js(text)
                self.assertEqual(facts(records), [])
                self.assertIn(desktop.LEFT["built"].format(count), cov["notes"])
        for text, key in (("ipcMain.on('a' /* + b */)", "a"), ("ipcMain.on('a' // + b\n, f)", "a"),
                          ("registerSchemesAsPrivileged([{scheme:'a' /* .b */}])", "a"),
                          ("registerSchemesAsPrivileged([{scheme:'a', b}])", "a"),
                          ("contextBridge.exposeInMainWorld('w', {a:1} /* .b */)", "w.a"),
                          ("contextBridge.exposeInMainWorld('w', {a:1}, 2)", "w.a")):
            with self.subTest(text=text):
                cov, records = self.js(text)
                self.assertEqual(([k for _, k in facts(records)], cov["notes"]), ([key], []))
        cov, _ = self.js("ipcRenderer.on('a' + b); ipcMain.send('a'.b)")  # no channel of a kind the lane records
        self.assertEqual(cov["notes"], [])

    def test_exposed_api(self):
        cases = {
            "{ a: 1, 'b-c': 2, \"d\": 3, e, f() {}, async g() {}, get h() { return 1 }, *i() {}, async *j() {}, }":
                (["a", "b-c", "d", "e", "f", "g", "h", "i", "j"], []),
            "{ async: 1, get: 2, set: x => x, async() {}, 5: 1, $x: 1, _y: 1, é: 1 }":
                (["async", "get", "set", "5", "$x", "_y", "é"], []),
            "{ a: { inner: 1, b: [ { c: 1 } ] }, z: (x, y) => ({ q: 1 }) }": (["a", "z"], []),
            "{ a: '}', b: \"\\\"},x:\", c: `},${ { k: `}` } },d:`, e: /[}/]\\/},x/g, f: 4 / 2 / 1, g: 1 }":
                (["a", "b", "c", "e", "f", "g"], []),
            "{ // no: 1,\n a: 1, /* b: 2, */ c /* } */ : 3 // }\n }": (["a", "c"], []),
            "{ ...rest, [name]: 1, a: 1, 'x\\y': 2, '': 3 }": (["a"], [desktop.LEFT["built"].format(4)]),
            "{ get [x]() {}, a: 1 }": (["a"], [desktop.LEFT["built"].format(1)]),
            "{ r: () => { return /},/ }, a: 1 }": (["r", "a"], []),
            "{ a: `\\`},c: 1`, b: 1 /* , x: 2 */, d: 1 // , y: 1\n , e: 1 }": (["a", "b", "d", "e"], []),
            "{ a: [1,/]/ ], b: /[/},]/, c\u00a0: 1 }": (["a", "b", "c"], []),
            "{ a: x / 2, b: '/', c: 1 }": (["a", "b", "c"], []),
            "{ a: x ? /\n 2 : 1, b: 1 }": (["a", "b"], []),
            "{ }": ([], []),
        }
        for text, (names, notes) in cases.items():
            with self.subTest(text=text):
                cov, records = self.js(f"contextBridge.exposeInMainWorld('w', {text});")
                self.assertEqual(keys(records, "desktop.exposed-api"), sorted("w." + n for n in names))
                self.assertEqual(cov["notes"], notes)
                self.assertEqual({r["coverage"] for r in records}, {"complete"})

    def test_an_object_that_is_not_one_or_has_no_end(self):
        for text in ("api", "makeApi({a: 1})", "", "Object.freeze({a: 1})"):
            cov, records = self.js(f"contextBridge.exposeInMainWorld('w', {text});")
            self.assertEqual((keys(records, "desktop.exposed-api"), cov["notes"]),
                             ([], [desktop.LEFT["object"].format(1)]))
        self.assertEqual(keys(self.js("contextBridge.exposeInMainWorld('w', { a: 1,")[1], "desktop.exposed-api"), ["w.a"])
        for text in ("{ a: 1, b: 2", "{ a: 1, b: `x", "{ a: 1, b: (2 }, c: 3 }", "{ a: 1, b: `", "{ a: 1, b: 2 ]"):
            cov, records = self.js(f"contextBridge.exposeInMainWorld('w', {text}")
            self.assertEqual(keys(records, "desktop.exposed-api"), ["w.a", "w.b"])
            for r in records:
                if r["kind"] == "desktop.exposed-api":
                    self.assertEqual((r["coverage"], r["limitations"]),
                                     ("partial", [desktop.CUT_OBJECT] + [desktop.UNSURE] * ("`" in text)))
            self.assertIn(desktop.LEFT["cut"].format(1), cov["notes"])
        with mock.patch.object(desktop, "OBJECT_MAX", 12):
            cov, records = self.js("contextBridge.exposeInMainWorld('w', { a: 1, b: 2, c: 3 })")
        self.assertEqual(one(records, "desktop.exposed-api", "w.a")["coverage"], "partial")
        self.assertNotIn("w.c", keys(records, "desktop.exposed-api"))

    def test_what_stands_inside_an_exposed_object_is_no_second_one(self):
        _, records = self.js("contextBridge.exposeInMainWorld('w', { a: \"contextBridge.exposeInMainWorld('v', {b: 1})\" });"
                             "contextBridge.exposeInMainWorld('u', { c: 1 }); xcontextBridge.exposeInMainWorld('t', {d: 1})")
        self.assertEqual(keys(records, "desktop.exposed-api"), ["u.c", "w.a"])

    def test_settings(self):
        text = ("a({nodeIntegration: true, contextIsolation:!1, 'sandbox': false, \"webSecurity\" : !1,\n"
                "allowRunningInsecureContent: true})")
        _, records = self.js(text)
        self.assertEqual(data(records, "desktop.setting"),
                         [("allowRunningInsecureContent", {"value": "true"}), ("contextIsolation", {"value": "!1"}),
                          ("nodeIntegration", {"value": "true"}), ("sandbox", {"value": "false"}),
                          ("webSecurity", {"value": "!1"})])
        self.assertEqual(one(records, "desktop.setting", "contextIsolation")["claim"],
                         "A window sets contextIsolation to !1.")
        _, records = self.js("a({nodeIntegration: false, contextIsolation: true, sandbox: !0, webSecurity: true,"
                             "allowRunningInsecureContent: !1}); b({nodeIntegration: true && x, sandbox: falsey,"
                             "xsandbox: false, webSecurity: false || y})")
        self.assertEqual(keys(records, "desktop.setting"), [])
        self.assertEqual(keys(self.js("sandbox: false")[1], "desktop.setting"), ["sandbox"])
        self.assertEqual(keys(self.js("sandbox: false // why\n}")[1], "desktop.setting"), ["sandbox"])

    def test_two_values_on_one_line_are_two_records(self):
        _, records = self.js("sandbox: false, b, sandbox: !1")
        self.assertEqual(sorted(r["source"]["offset"] or 0 for r in records if r["kind"] == "desktop.setting"), [0, 19])
        text = "\ufeffé; a({nodeIntegration: true}); b({nodeIntegration: !0})\nc({nodeIntegration: true})"
        _, records = self.js(text)
        got = sorted((r["data"]["value"], r["source"]["line"], r["source"]["offset"]) for r in records
                     if r["kind"] == "desktop.setting")
        self.assertEqual(got, [("!0", 1, text.encode().index(b"nodeIntegration: !0")), ("true", 1, None)])
        cov, records = self.js(text.encode() + b"\xff")
        self.assertEqual(data(records, "desktop.setting"), [("nodeIntegration", {"value": "true"})])
        self.assertIn(desktop.LEFT["place"].format(1), cov["notes"])
        self.assertEqual({r["coverage"] for r in records if r["source"]["path"] == "m.js"}, {"partial"})

    def test_protocols(self):
        text = ("app.setAsDefaultProtocolClient('one'); app.setAsDefaultProtocolClient(name);\n"
                "protocol.registerSchemesAsPrivileged([{ scheme: 'two', privileges: { a: [1] } }, { 'scheme': \"th+3\" },"
                " { scheme: x }]); other({ scheme: 'not-this' }); app.setAsDefaultProtocolClient('9x');\n"
                "app.setAsDefaultProtocolClient('" + "s" * 64 + "'); app.setAsDefaultProtocolClient('" + "s" * 65 + "');"
                "xregisterSchemesAsPrivileged([{ scheme: 'no' }]); app.setAsDefaultProtocolClient('a b');"
                "app.setAsDefaultProtocolClient('')")
        cov, records = self.js(text)
        self.assertEqual(keys(records, "desktop.protocol"), ["one", "s" * 64, "th+3", "two"])
        self.assertEqual(cov["notes"], [desktop.LEFT["built"].format(3)])
        self.assertEqual(one(records, "desktop.protocol", "th+3")["source"]["line"], 2)
        _, records = self.js("registerSchemesAsPrivileged([{ x: 'canary', scheme: 'two' }])")
        self.assertEqual(one(records, "desktop.protocol")["source"]["excerpt"], "scheme: 'two'")
        _, records = self.js("registerSchemesAsPrivileged([\n{ x: 1,\nscheme: 'three' }])")
        self.assertEqual(one(records, "desktop.protocol")["source"]["line"], 3)
        _, records = self.js("registerSchemesAsPrivileged([{ scheme: 'a' }, { scheme: 'b' }]);"
                             "registerSchemesAsPrivileged([{ scheme: 'c' }]); contextBridge.exposeInMainWorld('w', { x: 1 })")
        self.assertEqual(keys(records, "desktop.protocol"), ["a", "b", "c"])
        cov, records = self.js("protocol.registerSchemesAsPrivileged([{ scheme: 'two' }, { a: 1")
        self.assertEqual((keys(records, "desktop.protocol"), cov["notes"]), (["two"], [desktop.LEFT["cut"].format(1)]))

    def test_a_fact_at_the_first_character(self):
        for text, kind in (("autoUpdater.setFeedURL(x", "updater"), ("from 'electron-updater';x", "updater"),
                           ("sandbox: false,x", "setting"), ("ipcMain.on('x')x", "ipc"),
                           ("registerSchemesAsPrivileged([{ scheme: 'a' }])x", "protocol"),
                           ("webPreferences: { preload: 'p.js' }x", "process")):
            self.assertEqual(len(keys(self.js(text, **{"p.js": ""})[1], "desktop." + kind)), 1, text)

    def test_updaters(self):
        for text in ("import { autoUpdater } from 'electron-updater'", "require(\"electron-updater\")",
                     "import('electron-updater')", "import 'electron-updater'", "from 'electron-updater/out/x'"):
            self.assertEqual(keys(self.js(text)[1], "desktop.updater"), ["electron-updater"], text)
        for text in ("'electron-updater'", "myrequire('electron-updater')", "from 'electron-updater-x'",
                     "xautoUpdater.setFeedURL(1)", "autoUpdater.feed()"):
            self.assertEqual(keys(self.js(text)[1], "desktop.updater"), [], text)
        self.assertEqual(keys(self.js("autoUpdater .setFeedURL ({})")[1], "desktop.updater"), ["autoUpdater"])

    def test_preload_scripts(self):
        files = {"src/pre.js": "", "pre.js": "", "dist/pre.js": "", "a/index.js": ""}
        cases = [("path.join(__dirname, 'pre.js')", ["src/pre.js"]), ("'pre.js'", ["src/pre.js"]),
                 ("path.join(__dirname, '..', 'dist', 'pre.js')", ["dist/pre.js"]),
                 ("`${__dirname}/../pre.js`", ["pre.js"]), ("__dirname + '/pre.js'", ["src/pre.js"]),
                 ("join(app.getAppPath(), 'dist/pre.js')", ["dist/pre.js"]),
                 ("dev ? 'dist/pre.js' : path.join(__dirname, 'pre.js')", ["dist/pre.js", "src/pre.js"]),
                 ("path.join(__dirname, 'gone.js')", ["src/gone.js"]), ("require('path').join(__dirname, 'pre.js')",
                                                                       ["src/pre.js"]),
                 ("path.join(__dirname, '../a')", ["a/index.js"]), ("path.join(__dirname, '../a/../pre')", ["pre.js"]),
                 ("path.resolve(/* here */ __dirname, './pre.js', )", ["src/pre.js"]), ("(0, p.join)(__dirname, 'pre.js')",
                                                                                      ["src/pre.js"]),
                 ("e.app.getAppPath() + '/pre.js'", None), ("e.join(r.app.getAppPath(), 'pre.js')", ["pre.js"]),
                 ("__dirname + /* x */ '/../pre.js'", ["pre.js"]), ("(dev ? ('pre.js') : (__dirname + '/../pre.js'))",
                                                                 ["pre.js", "src/pre.js"]),
                 ("join('dist', 'pre.js')", ["dist/pre.js"]), ("join('pre.js')", ["src/pre.js"]),
                 ("require.resolve('../dist/pre')", ["dist/pre.js"]), ("a ? 'pre.js' : b ? '../pre.js' : 'dist/pre.js'",
                                                                       ["dist/pre.js", "pre.js", "src/pre.js"]),
                 ("a ? b ? 'pre.js' : '../pre.js' : 'dist/pre.js'", ["dist/pre.js", "pre.js", "src/pre.js"]),
                 ("a?.b ? 'pre.js' : __dirname + '/../pre.js'", ["pre.js", "src/pre.js"]),
                 ("a?.5:'pre.js'", ["src/pre.js"], 1), ("f(a ? 1 : 2, '?') ? 'pre.js' : '../pre.js'", ["pre.js", "src/pre.js"]),
                 # what code builds: counted, no record
                 ("(1, p.join)(__dirname, 'pre.js')", [], 1), ("(p.join)(__dirname, 'pre.js')", [], 1),
                 ("PRELOAD_ENTRY", [], 1), ("path.join(x, `${y}.js`)", [], 1), ("path.join(__dirname, x, 'pre.js')", [], 1),
                 ("path.join(__dirname, 'preload-' + mode + '.js')", [], 1), ("path.join(__dirname, 'pre' + '.js')", [], 1),
                 ("getPath('userData')", [], 1), ("cfg.get('theme') && path.join(__dirname, 'pre.js')", [], 1),
                 ("path.join(process.resourcesPath, 'pre.js')", [], 1), ("__dirname + 'pre.js'", [], 1),
                 ("__dirname + '/pre' + '.js'", [], 1), ("`${__dirname}/${x}.js`", [], 1), ("`${__dirname}pre.js`", [], 1),
                 ("`x${__dirname}/pre.js`", [], 1), ("path.join(`${__dirname}`, 'pre.js')", [], 1), ("__dirname", [], 1),
                 ("path.join(__dirname)", [], 1), ("path.join('x', __dirname, 'pre.js')", [], 1), ("join()", [], 1),
                 ("path.join(__dirname, 'pre.js').replace('a', 'b')", [], 1), ("'pre.js'.replace('a', 'b')", [], 1),
                 ("['pre.js'].join('gone')", [], 1), ("parts.join('-')", [], 1), ("path.join(__dirname, 'pre.js')[0]", [], 1),
                 ("path.dirname(__dirname, 'pre.js')", [], 1), ("(a, 'pre.js')", [], 1), ("a ?? 'pre.js'", [], 1),
                 ("path.join(__dirname, ...['pre.js'])", [], 1), ("require('./pre.js')", [], 1), ("a ? 'pre.js'", [], 1),
                 ("new path.join(__dirname, 'pre.js')", [], 1), ("fjoin(__dirname, 'pre.js')", [], 1),
                 ("path.join(__dirname, 'a\\u0062.js')", [], 1), ("'" + "x/" * 1100 + "pre.js'", [], 1),
                 ("dev || 'pre.js'", ["src/pre.js"], 1), ("x || 'dist/pre.js' || 'pre.js'", ["dist/pre.js", "src/pre.js"], 1),
                 ("dev && 'a.js' || 'pre.js'", ["src/pre.js"], 1),
                 ("isDev ? path.join(__dirname, '..', 'dist', 'pre.js') : path.join(process.resourcesPath, 'm.js')",
                  ["dist/pre.js"], 1), ("x ? '../../q.js' : 'dist/pre.js'", ["dist/pre.js"], 1),
                 ("'../../x.js'", [], 1), ("'..'", [], 1), ("'./'", [], 1), ("''", [], 1),
                 (f"'{EMAIL}/p.js'", [], 1), ("'a\tb.js'", [], 1),
                 # a place on a computer
                 ("'/opt/x/pre.js'", [], "local"), ("'C:/x/pre.js'", [], "local"), ("'file:///x/pre.js'", [], "local"),
                 ("path.join('/Users" + "/jane.doe/proj', 'pre.js')", [], "local"), ("path.join('/', 'pre.js')", [], "local"),
                 ("path.resolve(__dirname, '/pre.js')", [], "local"), ("path.join(__dirname, 'C:/pre.js')", [], "local"),
                 ("path.join(__dirname, '/pre.js')", ["src/pre.js"]),
                 ("dev ? '/opt/x/pre.js' : 'pre.js'", ["src/pre.js"], "local"),
                 # files that are not there
                 ("dev ? 'gone1.js' : 'gone2.js'", ["src/gone1.js", "src/gone2.js"]),
                 ("path.join('dist', 'gone.js')", ["src/dist/gone.js"]),
                 ("path.join(getDir(), 'pre.js')", [], 1), ("path.join(app.getAppPath, 'pre.js')", [], 1),
                 ("path.join(app.getPath(), 'pre.js')", [], 1),
                 # signs inside a literal and a comment are none
                 ("dev ? 'gone?||(.js' : 'gone2.js'", ["src/gone2.js", "src/gone?||(.js"]),
                 ("dev /* ? ( */ ? 'pre.js' /* : ) */ : '../pre.js'", ["pre.js", "src/pre.js"])]
        for text in ("{webPreferences:{preload:a?", "{webPreferences:{preload:a?.", "{webPreferences:{preload:"):
            self.assertEqual(self.app({"package.json": package(), "m.js": text})[0]["skipped"], {}, text)
        for value, want, *left in cases:
            with self.subTest(value=value):
                cov, records = self.app(dict(files, **{"package.json": package(),
                                                       "src/m.js": window(f"preload: {value}, x: 1")}))
                self.assertEqual(keys(records, "desktop.process"), ["preload:" + w for w in want or ()])
                left = left[0] if want is not None and left else want is None
                self.assertEqual(cov["notes"], [desktop.LEFT["local" if left == "local" else "built"].format(1)]
                                 if left else [])
                for r in records:
                    if r["kind"] == "desktop.process":
                        self.assertEqual((r["source"]["path"], r["limitations"]),
                                         ("src/m.js", [desktop.NOT_IN_APP] if "gone" in value else []))
        _, records = self.js("other({ preload: 'pre.js' }); xwebPreferences: { preload: 'pre.js' }", **files)
        self.assertEqual(keys(records, "desktop.process"), [])
        cov, records = self.js("webPreferences: { preload: 'pre.js', y: (", **files)
        self.assertEqual((keys(records, "desktop.process"), cov["notes"]),
                         (["preload:pre.js"], [desktop.LEFT["cut"].format(1)]))

    def test_a_choice_of_very_many_branches_is_not_read(self):
        cov, records = self.js(window("preload: " + "(" * 40 + "'p.js'" + ")" * 40), **{"p.js": ""})
        self.assertEqual((facts(records), cov["notes"]), ([], [desktop.LEFT["built"].format(1)]))
        cov, records = self.js(window("preload: " + "a || " * 100 + "'p.js'"), **{"p.js": ""})
        self.assertEqual(facts(records), [])

    def test_the_real_preload_script_gives_the_side(self):
        _, records = self.app({
            "package.json": package(main="dist/main/index.js"), "dist/preload/index.js": "ipcRenderer.send('x')",
            "dist/main/index.js": window("preload: isDev ? path.join(__dirname, '..', 'preload', 'index.js') : "
                                         "path.join(process.resourcesPath, 'index.js')") + "ipcRenderer.send('y')"})
        self.assertEqual(keys(records, "desktop.process"), ["main:dist/main/index.js", "preload:dist/preload/index.js"])
        self.assertEqual([one(records, "desktop.ipc", k)["data"]["side"] for k in "xy"], ["preload", "renderer"])

    def test_a_file_of_the_app_named_like_an_address_is_no_name(self):
        cov, records = self.js(window(f"preload: '{EMAIL}.js'"), **{f"{EMAIL}.js": ""})
        self.assertEqual((keys(records, "desktop.process"), cov["notes"]), ([], [desktop.LEFT["built"].format(1)]))

    def test_a_choice_shows_the_literal_that_was_used(self):
        _, records = self.js(window("preload: dev ? canary('other-canary') : 'p.js'"), **{"p.js": ""})
        self.assertEqual(one(records, "desktop.process")["source"]["excerpt"], "preload 'p.js'")
        self.assertNotIn("canary", self.stored())

    def test_the_side_of_ipc_renderer(self):
        send = "ipcRenderer.send('x')"
        files = {"package.json": package(), "a-pre.js": send, "b.js": send, "node_modules/p/z.js": send,
                 "c.js": send + ";contextBridge.exposeInMainWorld('w', api)",
                 "z.js": window("preload: 'a-pre.js'") + window("preload: 'node_modules/p/z.js'")}
        files["loaded.js"] = files["d.js"] = send
        files["d.js"] += "; contextBridge.exposeInMainWorld(name, api)"
        files["comment.js"] = send + "; // contextBridge.exposeInMainWorld(name, api)"
        files["m.js"] = "ipcMain.on('x')"
        files["p.html"] = f"<script src='loaded.js'></script><script>{send}</script>"
        _, records = self.app(files)
        self.assertEqual({r["source"]["path"]: (r["data"]["side"], r["limitations"]) for r in records
                          if r["kind"] == "desktop.ipc"},
                         {"a-pre.js": ("preload", [desktop.SIDE_NAMED]), "b.js": ("renderer", [desktop.SIDE_GUESS]),
                          "c.js": ("preload", [desktop.SIDE_BRIDGE]), "d.js": ("preload", [desktop.SIDE_BRIDGE]),
                          "comment.js": ("renderer", [desktop.SIDE_GUESS]), "loaded.js": ("renderer", []),
                          "p.html": ("renderer", []), "m.js": ("main", []),
                          "node_modules/p/z.js": ("preload", [desktop.SIDE_NAMED, desktop.DEPENDENCY])})
        files = {"package.json": package(), "a.js": send, "b.js": send + ";" + window("preload: 'a.js'"),
                 "p.html": "<script>" + window("preload: 'q.js'") + "</script>", "k.js": send, "q.js": send}
        _, records = self.app(files)
        self.assertEqual({r["source"]["path"]: r["data"]["side"] for r in records if r["kind"] == "desktop.ipc"},
                         {"a.js": "preload", "b.js": "renderer", "k.js": "renderer", "q.js": "preload"})

    def test_what_a_dependency_holds(self):
        _, records = self.app({"package.json": package(main="node_modules/x/m.js"), "node_modules/x/m.js":
                               "x = {sandbox: false}", "node_modules/x/test/p.html": "<script src='a.js'></script>",
                               "p.html": "<script src='node_modules/x/m.js'></script><script src='q.js'></script>"})
        where = {r["key"]: (r["limitations"], r["claim"]) for r in records if r["kind"] != "desktop.package"}
        self.assertEqual({k: v[0] for k, v in where.items()}, {
            "main:node_modules/x/m.js": [desktop.DEPENDENCY], "sandbox": [desktop.DEPENDENCY],
            "renderer:node_modules/x/test/p.html": [desktop.DEPENDENCY],
            "renderer:node_modules/x/test/a.js": [desktop.NOT_IN_APP, desktop.DEPENDENCY], "renderer:p.html": [],
            "renderer:node_modules/x/m.js": [desktop.DEPENDENCY], "renderer:q.js": [desktop.NOT_IN_APP]})
        self.assertEqual(where["renderer:node_modules/x/test/p.html"][1],
                         "A dependency of the app has the page node_modules/x/test/p.html.")

    def test_one_note_says_what_the_scan_does_not_see(self):
        self.assertLessEqual(len(desktop.SCAN), engine.NOTE_LEN)
        for i, (files, noted) in enumerate((({"m.js": ""}, True), ({"p.html": ""}, True), ({"package.json": "{}"}, True),
                             ({"a.txt": ""}, False), ({"a.js": "", "b.js": ""}, True))):
            path = FA.make_asar(self.tmp / "in/n.asar", files)
            record = engine.run_study(self.root, "desktop", path, study_id=f"S-n{i}", own=True,
                                      lanes=[desktop])
            self.assertEqual(record["coverage"]["notes"].count(desktop.SCAN), int(noted), files)
        # what it names: not one of these is found, and nothing else says so
        cov, records = self.js("const { handle } = ipcMain; handle('a'); ipcMain[\"handle\"]('b'); ipcMain.on(/* c */ 'c');"
                               "ipcMain.on('d\\\\e'); x = {sandbox: /* f */ false}")
        self.assertEqual((facts(records), cov["notes"]), ([], []))
        cov, records = self.app({"package.json": '{"name": "a", "version": "1", "main": ["x.js"]}'})
        self.assertEqual((facts(records), cov["notes"]), ([], []))

    def test_a_waiting_file_counts_what_it_leaves_out_once(self):
        cov, _ = self.js("ipcRenderer.send('x');" + window("preload: '/abs/x.js'"))
        self.assertEqual(cov["notes"], [desktop.LEFT["local"].format(1)])

    def test_the_first_place_of_a_fact(self):
        _, records = self.js("\n\nipcMain.on('x');\nipcMain.on('x');ipcMain.handle('x')")
        self.assertEqual(sorted((r["data"]["style"], r["source"]["line"]) for r in records if r["kind"] == "desktop.ipc"),
                         [("handle", 4), ("on", 3)])

    def test_scripts_go_through_jsscan(self):
        _, records = self.js('fetch("/api/x"); t("a.b.c")', **{"b.mjs": 'fetch("/api/y")', "c.CJS": 'fetch("/api/z")',
                                                               "d.ts": 'fetch("/api/no")'})
        self.assertEqual(keys(records, "web.api-call"), ["ANY /api/x", "ANY /api/y", "ANY /api/z"])

    def test_which_files_are_read(self):
        cov, records = self.app({"package.json": package(), "a.js": b"\x00", "b.js": b"x" * (FIVE_MIB + 1),
                                 "c.json": 'ipcMain.on("no")', "d.node": b"\x00", "e.js": b'ipcMain.on("y")\xff'})
        self.assertEqual((cov["skipped"], cov["filesSeen"], cov["filesScanned"]), ({"binary": 1, "too-large": 1}, 7, 4))
        self.assertEqual(sorted(cov["notes"]), sorted([desktop.WHY["binary"], desktop.WHY["too-large"]]))
        r = one(records, "desktop.ipc", "y")
        self.assertEqual((r["coverage"], r["limitations"]), ("partial", [UTF8]))

    def test_own_files_come_before_dependencies(self):
        files = {f"node_modules/a/{i}.js": f'ipcMain.on("d{i}")' for i in range(5)}
        files.update({"z/node_modules/b.js": 'ipcMain.on("e")', "zz.js": 'ipcMain.on("own")', "package.json": package()})
        _, records, _ = run_lane(FA.make_asar(self.tmp / "in/a.asar", files), {"files": 3})
        self.assertEqual(keys(records, "desktop.ipc"), ["own"])

    def test_package_json_that_is_named_but_not_read_is_not_missing(self):
        for files, limits in (({"package.json": entry(99)}, None), ({"package.json": {"link": "x"}}, None),
                              ({"package.json": {"size": 1, "unpacked": True}}, None),
                              ({"a.js": entry(), "b.js": entry(), "package.json": entry()}, {"archiveEntries": 2})):
            cov, _, _ = run_lane(self.put("n.asar", raw_asar({"files": files})), limits)
            self.assertEqual((cov["missing"], cov["filesSkipped"]), ([], 1))

    def test_a_waiting_file_of_a_folder(self):
        self.put("w/resources/app/a.js", "ipcRenderer.send('x')")
        self.put("w/resources/app/b.js", window("preload: 'a.js'"))
        cov, records, _ = run_lane(self.tmp / "in/w")
        self.assertEqual((one(records, "desktop.ipc")["data"]["side"], cov["filesScanned"]), ("preload", 2))

    def test_a_stop_while_a_file_waits_is_noted(self):
        path = FA.make_asar(self.tmp / "in/a.asar", {"a.js": "ipcRenderer.send('x')", "b.js": "", "c.js": ""})
        cov, records, _ = run_lane(path, {"files": 3})
        self.assertEqual((records, cov["stoppedBy"]), ([], "file-limit"))
        self.assertIn(desktop.STOPPED, cov["notes"])

    def test_members_that_share_bytes(self):
        body = b'ipcMain.on("x");' + b" " * 100000
        tree = {"files": {f"f{i}.js": entry(len(body)) for i in range(50)}}
        cov, records, budget = run_lane(self.put("share.asar", raw_asar(tree, body)))
        self.assertEqual(len(records) + cov["skipped"]["limit"], 50)
        self.assertLessEqual(len(records), 5)
        self.assertIn(desktop.SHARED, cov["notes"])
        big = {"files": {"a.js": entry(3), "b.js": entry(FIVE_MIB + 9)}}
        cov, _, _ = run_lane(self.put("big.asar", raw_asar(big, b"x" * (FIVE_MIB + 9))))
        self.assertEqual(cov["skipped"], {"too-large": 1})


class PageTest(Project):
    def page(self, html, **files):
        return self.app(dict({"package.json": package(), "ui/p.html": html}, **files))

    def test_the_scripts_a_page_loads(self):
        files = {"ui/a.js": "", "root.js": "", "ui/b/c.js": "", "ui/noext.js": "", "ui/fold/index.js": "",
                 "ui/a b.js": "", "ui/é.js": "", "ui/a%20c.js": "", "ui/bare": ""}
        cases = [('src="a.js"', "ui/a.js", True), ("src='./a.js?v=1#x'", "ui/a.js", True), ("src=b/c.js", "ui/b/c.js", True),
                 ('src="../root.js"', "root.js", True), ('src="/root.js"', "root.js", True), ('defer src="g.js"', "ui/g.js",
                                                                                              False),
                 ('src="https://cdn.example.test/x.js"', None, "note"), ('src="//cdn.example.test/x.js"', None, "note"),
                 ('src="noext"', "ui/noext", False), ('src="fold"', "ui/fold", False), ('src="bare"', "ui/bare", True),
                 ('src="a%20b.js"', "ui/a b.js", True), ('src="%c3%A9.js"', "ui/é.js", True), ('src="%2e%2E/root.js"',
                                                                                               "root.js", True),
                 ('src="a%2520c.js"', "ui/a%20c.js", True), ('src="a%20c.js"', "ui/a c.js", False),
                 ('src="a%zz.js"', "ui/a%zz.js", False), ('src="a%0Ab.js"', None, "note"),
                 ('src=""', None, None), ('a="b"src="a.js"', "ui/a.js", True), ('src="app://x/y.js"', None, "note"), ('data-src="a.js"', None, None),
                 ('src="../../x.js"', None, "note"), (f'src="{EMAIL}/x.js"', None, "note"),
                  ('src="file:///x/a.js"', None, "note"), ('src="C:/x/a.js"', None, "note")]
        for tag, path, there in cases:
            with self.subTest(tag=tag):
                cov, records = self.page(f"<SCRIPT {tag}></SCRIPT>", **files)
                want = ["renderer:ui/p.html"] + (["renderer:" + path] if path else [])
                self.assertEqual(keys(records, "desktop.process"), sorted(want))
                self.assertEqual(bool(cov["notes"]), there == "note")
                if path:
                    r = one(records, "desktop.process", "renderer:" + path)
                    self.assertEqual((r["source"]["path"], r["source"]["line"], r["limitations"]),
                                     ("ui/p.html", 1, [] if there else [desktop.NOT_IN_APP]))
            self.assertNotIn("v=1", self.stored())
            self.assertNotIn("#x", self.stored())
        _, records = self.page('<script data-k="canary" src="a.js" id="canary">', **files)
        self.assertEqual(one(records, "desktop.process", "renderer:ui/a.js")["source"]["excerpt"], '<script src="a.js')
        _, records = self.page("<p>")
        r = one(records, "desktop.process")
        self.assertEqual((r["claim"], r["source"]["line"], r["source"]["excerpt"]),
                         ("The app has the page ui/p.html.", None, None))
        self.assertEqual(keys(self.app({"package.json": package(), "a.HTM": ""})[1], "desktop.process"),
                         ["renderer:a.HTM"])

    def test_inline_scripts_have_the_lines_of_the_page(self):
        html = ('<html>\nipcMain.on("no-text")\n<script>\nipcRenderer.send("x"); fetch("/api/a")\n</script>\n'
                '<script type="application/json">ipcMain.on("no-json")</script><script type="module">\n'
                'ipcRenderer.invoke("y")</script><script id="__NEXT_DATA__">ipcMain.on("no-next")</script>\n'
                '<scripts>ipcMain.on("no-tag")</scripts><script>ipcRenderer.send("open")')
        _, records = self.page(html)
        self.assertEqual(sorted((r["key"], r["source"]["line"], r["data"]["side"]) for r in records
                                if r["kind"] == "desktop.ipc"),
                         [("open", 8, "renderer"), ("x", 4, "renderer"), ("y", 7, "renderer")])
        self.assertEqual(keys(records, "web.api-call"), ["ANY /api/a"])
        _, records = self.page('<script>var a = `<script src="n.js">`; ipcMain.on("x")</script><script')
        self.assertEqual(keys(records, "desktop.ipc"), ["x"])
        self.assertEqual(keys(records, "desktop.process"), ["renderer:ui/p.html"])

    RUN = "ipcMain.on('live')"
    NOT = "ipcMain.on('dead'); y = {sandbox: false}; fetch('/api/dead')"

    def test_only_what_a_browser_runs_is_read(self):
        run, dead = f"<script>{self.RUN}</script>", f"<script>{self.NOT}</script>"
        for page in (f'<script src="https://h.example.test/a.js">{self.NOT}</script>', f"<script src>{self.NOT}</script>",
                     f"<script SRC=''>{self.NOT}</script>", f'<script data-type="text/javascript" type="text/plain">{self.NOT}</script>',
                     f"<script type='importmap'>{self.NOT}</script>", f"<script type=text/babel>{self.NOT}</script>",
                     f"<script type='text/javascript; charset=utf-8'>{self.NOT}</script>", f"<script type=json type=module>{self.NOT}</script>",
                     f"<script language=vbscript>{self.NOT}</script>", f"<script nomodule>{self.NOT}</script>",
                     f"<script id=__NEXT_DATA__>{self.NOT}</script>", f"<style>/* {dead} */</style>",
                     *(f"<{n}>{dead}</{n.upper()} >" for n in ("textarea", "title", "noscript", "xmp", "iframe", "noembed",
                                                              "noframes", "template")),
                     f"<template><template></template>{dead}</template>", f"<title></style>{dead}</title>",
                     f"<div data-x='{dead}'>", f'<div a=1 data-x = "{dead}" b>', f"<!-- {dead} -->", f"<!-- {dead} --!>",
                     f"<!-- a > {dead} -->", f"<!--!>{dead}-->", f"<!---!>{dead}-->", "<!----!>", f"<p title='<!--'>", "<p title=\"<textarea>\">", "<p title='<script>'>",
                     "<p it's>", "<p a=b'c>", "<p a='>' b=\"it's\">", "<!doctype html>", "<?xml version='1.0'?>", "</p a='<!--'>",
                     "<!-->", "<!--->", "<!---->", "a < b <3 </>", "<br/>", "<title/></title>", "<svg><title/><style/></svg>",
                     "<svg><title>a</title></svg>", "<svg><svg></svg><title/></svg>", "<svg><script/></svg>", "<script>/* <!-- */</script>", f"<p a='> {dead}'>", f'<p a="> {dead}">', "</template>", "</svg>", "<svg/>"):
            with self.subTest(page=page):
                cov, records = self.page(page + run)
                self.assertEqual(facts(records), [("ipc", "live"), ("process", "renderer:ui/p.html")])
                self.assertEqual(keys(records, "web.api-call"), [])
                self.assertEqual({(r["coverage"], *r["limitations"]) for r in records}, {("complete",)})
        for tag in ("<script data-type='x'>", "<script data-src='a.js'>", "<script type>", "<script type=''>",
                    "<script type=module>", "<script type=\"Text/JavaScript\">", "<script type='&#109;odule'>",
                    "<script type='application/x-javascript'>", "<script language=JavaScript>", "<script a='>'>",
                    "<script a=\"<!--\">", "<script type=module language=vbscript>", "<script/type=module>", "<script\n>", "<script type=module nomodule>",
                    "<script type=module type=json>", "<script xtype=json x-src=b>", "<script a='type=json'>"):
            with self.subTest(tag=tag):
                cov, records = self.page(f"{tag}{self.RUN}; fetch('/api/x')</script>")
                self.assertEqual(facts(records), [("ipc", "live"), ("process", "renderer:ui/p.html")])
                self.assertEqual({(r["coverage"], *r["limitations"]) for r in records}, {("complete",)})
        self.assertEqual(facts(self.page(run + "<plaintext>" + dead)[1]),
                         [("ipc", "live"), ("process", "renderer:ui/p.html")])

    def test_what_a_tag_loads(self):
        for tag, there in (("type=text/plain src=a.js", False), ("nomodule src=a.js", False), ("type=module src=a.js", True),
                           ("data-src=b.js src=a.js", True), ("src=a.js src=b.js", True), ("src = 'a.js'", True),
                           ("a='src=b.js' src=a.js", True), ("src='\na\n.js '", True),
                           ("src='" + "a/../" * 500 + "a.js'", None), ("src='http%3A//h.example.test/a.js'", "url"), ("src='data:," + "x" * 3000 + "'", "url")):
            with self.subTest(tag=tag):
                cov, records = self.page(f"<script {tag}></script>", **{"ui/a.js": "", "ui/b.js": ""})
                self.assertEqual("renderer:ui/a.js" in keys(records, "desktop.process"), there is True)
                self.assertNotIn("renderer:ui/b.js", keys(records, "desktop.process"))
                self.assertEqual(cov["notes"], [desktop.LEFT[there or "built"].format(1)] if there in (None, "url") else [])

    def test_the_base_address_of_a_page(self):
        files = {"m.js": "", "ui/m.js": "", "ui/dist/m.js": "", "dist/m.js": "", "ui/dist/deep/m.js": "", "ui/a b/m.js": ""}
        for base, src, path in (("dist/", "m.js", "ui/dist/m.js"), ("./dist/", "./m.js", "ui/dist/m.js"),
                                ("dist/index.html?a#b", "m.js", "ui/dist/m.js"), ("dist", "m.js", "ui/m.js"), ("http", "m.js", "ui/m.js"),
                                ("", "m.js", "ui/m.js"), ("?x/y", "m.js", "ui/m.js"), ("./", "m.js", "ui/m.js"), (".", "m.js", "ui/m.js"),
                                ("..", "m.js", "m.js"), ("%2e%2E", "m.js", "m.js"), ("../", "m.js", "m.js"), ("dist/..", "m.js", "ui/m.js"),
                                ("../dist/", "m.js", "dist/m.js"), ("/dist/", "m.js", "dist/m.js"), ("/", "dist/m.js", "dist/m.js"),
                                ("/", "m.js", "m.js"), ("dist/deep/", "../m.js", "ui/dist/m.js"), ("dist/", "/dist/m.js", "dist/m.js"),
                                (" d&#105;st&#47; ", "m.js", "ui/dist/m.js"), ("a%20b/", "m.js", "ui/a b/m.js"),
                                ("dist/", "https://h.example.test/m.js", "url"), ("https://h.example.test/x/", "m.js", "url"),
                                ("https://h.example.test/x/", "/m.js", "url"), ("//h.example.test/", "m.js", "url"),
                                ("HTTP://h.example.test", "m.js", "url"), ("../../", "m.js", "out"), ("/gone/", "m.js", "local"),
                                ("/ho" + "me/jordan7/", "m.js", "local"), ("%2Fhome%2Fjordan7/", "m.js", "local"),
                                ("C:/jordan7/", "m.js", "local"), ("file:///jordan7/", "m.js", "local"), ("..\\jordan7\\", "m.js", "local"),
                                ("&#47;Us" + "ers/jordan7/", "m.js", "local"), (".//jordan7/", "/m.js", "local"),
                                ("app://jordan7/", "m.js", "odd"), ("{{ jordan7 }}/", "m.js", "odd"), ("<%= jordan7 %>/", "m.js", "odd"),
                                ("%JORDAN7%/", "m.js", "odd"), ("x/" * 1025, "m.js", "odd"), (EMAIL + "/", "m.js", "odd")):
            with self.subTest(base=base, src=src):
                cov, records = self.page(f'<base target="_top"><base href="{base}"><base href="no/"><script src="{src}"></script>', **files)
                stored = self.stored()
                self.assertNotIn("jordan7", stored.lower())
                self.assertNotIn("h.example.test", stored)
                r = one(records, "desktop.process", "renderer:ui/p.html")
                why = {"url": "url", "local": "local", "out": "built", "odd": "built"}.get(path)
                self.assertEqual(keys(records, "desktop.process"), sorted(["renderer:ui/p.html"] + ([] if why else ["renderer:" + path])))
                self.assertEqual(cov["notes"], [desktop.LEFT[why].format(1)] if why else [])
                self.assertEqual(r["limitations"], {"local": [desktop.STRAY_SCRIPT], "out": [desktop.STRAY_SCRIPT],
                                                    "odd": [desktop.ODD_BASE]}.get(path, []))
                self.assertEqual(r["coverage"], "partial" if r["limitations"] else "complete")
                if not why:
                    self.assertEqual(one(records, "desktop.process", "renderer:" + path)["limitations"], [])
        # on Windows the engine knows a folder by its drive, and a base with a drive is refused before (see above)
        there = [] if Path("/ho").absolute().drive else [desktop.STRAY_SCRIPT]
        for home, limits in (("/ho/jordan7", there), ("/ho/another", [])):
            for src in ("jordan7/m.js", "jordan7%2Fm.js"):  # the home folder shows only when both are joined
                with mock.patch("os.path.expanduser", return_value=str(Path(home).absolute())), self.subTest(home=home, src=src):
                    cov, records = self.page(f"<base href='/ho/'><script src='{src}'></script>", **{"ho/jordan7/m.js": ""})
                    self.assertEqual(one(records, "desktop.process", "renderer:ui/p.html")["limitations"], limits)
                    self.assertEqual(cov["notes"], [desktop.LEFT["local"].format(1)] if limits else [])
                    self.assertEqual(len(keys(records, "desktop.process")), 1 if limits else 2)
        for known, limits in (("ho/jordan7/m.js", [desktop.STRAY_SCRIPT]), ("ho/another/m.js", [])):  # the same on every system
            with mock.patch.object(desktop, "evidence", mock.Mock(machine_path=lambda root, v, folders: known in v)):
                _, records = self.page("<base href='/ho/'><script src='jordan7/m.js'></script>", **{"ho/jordan7/m.js": ""})
            self.assertEqual(one(records, "desktop.process", "renderer:ui/p.html")["limitations"], limits)
        load = "<script src=m.js></script>"
        for page, path in ((load + "<base href=dist/>", "ui/m.js"), ("<template><base href=dist/></template>" + load, "ui/m.js"),
                           ("<!-- <base href=dist/> -->" + load, "ui/m.js"), ("<BASE HREF=dist/>" + load, "ui/dist/m.js"),
                           ("<base data-href=dist/>" + load, "ui/m.js"), ("<base href='dist/' />" + load, "ui/dist/m.js"),
                           ("<base href>" + "<base href=dist/>" + load, "ui/m.js"), ("<base href=dist/gone/>" + load, "ui/dist/gone/m.js")):
            _, records = self.page(page, **files)
            self.assertEqual(keys(records, "desktop.process"), sorted(["renderer:ui/p.html", "renderer:" + path]), page)
            self.assertEqual(one(records, "desktop.process", "renderer:" + path)["limitations"],
                             [desktop.NOT_IN_APP] if "gone" in path else [])
        for page in ("<svg><base href=dist/></svg>" + load, "<base href='app://x/'>", "<base href='" + SECRETS["url-password"] + "/'>" + load):
            _, records = self.page(page, **files)
            self.assertEqual(keys(records, "desktop.process"), ["renderer:ui/p.html"], page)
            self.assertIn(desktop.ODD_BASE, one(records, "desktop.process")["limitations"])
            self.assertNotIn(PASSWORD, self.stored())

    def test_what_the_record_of_a_page_says_of_its_scripts(self):
        page = "<script src='/gone.js'></script><script src=a.js></script><script src=x/a:b.js></script><script src=./1:/c.js></script>"
        _, records = self.page(page, **{"ui/a.js": ""})
        self.assertEqual(keys(records, "desktop.process"), ["renderer:ui/1:/c.js", "renderer:ui/a.js", "renderer:ui/p.html",
                                                            "renderer:ui/x/a:b.js"])
        r = one(records, "desktop.process", "renderer:ui/p.html")
        self.assertEqual((r["coverage"], r["limitations"]), ("partial", [desktop.STRAY_SCRIPT]))
        for most, limits, notes in ((4, [], []), (3, [desktop.MORE], [desktop.LEFT["more"].format(1)]),
                                    (2, [desktop.MORE], [desktop.LEFT["more"].format(2)])):
            with mock.patch.object(desktop, "FACTS_MAX", most):
                cov, records = self.page("".join(f"<script src={n}.js></script>" for n in "abcd"))
            r = one(records, "desktop.process", "renderer:ui/p.html")
            self.assertEqual((r["limitations"], cov["notes"], cov["truncated"]), (limits, notes, bool(notes)))
            self.assertEqual(len(keys(records, "desktop.process")), most + 1)

    def test_a_page_that_can_not_be_followed(self):
        run = f"<script>{self.RUN}; fetch('/api/x')</script>"
        for page in (run + "<!-- <script>", run + "<div a='", run + "<div", run + "<title>", run + "<template>",
                     f"<script>{self.RUN}; fetch('/api/x')", run + "<script src=\"a.js", run + "<!x",
                     f"<svg><script>{self.RUN}; fetch('/api/x')</script></svg><title>a</title>", run + "<svg>",
                     f"<script>{self.RUN}; fetch('/api/x'); /* <!-- <script> </script> --> */</script>"):
            with self.subTest(page=page):
                _, records = self.page(page)
                self.assertEqual(facts(records), [("ipc", "live"), ("process", "renderer:ui/p.html")])
                self.assertEqual(keys(records, "web.api-call"), ["ANY /api/x"])
                for r in records:
                    if r["kind"] != "desktop.package":
                        self.assertEqual((r["coverage"], desktop.ODD_PAGE in r["limitations"]), ("partial", True), r)

    def test_a_module_of_a_page_has_no_html_comments(self):
        _, records = self.page("<script type=module>a<!--b; ipcMain.on('x')</script><script>a\n<!--b; ipcMain.on('y')\n"
                               "ipcMain.on('z')</script>")
        self.assertEqual(keys(records, "desktop.ipc"), ["x", "z"])

    def test_places_in_a_page_of_several_scripts(self):
        _, records = self.page('<html>\n<script>\nipcRenderer.send("x")\n</script>\n\n\n<script type="module">\n'
                               'ipcRenderer.send("y")</script>\n\n<script>\n\nipcRenderer.send("z")</script>\n')
        self.assertEqual([(k, r["source"]["line"], r["source"]["excerpt"]) for k in "xyz"
                          for r in records if r["key"] == k],
                         [(k, n, f'ipcRenderer.send("{k}"') for k, n in (("x", 3), ("y", 8), ("z", 12))])

    def test_a_framework_of_a_page_is_one_record(self):
        _, records = self.page('<div id="__next"></div><script>var a="__NEXT_DATA__"</script>')
        self.assertLessEqual(len(keys(records, "web.framework")), 1)
        _, records = self.page('<script id="__NEXT_DATA__" type="application/json">{}</script>')
        self.assertEqual(len(keys(records, "web.framework")), 1)


# ------------------------------------------------------------------------------------------------ code or not

def facts(records):
    """The desktop facts of a study but the page and the package: (kind, key), sorted."""
    return sorted((r["kind"].split(".")[1], r["key"]) for r in records
                  if r["kind"].startswith("desktop.") and r["kind"] != "desktop.package")


class CodeTest(Project):
    DEAD = ["webSecurity: false,", "nodeIntegration: true,", "ipcMain.handle('dead', f)", "sandbox: false }",
            "contextBridge.exposeInMainWorld('old', {gone: 1})", "app.setAsDefaultProtocolClient('deadproto')",
            "autoUpdater.setFeedURL('x')", "new BrowserWindow({webPreferences:{preload:'old.js'}})",
            "require('electron-updater')", "protocol.registerSchemesAsPrivileged([{scheme:'dead'}])"]

    def test_comments_strings_templates_and_patterns_hold_no_facts(self):
        shapes = ["// {}\n", "/* {} */", "/*\n {},\n */", "x = {{ // {{ {}\n a: 1 }};", "var help = \"use {{ {} now\";",
                  "h = `a {{ {} b`;", "h = `${{a}} {{ {} ${{`b`}}`;", "h = `\\${{ {}`;", "h = '\\\n{{{}';".replace("'{", "{"),
                  "<!-- {{ {}\n", "#!x {{ {}\n", "a = \"\\\r\n{{ {}\";"]
        for dead in self.DEAD:
            for shape in shapes:
                if shape.startswith(("h = '",)) and "'" in dead:
                    continue
                text = shape.format(dead) + "\nipcMain.on('live');"
                with self.subTest(text=text):
                    cov, records = self.js(text, **{"old.js": ""})
                    self.assertEqual(facts(records), [("ipc", "live")])
                    self.assertEqual((cov["notes"], one(records, "desktop.ipc")["coverage"]), ([], "complete"))
        cov, records = self.js("x = /[/]{sandbox: false,}/; y = a ? /'/ : /\\/`/; ipcMain.on('live')")
        self.assertEqual((facts(records), cov["notes"]), ([("ipc", "live")], []))

    def test_code_after_and_inside_them_is_read(self):
        for text in ("a = '//'; {}", "a = `${{ {} }} text`;", "a = `${{ {{ b: `${{ 1 }}` }} }}`; {}", "/* ' */ {}",
                     "a = \"\\\"\"; {}", "a = 1 / 2; b = '/'; {}", "a = b[1] / 2; c = \"/\"; {}", "// it's\n{}",
                     "// it's\r{}", "a = (b) / 2; c = '/'; {}", "a = x.return / 2; c = '/'; {}", "<!-- it's\n{}",
                     "a = `$`; {}", "a = /[\"/]/g; {}", "a = b /* ' */ / 2; c = '/'; {}", "#!/usr/bin/env node\n{}",
                     "if (a) b(); /* ' */ /'/.test(c); {}", "return /'/; {}", "a = \"\\\r\n'\"; {}", "a = 'b' / '/'; {}",
                     "f(')'); a = (b)\n/ 2; {}"):
            text = text.format("ipcMain.on('live');")
            with self.subTest(text=text):
                cov, records = self.js(text)
                self.assertEqual((facts(records), cov["notes"]), ([("ipc", "live")], []))
                r = one(records, "desktop.ipc")
                self.assertEqual((r["coverage"], r["limitations"]), ("complete", []))

    def test_what_follows_a_place_that_can_not_be_told(self):
        for text in ("if (a) /'/.test(b); {}", "while (f(a)) /'/.test(b); {}", "x = a++ / 2; b = '/'; {}",
                     "x = a-- / 2; b = '/'; {}", "function f() {{}} / 2; b = '/'; {}", "x = typeof /'/; {}",
                     "switch (a) {{ case /'/: }}; {}", "a = b in /'/; {}", "for (a of /'/) b(); {}", "delete /'/.x; {}",
                     "void /'/; {}", "a = <b></b>; c = '/'; {}", "a = 'it\n{}", "do /'/.x; while (0); {}"):
            text = "ipcMain.on('before');" + text.format("ipcMain.on('live'); // sandbox: false,\n")
            with self.subTest(text=text):
                cov, records = self.js(text)
                self.assertEqual(facts(records), [("ipc", "before"), ("ipc", "live")])
                for key, want in (("before", ("complete", [])), ("live", ("partial", [desktop.UNSURE]))):
                    r = one(records, "desktop.ipc", key)
                    self.assertEqual((r["coverage"], r["limitations"]), want)
        cov, records = self.js("if (a) /'/.test(b); c = \"ipcMain.on('x')\"; // sandbox: false,")
        self.assertEqual((facts(records), cov["notes"]), ([], [desktop.LEFT["unsure"].format(2)]))
        for text in ("x = a + /'/.test(b); ", "x = a - /'/.test(b); ", "x = a.in / 2; b = '/'; ", "x = a < /'/.y; ",
                     "x = xin / 2; b = '/'; "):  # all sure
            _, records = self.js(text + "ipcMain.on('live')")
            self.assertEqual(one(records, "desktop.ipc")["coverage"], "complete", text)
        _, records = self.js("x = (a) / 2;\nif (a) /b\n; x = a++ / 2; ipcMain.on('live')")  # no second '/' on the line
        self.assertEqual(one(records, "desktop.ipc")["coverage"], "complete")
        _, records = self.app({"package.json": package(), "p.html": "<script>if (a) /'/.test(b); ipcMain.on('x')"
                               "</script><script>ipcMain.on('y')</script><script>'\n</script>"})
        self.assertEqual([(k, one(records, "desktop.ipc", k)["coverage"]) for k in "xy"],
                         [("x", "partial"), ("y", "complete")])
        _, records = self.app({"package.json": package(), "a.js": "", "p.html": "<script>if (a) /'/.test(b); "
                               "ipcMain.on('x')</script><script src='a.js'></script>"})  # the tag is no script
        self.assertEqual(one(records, "desktop.process", "renderer:a.js")["limitations"], [])
        _, records = self.app({"package.json": package(), "p.html": "<script>ipcMain.on('x')</script><script>if (a) "
                               "/'/.test(b); ipcMain.on('y')</script>"})
        self.assertEqual([(k, one(records, "desktop.ipc", k)["coverage"]) for k in "xy"],
                         [("x", "complete"), ("y", "partial")])

    def test_every_word_before_a_pattern(self):
        fake = "/\"/; n = \"; ipcMain.on('fake', f)\"; m = '; ipcMain.on(`fake2`, f)'"
        for before, sure in (("for await (const l of rl) ", False), ("for /* a */ await\n(const l of rl) ", False),
                             ("export default ", True), ("yield ", False), ("return ", True), ("x = typeof ", False),
                             ("case ", False), ("x = () => ", True), ("do ", False), ("else ", False), ("throw ", False),
                             ("break\n", True), ("continue\n", True), ("debugger\n", True), ("class A extends ", False),
                             ("await ", False), ("x = a in ", False), ("for (;;) ", False), ("with (a) ", False),
                             ("", True), ("a, ", True), ("x = !", True), ("x = [", True)):
            with self.subTest(before=before):
                cov, records = self.js(before + fake + ";\nipcMain.on('live')")
                self.assertEqual(facts(records), [("ipc", "live")])
                self.assertEqual(one(records, "desktop.ipc")["coverage"], "complete" if sure else "partial")
                self.assertEqual(cov["notes"], [] if sure else [desktop.LEFT["unsure"].format(2)])
        for before in ("export default ", "for await (a of b) "):  # a comment begins inside the pattern
            _, records = self.js(before + "/[/*]/;\nipcMain.on('real', f); /* z */")
            self.assertEqual(facts(records), [("ipc", "real")])
        for text in ("await (a) / 2; b = '/'; ", "x.default / 2; b = '/'; ", "for_await(a) / 2; b = '/'; ",
                     "x.for.await(a) / 2; b = '/'; ", "x = await (a) / 2; b = '/'; "):
            _, records = self.js(text + "ipcMain.on('live')")
            self.assertEqual(one(records, "desktop.ipc")["coverage"], "complete", text)

    SPREADS = (("x = [...", "]"), ("f(...", ")"), ("x = {...", "}"), ("x = [... /* a */ ", "]"), ("x = [a, ...\n", "]"),
               ("new A(b, ...", ")"), ("x = a / ", ""), ("x = a /\n", ""), ("x = a / /* b */ ", ""), ("x = b[0] / ", ""))
    BREAKS = tuple((f"{b}{gap}", after) for gap in ("\n", " // c\n", " /*\n*/ ", "\r", "\u2028", "\u2029") for b, after in (
        ("let q", ""), ("var a, q", ""), ('import "m"', ""), ("import q from 'm'", ""), ('export * from "m"', ""),
        ("L: for (;;) { break L", "}"), ("L: for (;;) { continue L", "}"), ("let \u00e9", "")))

    def test_a_pattern_behind_a_spread_a_division_or_a_line_break(self):
        """Fixed cases of a comparison with Node's own parser (16,082 scripts): a '/' that begins a pattern."""
        self.assertEqual(len(self.BREAKS), 48)
        for cases, sure in ((self.SPREADS, True), (self.BREAKS, False)):
            for before, after in cases:
                with self.subTest(before=before):
                    for quote, inner in ("\"'", "'\"", "`'"):  # a channel that is only in a string
                        cov, records = self.js(f"{before}/{quote}/.exec(s){after}; h = {quote}; ipcMain.on({inner}fake{inner}, f)"
                                               f"{quote}\nipcMain.on('live')")
                        got = {r["key"]: r["coverage"] for r in records if r["kind"] == "desktop.ipc"}
                        self.assertEqual(got, {"live": "complete"} if sure else {**got, **dict.fromkeys(got, "partial")})
                        self.assertTrue(sure or got or cov["notes"])
                        self.assertEqual(cov["notes"] if sure else [], [])
                    cov, records = self.js(f"{before}/[^/*]+/.exec(s){after}; ipcMain.on('real', f); /* later */\nipcMain.on('live')")
                    got = {r["key"]: r["coverage"] for r in records if r["kind"] == "desktop.ipc"}
                    if sure:
                        self.assertEqual((got, cov["notes"]), ({"live": "complete", "real": "complete"}, []))
                    else:
                        self.assertEqual((got, cov["notes"]), ({"live": "partial"}, [desktop.LEFT["unsure"].format(1)]))
        for text in ("return { .../^(?<key>\\w+)=\"(?<val>.*)$/.exec(line)?.groups, usage: \"ipcMain.on('fake',f)\" };",
                     "const o = {.../\"/.exec(s), help: \"webPreferences: { sandbox: false }\"};"):
            self.assertEqual(facts(self.js(text)[1]), [])
        for text in ("x = a.b\n / 2; y = '/'; ", "x = a[0]\n / 2; y = '/'; ", "x = 1. / 2; y = '/'; ", "x = 1.\n / 2; y = '/'; ", "x = a / 2; y = '/'; ",
                     "x = `a`\n / 2; y = '/'; ", "x = a\n / 2; "):  # a division
            cov, records = self.js(text + "ipcMain.on('live')")
            self.assertEqual((facts(records), cov["notes"]), ([("ipc", "live")], []))
            self.assertEqual(one(records, "desktop.ipc")["coverage"], "partial" if "a.b" in text else "complete", text)

    WORDS = desktop._STATEMENTS + desktop._OPERATORS + desktop._CONTROL
    NAMES = ("x.{}", "x?.{}", "x. {}", "x?. {}", "x.\n{}", "x.\u2028{}", "x.\ufeff{}", "x./**/{}", "x. /* . */ // c\n {}", "x\n.{}",
             "x[0]. {}", "f(). {}", "this.#{}", "x. #{}", "${}", "a1{}", "\u00e9{}", "e\u0301{}", "a\u200d{}", "\U00020000{}", "\\u0061{}",
             "\\u{{61}}{}", "a\\u{{0000000061}}{}", "1..{}", "1 .{}", "1.5.\n{}", ".5.\n{}", "0x1f.\n{}", "1e5. {}", "010.\n{}",
             "x1.\n{}", "\u00e91.\n{}", "\\u{{61}}1.\n{}", "#a1.\n{}")

    def test_a_name_that_ends_in_a_keyword(self):
        """x.default, this.#default and a longer name are values: a '/' behind them divides, and that is certain."""
        for shape in self.NAMES:
            for word in self.WORDS:
                name = shape.format(word)
                with self.subTest(name=ascii(name)):
                    text = f"n = {name} / 2; h = \"a/b; TEXT\"; CODE; /* later */"
                    code = desktop._Code(text, [(0, len(text))], lambda: None)
                    self.assertEqual((code.doubts, code.mask[text.index("TEXT")], code.mask[text.index("CODE")]),
                                     ([None], desktop._INSIDE, 0))
        for word in desktop._CONTROL:  # a call, not the ')' of a statement
            for name in ("x. " + word, "this.#" + word, "\u00e9" + word):
                text = f"n = {name}(a) / 2; h = \"a/b; TEXT\"; CODE; /* later */"
                code = desktop._Code(text, [(0, len(text))], lambda: None)
                self.assertEqual((code.doubts, code.mask[text.index("TEXT")], code.mask[text.index("CODE")]),
                                 ([None], desktop._INSIDE, 0), ascii(name))

    def test_a_keyword_behind_what_only_looks_like_a_name(self):
        for before in ("", ";", "{}", "a\n", "a; ", "x = 1.\n", "x = 1_0.\n", "x = 0.\n", "x = 08.\n", "x = 1. /* a */\n", "/* . */ ",
                       "// .\n", "'.'\n", "`.`\n", "x = /a./\n", "/* # */", "\ufeff", "\u00a0", "\u2028", "\u3000"):
            for word in desktop._STATEMENTS:
                for gap in (" ", "\ufeff", "/**/"):
                    with self.subTest(before=ascii(before), word=word, gap=ascii(gap)):
                        text = f"{before}{word}{gap}/\"TEXT/; CODE; /* later */"
                        code = desktop._Code(text, [(0, len(text))], lambda: None)
                        self.assertEqual((code.doubts, code.mask[text.index("TEXT")], code.mask[text.index("CODE")]),
                                         ([None], desktop._INSIDE, 0))
        for word in desktop._OPERATORS:  # can not be told from a name: partial
            for before in ("x = 1. ", "x = [...", "x = [... /* a */ "):
                text = f"{before}{word} /\"TEXT/; CODE"
                self.assertEqual(desktop._Code(text, [(0, len(text))], lambda: None).doubts, [text.index('/"')], text)

    def test_a_private_field_named_like_a_keyword(self):
        for name in ("this.#default", "this. default", "this.\ndefault", "this./**/default", "\u00e9default"):
            for inner in ("ipcMain.on('fake',f)", "webPreferences: { sandbox: false }"):
                cov, records = self.js("class Scale { #default = 4; half() { const n = " + name
                                       + f" / 2; const help = \"a/b, {inner}\"; return n + help; }} }}")
                self.assertEqual((facts(records), cov["notes"]), ([], []), ascii(name))
            cov, records = self.js("class Scale { #default = 4; bind() { this.half = " + name
                                   + " / 2; ipcMain.on('real', f); /* later */ } }")
            self.assertEqual((facts(records), cov["notes"]), ([("ipc", "real")], []), ascii(name))
            self.assertEqual(one(records, "desktop.ipc")["coverage"], "complete")

    def test_the_comments_html_has_in_a_script(self):
        for text in ("--> ipcMain.on('dead')\n{}", "a; <!-- ipcMain.on('dead')\n{}", "a\n  --> ipcMain.on('dead')\n{}",
                     "a /* b\n */ --> ipcMain.on('dead')\n{}", "/* b */ --> it's\n{}", "while (n --> 0) {}",
                     "a; --> 0; {}", "x = '\\\n' --> 0; {}"):
            text = text.replace("{}", "ipcMain.on('live')")
            _, records = self.js(text)
            self.assertEqual((facts(records), one(records, "desktop.ipc")["coverage"]), ([("ipc", "live")], "complete"),
                             text)
        files = {"package.json": package(), "m.mjs": "a<!--b; ipcMain.on('x')\n--> 0; ipcMain.on('y')"}
        self.assertEqual(facts(self.app(files)[1]), [("ipc", "x"), ("ipc", "y")])  # a module has none
        _, records = self.js("a" + " " * 300 + "\n" + " " * 300 + "--> ipcMain.on('x')")  # too far to look back
        self.assertEqual(one(records, "desktop.ipc")["coverage"], "partial")

    def test_the_edges_of_what_is_no_code(self):
        for text in ("a = `${ipcMain.on('live')}`", "a = `${'`'}`; ipcMain.on('live')", "/**/ipcMain.on('live')",
                     "/**/ a = 1; /* */ ipcMain.on('live')", "a = b /'x'.y; ipcMain.on('live')",
                     "a = b /(ipcMain.on('live'))", "/'/.test(a); ipcMain.on('live')", "/[']/.test(a); ipcMain.on('live')",
                     "x = /\\d'/; ipcMain.on('live')", "x = /\\/'/; ipcMain.on('live')",
                     "x = /[\\]']/; ipcMain.on('live')", "a = `\\``; ipcMain.on('live')",
                     "a = `$${'`'}`; ipcMain.on('live')"):
            with self.subTest(text=text):
                cov, records = self.js(text)
                self.assertEqual((facts(records), cov["notes"]), ([("ipc", "live")], []))
                self.assertEqual(one(records, "desktop.ipc")["coverage"], "complete")

    def test_what_is_unsure_once_the_work_is_used_up(self):
        """Many '/' in one line that no other one ends are looked at in vain until the allowance is gone; what stands
        behind that place is unsure, what stands before it is not."""
        text = "ipcMain.on('before');" + "x = a ? /[ : 1;" * 3000 + "ipcMain.on('live')"
        _, records = self.js(text)
        self.assertEqual({r["key"]: r["coverage"] for r in records if r["kind"] == "desktop.ipc"},
                         {"before": "complete", "live": "partial"})
        code = desktop._Code("x = /[ab\n" * 3, [(0, 27)], lambda: None)
        self.assertEqual((code.doubts, code.work), ([None], 4 * 27 + 4096 - 3 * 4))
        code.work = 2
        self.assertIsNone(code.pattern(4, 27))
        self.assertEqual((code.doubts, code.work), ([4], 0))

    def test_a_comment_of_a_page_holds_no_script(self):
        page = ('<!-- <script src="dead.js"></script> --><!--[if IE]><script src="ie.js"></script><![endif]-->'
                '<!-- <script>ipcMain.on("dead")</script> --><!--><script src="a.js"></script><!---><script src="b.js">'
                '</script><!-- a -- b --><script>ipcMain.on("x"); /* <!-- */</script><script src="c.js"></script>'
                '<!-- <script src="end.js"></script>')
        _, records = self.app({"package.json": package(), "p.html": page, "a.js": "", "b.js": "", "c.js": ""})
        self.assertEqual(facts(records), [("ipc", "x")] + [("process", "renderer:" + n)
                                                           for n in ("a.js", "b.js", "c.js", "p.html")])

    def test_a_script_ends_with_its_page_part(self):
        _, records = self.app({"package.json": package(), "p.html": "<script>a = `</script><script>ipcMain.on('x')"
                               "</script><script>contextBridge.exposeInMainWorld('w', {a: 1,</script><script>b: 2})"})
        self.assertEqual(facts(records), [("exposed-api", "w.a"), ("ipc", "x"), ("process", "renderer:p.html")])
        self.assertEqual(one(records, "desktop.exposed-api")["limitations"], [desktop.CUT_OBJECT, desktop.ODD_PAGE])

    def test_the_whole_name_before_a_colon(self):
        for text in ('args = { "no-sandbox": false }', "args = { 'x-contextIsolation': !1 }", "z = [b ? sandbox:!1, 2]",
                     'z = [b ? "sandbox" : !1, 2]', "args = { 'sandbox\": false }", "args = { sandbox\": false }",
                     "args = { \"sandbox': false }", "args = { a.sandbox: false }", "switch (a) { case sandbox: false }",
                     "x = { 'webPreferences': 1, \"no-webPreferences\": { preload: 'p.js' } }",
                     "x = a ? webPreferences: { preload: 'p.js' }", "registerSchemesAsPrivileged([{ colorscheme: 'dark' }])",
                     "registerSchemesAsPrivileged([{ 'color-scheme': 'dark' }, { b: c ? scheme : 'dark' }])"):
            with self.subTest(text=text):
                self.assertEqual(facts(self.js(text, **{"p.js": ""})[1]), [])
        for text in ("{ sandbox: false }", "{ a, sandbox: false }", "{ // why\n 'sandbox' : false }",
                     "{ a: 1, /* { */ /* x */\n \"sandbox\": false }", "/* x */ sandbox: false", "sandbox: false"):
            with self.subTest(text=text):
                self.assertEqual(facts(self.js(text)[1]), [("setting", "sandbox")])
        self.assertEqual(facts(self.js("sandbox: false /* " + "why " * 200 + "*/ }")[1]), [("setting", "sandbox")])
        self.assertEqual(facts(self.js("a = {sandbox: false /* why */ || b}")[1]), [])

    def test_objects_that_are_easy_to_misread(self):
        for text, names in (("{ n: x++ / 2, lost: y / 3, z: 1 }", ["n", "lost", "z"]),
                            ("{ real: function(s){ if (s) /\"/.test(s); }, two: 2, k: \"}, fake: 1, x: \\\"\" }",
                             ["real", "two", "k"]),
                            ("{ h: typeof /,x:/, last: 1 }", ["h", "last"]),
                            ("{ first: 1, h: void /,x:/ }", ["first", "h"])):
            with self.subTest(text=text):
                _, records = self.js(f"contextBridge.exposeInMainWorld('a', {text}); ")
                self.assertEqual(keys(records, "desktop.exposed-api"), sorted("a." + n for n in names))
                for r in records:
                    if r["kind"] == "desktop.exposed-api":
                        self.assertEqual((r["coverage"], r["limitations"]), ("partial", [desktop.UNSURE]))
        cov, records = self.js("contextBridge.exposeInMainWorld('a', { ab\\u0063: 1, \\u0061: 2, ok: 3 });")
        self.assertEqual((keys(records, "desktop.exposed-api"), cov["notes"]),
                         (["a.ok"], [desktop.LEFT["built"].format(2)]))
        _, records = self.js("registerSchemesAsPrivileged([{ scheme: 'a', b: c++ / 2 / 1 }])")
        self.assertEqual(one(records, "desktop.protocol")["coverage"], "partial")


# ------------------------------------------------------------------------------------------------ privacy

PASSWORD = "Planted" + "Pass" + "word77"
SECRETS = dict(FT.SECRETS, **{"url-password": "https" + "://svc:" + PASSWORD + "@" + "db.example.test"})
PEM_LINE = next(line for line in SECRETS["private-key"].split("\n") if "-----" not in line)


# credentials no pattern of the engine knows, as they stand in a name
CREDENTIALS = [form.replace("PW", PASSWORD) for form in (
    "mysql://root:PW" + "@localhost/db", "root:PW" + "@10.0.0.5", "login?token=PW", "password=PW", "sid=PW;a",
    "https://h.example.test/x?token=PW", "/api;jsessionid=PW", "redis://u:PW" + "@cache", "ftp://u:PW" + "@host/m.js",
    "redis://:PW" + "@cache", "x%3Fa%3DPW", "root%3APW%40db", "root%253APW%2540db", "/a%3bs%3dPW", "/a?PW", "/a#PW",
    "a b=PW", "lib/root:PW" + "@h/../m.js", "?a[b]=PW", "http://h.example.test/#PW")]


def pieces(name):
    """What of a secret must never be stored: a private key's body line, else the whole value and its tail."""
    if name == "private-key":
        return [PEM_LINE]
    if name == "url-password":
        return [PASSWORD]
    value = SECRETS[name].split(" ")[-1]
    return [value, value[-12:]]


class PrivacyTest(Project):
    def positions(self, secret):
        """Files with a secret in every place a name can stand."""
        js = json.dumps(secret)[1:-1]
        q = "`" if "\n" in secret else "'"
        script = "\n".join([
            f"ipcMain.on({q}{secret}{q});", f"ipcRenderer.send({q}a:{secret}{q});",
            f"contextBridge.exposeInMainWorld({q}{secret}{q}, {{ a: 1 }});",
            f"contextBridge.exposeInMainWorld('w', {{ '{js}': 1, ok: 2 }});",
            f"app.setAsDefaultProtocolClient({q}{secret}{q});",
            f"protocol.registerSchemesAsPrivileged([{{ scheme: {q}{secret}{q} }}]);",
            window(f"preload: {q}{secret}{q}"), window(f"preload: path.join(__dirname, {q}{secret}{q}, 'p.js')"),
            f"nodeIntegration: true, /* {secret} */ x; ipcMain.on('beside'); // {secret}",
            f"require('electron-updater/{js}')"])
        flat = "x" if PASSWORD in secret else secret.replace("\n", " ").replace("/", "_")  # no pattern knows it there
        return {"package.json": json.dumps({"name": secret, "version": secret, "main": secret,
                                            "dependencies": {secret: "1", "good": secret}}),
                "m.js": script, f"{flat[:200]}.js": "ipcMain.on('named')",
                "p.html": f'<script src="{secret}"></script><script src="x.js?k={secret}"></script><p>{secret}</p>'
                          f"<script>{script}</script>", f"{flat[:200]}.html": "<p>"}

    def assertClean(self, name):
        text = self.stored()
        for piece in pieces(name):
            self.assertNotIn(piece, text, name)
            self.assertNotIn(json.dumps(piece)[1:-1], text, name)

    def test_every_secret_in_every_name_position(self):
        for name, secret in SECRETS.items():
            forms = [secret] + [f"{a}{sep}{secret}{sep}{b}" for sep in "-. " for a, b in (("pre", "post"),)]
            for i, form in enumerate(forms):
                with self.subTest(name=name, form=i):
                    files = self.positions(form)
                    self.assertTrue(any(pieces(name)[-1] in t for t in files.values()))
                    cov, records = self.app(files)
                    self.assertClean(name)
                    self.assertIn("beside", keys(records, "desktop.ipc"))
                    self.assertIn("w.ok", keys(records, "desktop.exposed-api"))
                    found = [r for r in records if r["kind"] == "secret.embedded"]
                    self.assertTrue({f"{name}@m.js", f"{name}@p.html"} <= {r["key"] for r in found})
                    self.assertTrue(any("credential-like string" in n for n in cov["notes"]))
                    self.assertEqual(keys(records, "desktop.protocol"), [])
        with self.assertRaises(AssertionError):  # a positive control: the search finds a stored one
            (self.root / ".blueprint/planted.txt").write_text(PEM_LINE, encoding="utf-8")
            self.assertClean("private-key")

    def test_every_credential_that_no_pattern_knows(self):
        for form in CREDENTIALS:
            with self.subTest(form=form):
                files = self.positions(form)
                self.assertTrue(all(PASSWORD in files[n] for n in ("package.json", "m.js", "p.html")))
                cov, records = self.app(files)
                self.assertNotIn(PASSWORD, self.stored())
                self.assertIn("beside", keys(records, "desktop.ipc"))
                self.assertEqual(set(keys(records, "desktop.exposed-api")), {"w.ok"})
                self.assertEqual((keys(records, "desktop.protocol"), keys(records, "desktop.package")), ([], []))
                self.assertTrue(any("credential-like string" in n for n in cov["notes"]))
        for doc in ({"version": "1-root:x" + "@h"}, {"version": "b=c"}, {"dependencies": {"root:x" + "@h": 1}},
                    {"main": "a=b.js"}, {"name": "root:x", "version": "1"},
                    {"name": "root:x", "version": "h.example.test"}):
            cov, records = self.app({"package.json": json.dumps(dict({"name": "a"}, **doc))})
            self.assertEqual(cov["notes"][0] if len(cov["notes"]) == 1 else cov["notes"][-1],
                             desktop.LEFT["secret"].format(1), doc)
            self.assertEqual(keys(records, "desktop.process"), [])
            self.assertNotIn("root:x", str(records))

    NAMED = {"=": "&equals;", ":": "&colon;", "@": "&commat;", "?": "&quest;", "%": "&percnt;", "/": "&sol;", "&": "&amp;"}

    def spellings(self, text):
        """text written with HTML entities and %XX in the ways that take one to three steps to read."""
        signs = [i for i, c in enumerate(text) if c in self.NAMED] or [0]

        def each(form, places):
            return "".join(form(c) if i in places else c for i, c in enumerate(text))
        out = [each(form, places) for places in (signs, [0], range(len(text))) for form in (
            lambda c: f"&#{ord(c)};", lambda c: f"&#x{ord(c):x};", lambda c: f"&#X000{ord(c):X};", lambda c: f"&amp;#{ord(c)};",
            lambda c: f"&#38;#{ord(c)};", lambda c: f"&amp;amp;#{ord(c)};", lambda c: f"%26%23{ord(c)};", lambda c: f"&#37;{ord(c):02X}",
            lambda c: f"&percnt;{ord(c):02x}", lambda c: f"&amp;percnt;{ord(c):02x}", lambda c: f"%26percnt;{ord(c):02x}")]
        if signs != [0]:
            out += [each(lambda c: self.NAMED[c], signs), each(lambda c: "&amp;" + self.NAMED[c][1:], signs),
                    each(lambda c: "%26" + self.NAMED[c][1:], signs)]
        return out

    def test_a_credential_written_with_entities(self):
        aws = FT.SECRETS["aws-key"]
        for secret in (aws, "password=" + PASSWORD, "root:" + PASSWORD + "@10.0.0.5", "login?token=" + PASSWORD,
                       "https://svc:" + PASSWORD + "@db.example.test/m.js"):
            for form in self.spellings(secret) + [
                    "&#65" + aws[1:].replace("I", "&#73;"), "&#6%35;" + aws[1:]] * (secret is aws):  # the last: only %XX first
                self.assertNotIn(secret, form)
                self.assertTrue(desktop._unfit(form), form)
        for secret in (aws, "password=" + PASSWORD, "root:" + PASSWORD + "@10.0.0.5"):
            forms = self.spellings(secret)
            for form in forms[:11] + forms[33:]:
                with self.subTest(form=form):
                    script = "\n".join([
                        f"ipcMain.on('{form}'); ipcRenderer.send('a {form}'); ipcMain.on('beside');",
                        f"contextBridge.exposeInMainWorld('{form}', {{ a: 1 }});",
                        f"contextBridge.exposeInMainWorld('w', {{ '{form}': 1, ok: 2 }});",
                        window(f"preload: '{form}'"), window(f"preload: path.join(__dirname, '{form}', 'p.js')")])
                    cov, records = self.app({
                        "package.json": json.dumps({"name": form, "version": form, "main": form, "dependencies": {form: "1"}}),
                        "m.js": script, "p.html": f'<script src="{form}"></script><script>{script}</script>',
                        "q.html": f'<base href="{form}/"><script src="x.js"></script>'})
                    stored = self.stored()
                    self.assertNotIn(form, stored)
                    self.assertNotIn(PASSWORD, stored)
                    self.assertNotIn(aws[-12:], stored)
                    # of an address with a '#' a page keeps what stands before it: no credential
                    self.assertEqual([x for x in facts(records) if x[0] != "process"],
                                     [("exposed-api", "w.ok")] * 2 + [("ipc", "beside")] * 2)
                    self.assertEqual(keys(records, "desktop.package"), [])
        for name in ("root&#58;" + PASSWORD, "root&colon;" + PASSWORD, "root%3A" + PASSWORD):  # user:password@ with the key
            _, records = self.app({"package.json": json.dumps({"name": name, "version": "1"})})
            self.assertEqual(keys(records, "desktop.package"), [], name)
            self.assertNotIn(PASSWORD, self.stored())
        for doc in ("version", "main"):
            _, records = self.app({"package.json": json.dumps({"name": "a", doc: "password&#61;" + PASSWORD})})
            self.assertNotIn(PASSWORD, self.stored())
            self.assertEqual(len(keys(records, "desktop.package")), 1)

    def test_what_else_an_entity_hides(self):
        user, _, host = EMAIL.partition("@")
        for name in (user + "&#64;" + host, user + "&commat;" + host, user + "&amp;#64;" + host, "a&#8238;b", "a%E2%80%8Bb", "a&shyb"):
            cov, records = self.js(f"ipcMain.on('{name}')")
            self.assertEqual((facts(records), cov["notes"]), ([], [desktop.LEFT["built"].format(1)]), name)
        deep = "&" + "amp;" * 9 + "#65;b"  # it can not be read to its end
        self.assertTrue(desktop._unfit(deep))
        cov, records = self.js(f"ipcMain.on('{deep}')")
        self.assertEqual((facts(records), len(cov["notes"])), ([], 1))
        home = self.tmp / "ho" / "jordan7"
        home.mkdir(parents=True)
        with mock.patch("os.path.expanduser", return_value=str(home)):
            for form in self.spellings(home.as_posix())[:11]:
                cov, records = self.app({"package.json": json.dumps({"name": form, "version": "1", "dependencies": {form: "1"}}),
                                         "m.js": f"ipcMain.on('{form}/x'); ipcMain.on('see {form}/x')"})
                self.assertNotIn("jordan7", self.stored(), form)
                self.assertEqual((facts(records), keys(records, "desktop.package")), ([], []))
        names = ["Q&A", "a & b", "a&amp;b", "x&#45;y", "&#97;pp", "find&replace", "a&b;c", "&"]
        _, records = self.js("\n".join(f"ipcMain.on('{n}');" for n in names))
        self.assertEqual(keys(records, "desktop.ipc"), sorted(names))

    def test_a_main_and_a_name_that_may_not_be_stored(self):
        for doc, why in (({"main": "file:///x/m.js"}, "local"), ({"main": "http://h.example.test/m.js"}, "url"),
                         ({"main": "m.js? = y"}, "secret")):
            cov, records = self.app({"package.json": json.dumps(dict({"name": "a", "version": "1"}, **doc))})
            self.assertEqual((keys(records, "desktop.process"), cov["notes"]), ([], [desktop.LEFT[why].format(1)]), doc)
        _, records = self.app({"package.json": json.dumps({"name": "a", "version": "1",
                                                           "dependencies": {"/b?" + PASSWORD: "1", "/a": "1"}})})
        self.assertNotIn(PASSWORD, str(records))
        _, records = self.js("ipcMain.on('x:node_modules/y', f)")  # a channel, not a file of a dependency
        self.assertEqual(one(records, "desktop.ipc", "x:node_modules/y")["limitations"], [])

    def test_names_that_hold_no_credential_stay(self):
        names = ["user:created", "app:" + "@scope/x", "password:reset", "token", "a?b", "@scope/pkg", "x=", "a:b:c", "c#",
                 "a == b", "a = b", "50%", "a%zz", "app://window/open", "a" + "@b", "e: 5% off", "é:ü"]
        _, records = self.js("\n".join(f"ipcMain.on('{n}');" for n in names)
                             + "\ncontextBridge.exposeInMainWorld('session', {" + ", ".join(f"'{n}': 1" for n in names) + "})")
        self.assertEqual(keys(records, "desktop.ipc"), sorted(names))
        self.assertEqual(keys(records, "desktop.exposed-api"), sorted("session." + n for n in names))
        for r in records:
            if r["kind"] == "desktop.ipc":
                self.assertEqual(r["source"]["excerpt"], f"ipcMain.on('{r['key']}'")

    def test_what_the_excerpt_hides_is_in_no_key(self):
        cov, records = self.js("contextBridge.exposeInMainWorld('w', { session, 'planted': 1, ok: 2 });\n"
                               "ipcMain.on(`/a/${f(1)}/planted`); token = 'x' + ipcMain.on('planted');")
        self.assertEqual(facts(records), [("exposed-api", "w.ok"), ("exposed-api", "w.session")])
        self.assertNotIn("planted", self.stored())
        self.assertIn(desktop.LEFT["secret"].format(3), cov["notes"])

    def test_a_web_address_is_no_file_of_the_app(self):
        for url in ("https://h.example.test/m.js", "//h.example.test/m.js", "app://x/m.js"):
            cov, records = self.app({"package.json": package(main=url), "m.js": window(f"preload: '{url}'"),
                                     "p.html": f"<script src='{url}'></script>"})
            self.assertEqual(facts(records), [("process", "renderer:p.html")], url)
            local = url.startswith("//")  # of a computer, when Node reads it
            self.assertEqual(sorted(cov["notes"]), sorted([desktop.LEFT["url"].format(1 if local else 3)]
                                                          + [desktop.LEFT["local"].format(2)] * local))
            self.assertIsNone(one(records, "desktop.package")["data"]["main"])
        cov, records = self.app({"package.json": package(), "p.html": "<script src='data:text/javascript,1'></script>"})
        self.assertEqual((facts(records), cov["notes"]),
                         ([("process", "renderer:p.html")], [desktop.LEFT["url"].format(1)]))

    def test_a_name_with_a_character_that_is_not_seen(self):
        for c in ("\u202e", "\u200b", "\u2066", "\ufeff"):
            cov, records = self.app({
                "package.json": json.dumps({"name": "a", "version": "1" + c, "dependencies": {"x" + c: 1}}),
                "m.js": f"ipcMain.on('a{c}b'); contextBridge.exposeInMainWorld('w', {{ 'k{c}': 1 }}); "
                        + window(f"preload: '{c}.js'"), f"{c}.js": "", f"p{c}.html": ""})
            self.assertEqual(facts(records), [], ascii(c))
            self.assertIn(desktop.LEFT["built"].format(6), cov["notes"])

    def test_a_key_over_200_characters_is_left_out(self):
        world, member = "w" * 150, "m" * 60
        cov, records = self.js(f"contextBridge.exposeInMainWorld('{world}', {{ {member}a: 1, {member}b: 2, "
                               f"{member[:49]}: 3, {member[:50]}: 4 }})")
        self.assertEqual(keys(records, "desktop.exposed-api"), [world + "." + member[:49]])
        self.assertEqual(cov["notes"], [desktop.LEFT["long"].format(3)])
        folder = "/".join(["d" * 90] * 2) + "/"  # 182 characters
        cov, records = self.app({"package.json": package(main=folder + "x" * 14), folder + "x" * 14: "",
                                 folder + "p.html": f"<script src='{'a' * 9}'></script><script src='{'a' * 10}'></script>",
                                 folder + "pppp12.html": ""})
        self.assertEqual(keys(records, "desktop.process"), ["renderer:" + folder + "a" * 9, "renderer:" + folder + "p.html"])
        self.assertEqual(cov["notes"], [desktop.LEFT["long"].format(3)])
        cov, records = self.app({"package.json": json.dumps({"name": "n" * 100, "version": "1" * 100})})
        r = one(records, "desktop.package")
        self.assertEqual((r["key"], r["limitations"], cov["notes"]),
                         ("n" * 100, [desktop.LONG_VERSION], [desktop.LEFT["long"].format(1)]))
        self.assertEqual(len(one(self.app({"package.json": json.dumps({"name": "n" * 100, "version": "1" * 99})})[1],
                                 "desktop.package")["key"]), 200)

    def test_each_name_left_out_is_counted_once(self):
        k = FT.SECRETS["aws-key"]
        cases = [({"m.js": f"ipcMain.on('{k}')"}, "secret", 1), ({"m.js": window(f"preload: '{k}.js'")}, "secret", 1),
                 ({"p.html": f'<script src="{k}.js"></script>'}, "secret", 1),
                 ({"p.html": f'<script src="x.js?k={k}"></script>'}, "secret", 1), ({f"{k}.html": ""}, "secret", 1),
                 ({"m.js": "ipcMain.on('a\tb')"}, "built", 1),
                 ({"m.js": "ipcMain.on('a\x01b')", "p.html": "<script>ipcMain.on('a\tb')</script>"}, "built", 2),
                 ({"m.js": "contextBridge.exposeInMainWorld('" + k[:9] + "', { '" + k[9:] + "': 1 })"}, None, 0)]
        for files, why, count in cases:
            with self.subTest(files=str(files)[:60]):
                cov, records = self.app(dict(files, **{"package.json": package()}))
                left = [n for n in cov["notes"] if n in {t.format(count) for t in desktop.LEFT.values()}]
                self.assertEqual(left, [desktop.LEFT[why].format(count)] if why else [])
        for doc, why in (({"name": "a", "version": k}, "secret"), ({"name": "a", "main": k + ".js"}, "secret"),
                         ({"name": "a", "dependencies": {k: 1}}, "secret"), ({"name": "a", "main": "a\tb"}, "built"),
                         ({"name": "a", "main": "C:/x"}, "local"), ({"name": "a", "main": ".."}, "built")):
            cov, _ = self.app({"package.json": json.dumps(doc)})
            self.assertIn(desktop.LEFT[why].format(1), cov["notes"], doc)

    def test_a_secret_split_between_two_names(self):
        head, body, tail = FT.SECRETS["jwt"].split(".")
        cov, records = self.js(f"contextBridge.exposeInMainWorld('{head}.{body}', {{ '{tail}': 1, ok: 2 }});\n"
                             f"contextBridge.exposeInMainWorld('{head}', {{ '{body}.{tail}': 1 }});")
        self.assertNotIn(tail, self.stored())
        self.assertEqual(keys(records, "desktop.exposed-api"), [f"{head}.{body}.ok"])  # a payload is no credential
        self.assertIn(desktop.LEFT["secret"].format(2), cov["notes"])

    def test_a_secret_an_escape_hides_is_counted_and_left_out(self):
        secret = FT.SECRETS["aws-key"]
        hidden = f"\\u{ord(secret[0]):04x}" + secret[1:]
        _, records = self.app({"package.json": '{"name":"a","version":"1","description":"' + hidden + '","main":"'
                                               + hidden + '","dependencies":{"' + hidden + '":1,"b":1}}'})
        self.assertEqual(one(records, "secret.embedded")["data"], {"count": 3})
        self.assertEqual(one(records, "desktop.package")["data"], {"main": None, "dependencies": ["b"]})
        self.assertNotIn(secret[1:], self.stored())

    def test_a_name_beside_a_secret_stays(self):
        _, records = self.js("ipcMain.on('ok'," + FT.SECRETS["aws-key"] + ")")
        self.assertEqual((keys(records, "desktop.ipc"), len(keys(records, "secret.embedded"))), (["ok"], 1))

    def test_a_name_inside_a_longer_secret(self):
        body = SECRETS["private-key"].split("\n")
        text = "\n".join(body[:1] + ["ipcMain.on('inside'); sandbox: false,"] + body[1:]) + "\nipcMain.on('after')"
        _, records = self.js(text)
        self.assertEqual(keys(records, "desktop.ipc"), ["after"])
        for r in records:
            self.assertNotIn(PEM_LINE, str(r))
        doc = json.dumps({"name": "a", "version": "1", "k": body[0], "main": "inside.js", "z": "\n".join(body[1:])})
        _, records = self.app({"package.json": doc})
        self.assertNotIn("inside", self.stored().replace("ipcMain", ""))

    def test_secrets_are_stored_whatever_the_end_of_a_file(self):
        secret = FT.SECRETS["aws-key"]
        _, records = self.app({"package.json": '{"k": "' + secret + '", ', "m.js": f"'{secret}{secret}' '{secret}'"})
        self.assertEqual(keys(records, "secret.embedded"), [embedded("m.js"), embedded("package.json")])
        r = one(records, "secret.embedded", embedded("package.json"))
        self.assertEqual((r["claim"], r["data"]),
                         ("A credential-like string (aws-key) is embedded in package.json.", {"count": 1}))
        blob = FA.asar_bytes({"package.json": package(), "a.js": f"var k = '{secret}'; ipcRenderer.send('x')",
                              "b.js": "ipcMain.on('y')"})[0]
        path = self.put("stop.asar", blob)
        real, stop = jsscan.analyze, safety.Stop("time-limit")
        with mock.patch.object(jsscan, "analyze", side_effect=stop):
            cov, records, _ = run_lane(path)
        self.assertEqual((keys(records, "secret.embedded"), cov["stoppedBy"]), ([embedded("a.js")], "time-limit"))
        self.assertIn(desktop.STOPPED, cov["notes"])
        with mock.patch.object(jsscan, "analyze", side_effect=stop):
            cov, _, _ = run_lane(FA.make_asar(self.tmp / "in/m.asar", {"m.js": ""}))
        self.assertIn(desktop.STOPPED, cov["notes"])
        self.assertIs(real, jsscan.analyze)

    def test_excerpts_hold_the_match_only(self):
        _, records = self.js("/* Jane Roe */ ipcMain.on('x', () => { token = 'canary1'; }); y = 'canary2';\n"
                             "contextBridge.exposeInMainWorld('w', { a: 'canary3' /* canary4 */ });\n"
                             + window("preload: 'canary5' ? join(__dirname, 'p.js') : 1, sandbox: false, u: 'canary6'")
                             + "autoUpdater.setFeedURL('https://x.test/canary7');\n"
                             "protocol.registerSchemesAsPrivileged([{ x: 'canary8', scheme: 's' }]);"
                             " ipcMain.on(`k:${canary9()}`)", **{"p.js": ""})
        self.assertEqual(len([r for r in records if r["source"]["path"] == "m.js"]), 7)
        text = "\n".join(str(r["source"]["excerpt"]) for r in records)
        for word in ("Jane", "canary1", "canary2", "canary3", "canary4", "canary5", "canary6", "canary7", "canary8", "canary9"):
            self.assertNotIn(word, text)

    def test_addresses_and_paths_are_not_names(self):
        cov, records = self.js(f"ipcMain.on('{EMAIL}'); ipcMain.on('C:/Work/x'); ipcMain.on('file:///x');"
                               "ipcMain.on('D|/x'); ipcMain.on('a\\\\b'); ipcMain.on('ab/c'); ipcMain.on('c:d'); ipcMain.on('1:/d')")
        self.assertEqual(keys(records, "desktop.ipc"), ["1:/d", "ab/c", "c:d"])
        self.assertEqual(sorted(cov["notes"]), sorted([desktop.LEFT["built"].format(1), desktop.LEFT["local"].format(3)]))
        self.assertNotIn(EMAIL, self.stored())

    def test_no_folder_of_this_machine_is_stored(self):
        for i, folder in enumerate((self.root, Path(tempfile.gettempdir()), Path.home())):
            if not folder.drive and len(folder.parts) < 3:  # /tmp, /root (not C:/Temp): engine rule D, they name no machine
                self.assertFalse(evidence.machine_path(self.root, folder.as_posix() + "/x"))
                continue
            for form in (folder.as_posix(), str(folder), folder.as_posix().upper()):
                quoted = form.replace("\\", "\\\\")
                text = (f"ipcMain.on('{quoted}/x'); ipcMain.on('see {quoted}/x'); "
                        f"contextBridge.exposeInMainWorld('{quoted}/w', {{ a: 1 }}); "
                        f"contextBridge.exposeInMainWorld('w', {{ '{quoted}/k': 1 }}); "
                        + window(f"preload: '{quoted}/p.js'"))
                self.app({"package.json": json.dumps({"name": form + "/n", "main": form + "/m.js",
                                                      "dependencies": {form + "/d": 1}}),
                          "m.js": text, "p.html": f'<script src="{form}/s.js"></script><script>{text}</script>'})
                machine = machine_strings(self.tmp, self.root)
                found = leaks(self.stored(), machine)
                self.assertEqual(found, [], f"{i} {form}")
        self.assertTrue(leaks(self.stored() + str(self.root), machine_strings(self.root)))

    def test_a_path_that_shows_only_when_it_is_decoded_or_joined(self):
        """On every system: what is looked at is the final path, and each step on the way to it."""
        def pct(path, times=1):
            for _ in range(times):
                path = "".join(c if c.isalnum() else "".join(f"%{b:02X}" for b in c.encode()) for c in path)
            return path

        def entities(path):
            return "".join(c if c.isalnum() else f"&#{ord(c)};" for c in path)
        folders = ["/ho" + "me/jordan7/proj", "/Us" + "ers/jordan7/proj", "C:/Us" + "ers/jordan7/proj", "//srv/jordan7/x",
                   "D:\\jordan7\\x", "\\\\srv\\jordan7", "file:///ho" + "me/jordan7", "/C:/Us" + "ers/jordan7"]
        home = self.tmp / "ho" / "jordan7"
        home.mkdir(parents=True)
        with mock.patch("os.path.expanduser", return_value=str(home)):
            for folder in folders + [home.as_posix(), str(home)]:
                forms = [pct(folder), pct(folder, 2), pct(folder, 3), pct(folder, 5), entities(folder),
                         entities(pct(folder)), folder.replace("jordan7", "jordan7%20x"), " " + folder,
                         folder.replace("/", "&#x2F;").replace("\\", "&#92;"), "./" + pct(folder)]
                for form in forms:
                    with self.subTest(form=form):
                        cov, records = self.app({"package.json": package(), "p.html": f'<script src="{form}/a.js"></script>'})
                        self.assertNotIn("jordan7", self.stored())
                        self.assertEqual(keys(records, "desktop.process"), ["renderer:p.html"])
                        self.assertEqual(len(cov["notes"]), 1)
                        self.assertIn(cov["notes"][0], (desktop.LEFT["local"].format(1), desktop.LEFT["url"].format(1)))
                        r = one(records, "desktop.process")
                        if cov["notes"][0] == desktop.LEFT["local"].format(1):
                            self.assertEqual((r["coverage"], r["limitations"]), ("partial", [desktop.STRAY_SCRIPT]))
                for text in (f"ipcMain.on('{pct(folder)}/x')", f"ipcMain.on('see {pct(folder, 2)}/x')"):
                    if home.as_posix() in (folder, folder.replace("\\", "/")):
                        self.js(text)
                        self.assertNotIn("jordan7", self.stored(), text)
            for value in ("path.join('C:', 'Users', 'jordan7', 'p.js')", "path.resolve(__dirname, 'C:', 'jordan7', 'p.js')",
                          "path.join('.', '/Users" + "/jordan7/p.js')", "path.join('', '/home" + "/jordan7', 'p.js')",
                          "path.join('./.', '/jordan7/p.js')", "'.//jordan7/p.js'", "path.join(__dirname, 'c:', 'jordan7')",
                          "path.join('file:', '', '', 'jordan7', 'p.js')", "path.join('C%3A', 'jordan7', 'p.js')",
                          "path.join(__dirname, '../../..', 'jordan7/p.js')", "'%2Fhome%2Fjordan7/p.js'",
                          "path.join('https:', '//jordan7/p.js')", "path.join('user:jordan7', '@h/p.js')"):
                with self.subTest(value=value):
                    cov, records = self.js("ipcMain.on('x');" + window("preload: " + value))
                    self.assertNotIn("jordan7", self.stored())
                    self.assertEqual((keys(records, "desktop.process"), len(cov["notes"])), ([], 1))
            for value in ("&#47;home/jordan7/q.js", "%26sol;home/jordan7/q.js", "&sol;home/jordan7/q.js"):  # entities alone
                with self.subTest(value=value):
                    cov, records = self.js("ipcMain.on('x');" + window(f'preload: "{value}"'))
                    self.assertNotIn("jordan7", self.stored())
                    self.assertEqual((keys(records, "desktop.process"), len(cov["notes"])), ([], 1))
                    cov, records = self.app({"package.json": package(), "p.html": f'<script src="{value}"></script>'})
                    self.assertNotIn("jordan7", self.stored())
                    self.assertEqual(one(records, "desktop.process")["limitations"], [desktop.STRAY_SCRIPT])
            for main in (".//jordan7/m.js", "./C:/jordan7/m.js", "./file:/jordan7/m.js", "../../jordan7/m.js", "C:jordan7/m.js",
                         "%2Fhome%2Fjordan7%2Fm.js", ".\\\\jordan7\\m.js", "/jordan7/m.js", "C:/jordan7/m.js"):
                with self.subTest(main=main):
                    cov, records = self.app({"package.json": json.dumps({"name": "a", "version": "1", "main": main})})
                    self.assertNotIn("jordan7", self.stored())
                    r = one(records, "desktop.package")
                    self.assertEqual((keys(records, "desktop.process"), len(cov["notes"]), r["coverage"], r["limitations"]),
                                     ([], 1, "partial", [desktop.STRAY_MAIN]))
            self.js("ipcMain.on('jordan7')")  # it is found where it is stored
            self.assertIn("jordan7", self.stored())

    def test_a_script_named_from_the_root_counts_when_the_app_has_it(self):
        files = {"package.json": package(), "ui/p.html": "<script src='/assets/a.js'></script><script src='/gone.js'></script>"
                 "<script src=' d.js '></script>\n<script src='b&amp;c.js'></script>",
                 "assets/a.js": "", "ui/b&c.js": "", "ui/d.js": ""}
        cov, records = self.app(files)
        self.assertEqual(keys(records, "desktop.process"), ["renderer:assets/a.js", "renderer:ui/b&c.js", "renderer:ui/d.js",
                                                            "renderer:ui/p.html"])
        self.assertEqual(cov["notes"], [desktop.LEFT["local"].format(1)])
        self.assertEqual(one(records, "desktop.process", "renderer:ui/b&c.js")["source"]["excerpt"], "<script src='")

    def test_the_studied_folder_is_no_name(self):
        target = self.tmp / "in/own app"
        self.put("own app/resources/app/package.json", package())
        self.put("own app/resources/app/m.js", f"ipcMain.on('see {target.as_posix()}/x'); ipcMain.on('ok')")
        other = "/nowhere/at-all"  # the home and the temp folder of this machine may hold the target: not here
        with mock.patch.object(tempfile, "gettempdir", return_value=other), \
                mock.patch("os.path.expanduser", return_value=other), \
                mock.patch.dict("os.environ", {"TEMP": "", "TMP": ""}):
            cov, records, _ = run_lane(target)
        self.assertEqual((keys(records, "desktop.ipc"), cov["notes"]), (["ok"], [desktop.LEFT["local"].format(1)]))

    def test_nothing_of_the_target_folder_is_stored(self):
        FA.make_asar(self.tmp / "in/app/resources/app.asar", FA.ELECTRON_FILES, unpacked=["preload.js"])
        self.put("app/resources/app/package.json", "{")
        self.study(self.tmp / "in/app")
        self.study(self.tmp / "in/app/resources/app.asar")
        self.assertEqual(leaks(self.stored(), machine_strings(self.tmp, self.root, self.tmp / "in/app")), [])

    def test_the_same_bytes_give_the_same_evidence(self):
        files = dict(FA.ELECTRON_FILES, **{k: v for k, v in self.positions(FT.SECRETS["slack"]).items()
                                           if k != "package.json"})
        out = []
        for name, order in (("one", sorted(files)), ("two", sorted(files, reverse=True))):
            for rel in order:
                self.put(f"{name}/app/resources/app/{rel}", files[rel])
            root = self.project(name)
            FA.make_asar(self.tmp / "in" / name / "app/resources/app.asar", files, unpacked=["preload.js"])
            self.study(self.tmp / "in" / name / "app", root=root, sid="S-same")
            out.append((root / ".blueprint/studies/S-same/evidence.jsonl").read_bytes())
        self.assertEqual(out[0], out[1])
        self.assertGreater(len(out[0]), 5000)


# ------------------------------------------------------------------------------------------------ hostile inputs

_L = [('"', "a", '"'), ("'", "a", "'"), ("`", "a", "`")]
# every regex of both modules: name -> (literal prefix, filler of its class, terminator)
REGEX_CASES = {
    "desktop._IPC": [("ipcMain", " ", ".on("), ("ipcMain.on(", " ", '"'), ('ipcMain.on("', "a", '"')],
    "desktop._EXPOSE": [("contextBridge", " ", "."), ("contextBridge.exposeInMainWorld(", " ", '"'),
                        ('contextBridge.exposeInMainWorld("', "a", '"')],
    "desktop._SETTING": [("sandbox", " ", ":"), ("sandbox:", " ", "false")],
    "desktop._BRIDGE": [("contextBridge", " ", "."), ("contextBridge.exposeInMainWorld", " ", "(")],
    "desktop._CLIENT": [("setAsDefaultProtocolClient(", " ", '"'), ('setAsDefaultProtocolClient("', "a", '"')],
    "desktop._PRIVILEGED": [("registerSchemesAsPrivileged", " ", "(["), ("registerSchemesAsPrivileged(", " ", "[")],
    "desktop._SCHEME": [("scheme", " ", ":"), ('scheme:"', "a", '"')],
    "desktop._UPDATER": [("from", " ", '"'), ("require", " ", "("), ('from"electron-updater/', "a", '"')],
    "desktop._FEED": [("autoUpdater", " ", "."), ("autoUpdater.setFeedURL", " ", "(")],
    "desktop._PREFERENCES": [("webPreferences", " ", ":"), ("webPreferences:", " ", "{")],
    "desktop._LITERAL": _L,
    "desktop._INTERPOLATION": [("${", "a", "}")],
    "desktop._TOKEN": _L + [("<!--", "a", "/"), ("(", " ", ")")],
    "desktop._EOL": [("a", "a", "\n")],
    "desktop._JUMP": [("(", "a", ")")],
    "desktop._CHOICE": [("?", "a", ":"), ("|", "|", "|")],
    "desktop._TEMPLATE": _L,
    "desktop._PATTERN": [("[", "a", "]")],
    "desktop._QUOTED": _L,
    "desktop._TAG": [("<", "a", ">"), ("</", "/", "a"), ("<", "<", "!--")],
    "desktop._COMMENT_END": [("-", "-", ">"), ("--", "!", ">")],
    "desktop._TEXT_END": [("</script", "a", ">"), ("</", "/", "title>")],
    "desktop._SCRIPT_OPEN": [("<script", "a", ">")],
    "desktop._NAME_END": [("a", "a", "=")],
    "desktop._VALUE_END": [("a", "a", ">")],
    "asar._BAD_CHAR": [("a", "a", "/")],
    "asar._DRIVE": [("a", "a", ":")],
}
# shapes that would make a hand-written loop quadratic
HAND_CASES = ['contextBridge.exposeInMainWorld("a",{', 'contextBridge.exposeInMainWorld("a",{b:1})',
              'contextBridge.exposeInMainWorld("a",{b:/[', 'contextBridge.exposeInMainWorld("a"/*', "=/[", "webPreferences:{",
              'webPreferences:{preload:/["', 'ipcMain.on("a" /*', "registerSchemesAsPrivileged([", "`${`${", "sandbox:false/*",
              "if(a)/", "a++/[", "{webPreferences:{preload:" + "(" * 1000 + "'x'" + ")" * 1000 + "}},", "{,sandbox:false,/**/", "(", "`${", "/*", "'\n",
              "<script", "<script>", '<script src="a.js">', "<script src=a.js></script>", "<a b='", "<a b=''>", "<b>",
              "<!--", "<!-- --!>", "<title></style>", "<script><!--<script></script>", "<a ", "<svg><title/>", "<a b"]


def compiled():
    return {f"{module.__name__.rsplit('.', 1)[-1]}.{name}": value for module in (desktop, asar)
            for name, value in vars(module).items() if isinstance(value, re.Pattern)}


def words():
    """aaaa, aaab, ...: very many names of four letters."""
    return ("".join(w) for w in itertools.product("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", repeat=4))


class MemoryTest(Project):
    LONG = "/".join(["d" * 199] * 5) + "/"  # 1,000 characters

    def held(self, files):
        """(coverage, records, the most facts and the most characters of their names one file held, MiB at the peak)."""
        most, real = [], desktop._File.flush

        def flush(f, *args, **kw):
            facts = [parts for kept in f.facts.values() for parts in kept]
            most.append((max([len(kept) for kept in f.facts.values()], default=0),
                         sum(len(x) for x in {id(x): x for parts in facts for x in parts}.values())))
            return real(f, *args, **kw)
        path = self.put("m.asar", FA.asar_bytes(dict({"package.json": package()}, **files))[0])
        with mock.patch.object(desktop._File, "flush", flush):
            tracemalloc.start()
            try:
                cov, records, _ = run_lane(path)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        return cov, records, max(n for n, _ in most), max(n for _, n in most), peak / 2 ** 20

    def test_very_many_names_in_long_worlds(self):
        names, size = words(), 2 ** 20 - 300
        text = "".join(f"contextBridge.exposeInMainWorld('{chr(97 + i) * 190}',{{"
                       + ",".join(itertools.islice(names, size // 5)) + "});" for i in range(5))
        self.assertGreater(len(text), 0.99 * FIVE_MIB)
        cov, records, count, length, peak = self.held({"m.js": text})
        self.assertEqual(count, desktop.FACTS_MAX)
        self.assertLess(length, 1_000_000)
        self.assertLess(peak, 200)
        self.assertTrue(cov["truncated"])
        self.assertIn(desktop.LEFT["more"].format(5 * (size // 5) - desktop.FACTS_MAX), cov["notes"])
        for r in records:
            if r["kind"] == "desktop.exposed-api":
                self.assertEqual((r["coverage"], r["limitations"]), ("partial", [desktop.MORE]))

    def test_very_many_scripts_of_a_page_at_a_long_path(self):
        for folder, many in ((self.LONG, 194000), ("d/", 30000)):
            text = "".join(f"<script src={w}>" for w in itertools.islice(words(), many))
            cov, records, count, length, peak = self.held({folder + "p.html": text.replace(">", "></script>")[:FIVE_MIB]})
            self.assertLessEqual(count, desktop.FACTS_MAX)
            self.assertLess(length, 1_000_000)
            self.assertLess(peak, 200)
            self.assertTrue(any(n.startswith(("1", "2")) for n in cov["notes"]))
            self.assertEqual(len(keys(records, "desktop.process")), 0 if folder == self.LONG else 2000)

    def test_very_many_preload_scripts(self):
        text = "a({webPreferences:{" + "".join(f'preload:"{w}",' for w in words())[:FIVE_MIB - 100] + "}})"
        for folder in (self.LONG, ""):
            cov, _, count, length, peak = self.held({folder + "m.js": text})
            self.assertLessEqual(count, desktop.FACTS_MAX)
            self.assertTrue(cov["truncated"])
            self.assertTrue(any("places with facts were not kept" in n for n in cov["notes"]))
            self.assertLess(length, 1_000_000)
            self.assertLess(peak, 200)

    def test_the_facts_past_the_cap_are_counted(self):
        text = ("ipcMain.on('a'); ipcMain.on('b'); ipcMain.on('a'); ipcMain.on('c'); ipcMain.on('d'); ipcMain.on('a');"
                "contextBridge.exposeInMainWorld('w', { a, b, c, [d]: 1, e }); app.setAsDefaultProtocolClient('p');"
                "x = [{sandbox: false}, {webSecurity: false}]")
        with mock.patch.object(desktop, "FACTS_MAX", 2):
            cov, records = self.js(text, **{"n.js": "ipcMain.on('other')"})
        self.assertEqual(facts(records), [("exposed-api", "w.a"), ("exposed-api", "w.b"), ("ipc", "a"), ("ipc", "b"),
                                          ("ipc", "other"), ("protocol", "p"), ("setting", "sandbox"),
                                          ("setting", "webSecurity")])
        self.assertEqual((cov["notes"], cov["truncated"]), ([desktop.LEFT["more"].format(5)], True))
        for r in records:
            cut = r["key"] in ("w.a", "w.b", "a", "b")
            self.assertEqual((r["coverage"], desktop.MORE in r["limitations"]), ("partial" if cut else "complete", cut), r)
        with mock.patch.object(desktop, "FACTS_MAX", 4):
            cov, records = self.js("ipcMain.on('a'); ipcMain.on('b'); ipcMain.on('c'); ipcMain.on('d'); ipcMain.on('a')")
        self.assertEqual((len(facts(records)), cov["notes"], cov["truncated"]), (4, [], False))


class LinearTest(Project):
    BOUND = 10.0

    def test_every_regex_is_in_the_table(self):
        self.assertEqual(set(compiled()), set(REGEX_CASES))
        for path in OWN_SOURCES:  # no pattern is compiled anywhere but in those module constants
            tree = ast.parse(path.read_text(encoding="utf-8"))
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                     and isinstance(n.func.value, ast.Name) and n.func.value.id == "re"]
            constants = [n.value for n in tree.body if isinstance(n, ast.Assign)]
            for call in calls:
                self.assertEqual(call.func.attr, "compile")
                self.assertIn(call, constants)

    def test_every_regex_on_its_worst_cases(self):
        for name, rx in compiled().items():
            for prefix, filler, term in REGEX_CASES[name]:
                for i, text in enumerate(worst_cases(prefix, filler, term)):
                    started = time.monotonic()
                    for _ in safety.finditer(rx, text):
                        if name in ("desktop._LITERAL", "desktop._JUMP", "desktop._TEMPLATE", "desktop._PATTERN",
                                    "desktop._TOKEN", "desktop._EOL", "desktop._QUOTED", "desktop._CHOICE",
                                    "asar._BAD_CHAR",
                                    "asar._DRIVE"):
                            break
                    took = time.monotonic() - started
                    self.assertLess(took, self.BOUND, f"{name} {prefix!r} input {i}: {took:.1f} s")

    def test_whole_files_built_to_hurt(self):
        """The largest file the lane reads, through the whole lane, and how far it runs past a time limit."""
        for i, piece in enumerate(HAND_CASES):
            text = ('ipcMain.on("z");\n' + piece * (FIVE_MIB // len(piece) + 1))[:FIVE_MIB]
            name = "a.html" if i >= HAND_CASES.index("<script") else "a.js"
            path = FA.make_asar(self.tmp / "in" / f"{i}.asar", {"package.json": package(), name: text})
            for limit in (300, 1):
                with self.subTest(piece=piece[:30], limit=limit):
                    started = time.monotonic()
                    cov, _, _ = run_lane(path, {"timeLimit": limit})
                    took = time.monotonic() - started
                    self.assertLess(took, 60.0 if limit == 300 else 15.0, f"{took:.1f} s")
                    if limit == 300:
                        self.assertIsNone(cov["stoppedBy"])

    def test_very_many_scripts_of_a_page_take_seconds(self):
        """The page of 5 MiB that took ten seconds: 194,000 scripts below a folder of 1,000 characters."""
        text = "".join(f"<script src={w}>\n</script>" for w in itertools.islice(words(), 194000))
        self.assertGreater(len(text), 0.99 * FIVE_MIB)
        for base in ("", "<base href='" + "%62/" * 500 + "'>"):  # its folder is decoded once, not for each script
            path = self.put("s.asar", FA.asar_bytes({"package.json": package(), MemoryTest.LONG + "p.html": base + text})[0])
            started = time.monotonic()
            cov, _, _ = run_lane(path)
            self.assertLess(time.monotonic() - started, 10.0)
            self.assertEqual(cov["skipped"], {})
            self.assertIn(desktop.LEFT["more"].format(194000 - desktop.FACTS_MAX), cov["notes"])

    def test_a_header_with_very_many_entries(self):
        tree = {"files": {f"{i}.js": {"size": 0, "offset": "0"} for i in range(60000)}}
        started = time.monotonic()
        cov, _, _ = run_lane(self.put("wide.asar", raw_asar(tree)), {"timeLimit": 2})
        self.assertLess(time.monotonic() - started, 12.0)
        self.assertIn(cov["stoppedBy"], ("time-limit", "file-limit"))  # which one comes first is up to the machine

    def test_the_time_limit_is_looked_at_in_every_loop(self):
        def calls(files, **kw):
            count, real = [], safety.Budget.check_time
            with mock.patch.object(safety.Budget, "check_time", lambda self: count.append(1) or real(self)):
                run_lane(FA.make_asar(self.tmp / "in/c.asar", files), **kw)
            return len(count)
        base = calls({"m.js": ""})
        for text, name, more in (("ipcMain.on('x' + 1);" * 5120, "ipcMain", 9),
                                 ("contextBridge.exposeInMainWorld('w',{" + "a:1," * 500 + "})", "contextBridge", 499),
                                 ("webPreferences:{a:[" + "[]," * 5120 + "]}", "webPreferences", 9),
                                 ("webPreferences:{a:/" + "[]" * 5120 + "/}", "webPreferences", 4)):
            plain = calls({"m.js": text.replace(name, "x" * len(name))})  # the same text without the fact
            self.assertGreater(calls({"m.js": text}), plain + more, name)
        self.assertGreater(calls({"m.js": "".join(f"ipcMain.on('{i}');" for i in range(300))}), base + 599)
        self.assertGreater(calls({"p.html": "<script>1</script>" * 300}), base + 299)
        page = calls({"p.html": ""})
        self.assertGreater(calls({"p.html": "<b>" * 5120}), page + 18)
        self.assertGreater(calls({"p.html": "<a c='' " + "b " * 5120 + ">"}), page + 3)
        self.assertGreater(calls({"package.json": package(dependencies={str(i): 1 for i in range(2560)})}),
                           calls({"package.json": package()}) + 9)


TOKENS_TO_INSERT = [b"{", b"}", b"[", b"]", b'"', b"'", b"`", b"\\", b",", b":", b"(", b")", b"?", b"+", b"/", b"/*",
                    b"\x00", b"\xff", b"\n", b"null", b"true", b"-1", b"1e999", b"9" * 50, b"<script>", b"${", b"\\ud800",
                    b"[" * 3000, b'"files":', b'"link":"x"', b"..", b"webPreferences:{preload:", b"contextBridge"]


def mutate(rng, data, end=None):
    data = bytearray(data)
    for _ in range(rng.randint(1, 6)):
        i = rng.randrange(min(end or len(data), len(data)) + 1)
        j = min(len(data), i + rng.randint(1, 40))
        how = rng.randrange(5)
        if how == 0:
            data[i:j] = b""
        elif how == 1:
            data[i:i] = rng.choice(TOKENS_TO_INSERT)
        elif how == 2:
            data[i:j] = rng.choice(TOKENS_TO_INSERT)
        elif how == 3:
            data[i:i] = data[i:j]
        elif data:
            data[min(i, len(data) - 1)] = rng.randrange(256)
        if rng.random() < 0.02:
            del data[i:]
    return bytes(data)


class FuzzTest(Project):
    def test_1000_mutations_of_each_input(self):
        blob = FA.asar_bytes(FA.ELECTRON_FILES, {"renderer/renderer.js"}, {"l": "main.js"})[0]
        start = asar.read_header(blob)[1]
        raw = blob[16:16 + struct.unpack_from("<4I", blob)[3]]
        page = '<script src="a.js"></script><script>' + FA.ELECTRON_FILES["main.js"] + "</script>"
        makers = {
            "bytes": lambda rng: mutate(rng, blob),
            "header": lambda rng: mutate(rng, blob, 16),
            "json": lambda rng: FA._asar_assemble(None, blob[start:], raw=mutate(rng, raw)),
            "files": lambda rng: FA.asar_bytes({k: mutate(rng, v.encode()) for k, v in dict(
                FA.ELECTRON_FILES, **{"p.html": page}).items()})[0]}
        path = self.tmp / "in/m.asar"
        path.parent.mkdir()
        for name, make in makers.items():
            rng = random.Random("w2-d" + name)
            for n in range(1000):
                mutated = make(rng)
                path.write_bytes(mutated)
                with self.subTest(name=name, n=n):
                    run_lane(path)
                    try:
                        asar.resolve(mutated, "main.js", safety.Budget())
                    except (safety.Skip,) + safety.PARSE_ERRORS:
                        pass

    def test_mutated_studies_are_written(self):
        blob = FA.asar_bytes(FA.ELECTRON_FILES)[0]
        rng = random.Random("written")
        for n in range(30):
            study, _ = self.study(self.put("m.asar", mutate(rng, blob)))
            self.assertEqual(evidence.load_info(self.root, study["id"])[1], 0, n)


WRONG = [None, True, 0, -1, 1.5, "", "x", "://", "..", [], [1], [[{}]], {}, {"a": {"b": [None]}}, "\ud800", "\x00",
         "a" * 3000, 10 ** 40, "DEEP"]
DEEP = "[" * 100000 + "]" * 100000


def every_place(doc, path=()):
    """Every (path of keys) of a parsed document."""
    yield path
    children = doc.items() if isinstance(doc, dict) else enumerate(doc) if isinstance(doc, list) else ()
    for key, value in children:
        yield from every_place(value, path + (key,))


def with_value(doc, path, value):
    if not path:
        return value
    out = dict(doc) if isinstance(doc, dict) else list(doc)
    out[path[0]] = with_value(out[path[0]], path[1:], value)
    return out


def keys_read():
    """The field names both modules read, taken from their source."""
    found = set()
    for path in OWN_SOURCES:
        source = path.read_text(encoding="utf-8")
        found |= set(re.findall(r'(?:doc|entry|tree)\.get\("([A-Za-z]+)"', source))
        found |= set(re.findall(r'"([A-Za-z]+)" in entry', source)) | set(re.findall(r'\btext\("([a-z]+)"\)', source))
    return found


class WrongTypeSweepTest(Project):
    def test_every_field_with_every_type(self):
        self.assertTrue({"name", "version", "main", "dependencies", "files", "size", "offset", "unpacked", "link"}
                        <= keys_read())
        header = {"files": {"package.json": entry(2), "m.js": entry(5, "0", executable=True), "l": {"link": "m.js"},
                            "u.js": {"size": 3, "unpacked": True}, "d": {"files": {"x.js": entry()}}}}
        doc = {"name": "a", "version": "1", "main": "m.js", "dependencies": {"b": "1"}}
        seen, count = set(), 0
        for which, tree in (("header", header), ("package", doc)):
            for place in every_place(tree):
                seen.update(k for k in place if isinstance(k, str))
                for wrong in WRONG:
                    text = json.dumps(with_value(tree, place, wrong)).replace('"DEEP"', DEEP)
                    if which == "header":
                        blob = FA._asar_assemble(None, b"{}llo", raw=text.encode())
                    else:
                        blob = FA.asar_bytes({"package.json": text, "m.js": ""})[0]
                    with self.subTest(which=which, place=place, wrong=str(wrong)[:10]):
                        run_lane(self.put("w.asar", blob))
                    count += 1
        self.assertEqual(keys_read() - seen, set())
        self.assertGreater(count, 450)

    def test_older_commands_are_as_on_a_clean_project(self):
        launcher = isolated_launcher(LANE_FILES)
        hostile = FA.make_asar(self.tmp / "in/h/resources/app.asar",
                               dict(PrivacyTest.positions(self, FT.SECRETS["stripe-live"]), **{"é/bad.js": b"\x00"}))
        target = hostile.parents[1]
        self.put("h/resources/app/package.json", DEEP)
        results = []
        for name, studied in (("clean", False), ("dirty", True)):
            root = self.project(name)
            run = lambda *args, root=root: S.run_script(launcher, list(args) + ["--root", str(root)], root,
                                                        env=S.tool_env())
            run("render")
            if studied:
                done = run("study", "desktop", str(target), "--authorization", "I wrote this app myself")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue((root / ".blueprint/studies/S-h/study.json").is_file())
                self.assertNotIn(str(self.tmp), self.stored(root))
                done = run("evidence", "stale", "--target", str(target), "--study", "S-h", "--json")
                counts = json.loads(done.stdout)["data"]["studies"]["S-h"]
                self.assertEqual((counts["stale"], counts["missing"]), (0, 0))
                self.assertGreater(counts["fresh"], 5)  # unknown: a path that held a secret is stored without it
            out = []
            for args in (("status",), ("validate",), ("sync",), ("render",)):
                done = run(*args)
                out.append((args, done.returncode, done.stdout.replace(str(root), "ROOT"),
                            done.stderr.replace(str(root), "ROOT")))
            results.append(out)
        for clean, dirty in zip(*results):
            self.assertEqual(clean[:2], dirty[:2], dirty)
            if clean[0] != ("render",):  # the map counts studies, by design
                self.assertEqual(clean[2:], dirty[2:], clean[0])

    def test_cli_needs_a_statement_and_a_desktop_target(self):
        launcher = isolated_launcher(LANE_FILES)
        path = FA.make_asar(self.tmp / "in/app.asar", FA.ELECTRON_FILES)

        def run(*args):
            return S.run_script(launcher, list(args) + ["--json", "--root", str(self.root)], self.root,
                                env=S.tool_env())
        done = run("study", "desktop", str(path))
        self.assertEqual((done.returncode, json.loads(done.stdout)["error"]["code"]), (3, "not-authorized"))
        done = run("study", "desktop", str(self.put("a.txt", "x")), "--own")
        self.assertEqual((done.returncode, json.loads(done.stdout)["error"]["code"]), (1, "target-unsupported"))
        self.assertIn(desktop.FORMATS, json.loads(done.stdout)["error"]["message"])
        done = run("study", "desktop", str(path), "--own")
        self.assertEqual(done.returncode, 0, done.stdout)


class SourceTest(unittest.TestCase):
    def test_the_modules_never_run_load_or_write_anything(self):
        for path in OWN_SOURCES:
            source = path.read_text(encoding="utf-8")
            for bad in ("subprocess", "ctypes", "importlib", "git_ls_files", "extractall", "write_", "os.path",
                        "import os", "urllib", "socket"):
                self.assertNotIn(bad, source, f"{path.name}: {bad}")
            self.assertIsNone(re.search(r"(?<![\w.])(exec|eval|open|compile|__import__)\(", source), path.name)
            ast.parse(source, feature_version=(3, 10))

    def test_what_they_import(self):
        want = {"desktop": [("bp", ["evidence"]), ("bp.study", ["asar", "jsscan", "safety"])],
                "asar": [("bp.study", ["safety"])]}
        for path in OWN_SOURCES:
            imports = [n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                       if isinstance(n, ast.ImportFrom) and n.module.startswith("bp")]
            self.assertEqual([(n.module, sorted(a.name for a in n.names)) for n in imports], want[path.stem])


if __name__ == "__main__":
    unittest.main()
