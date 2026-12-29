"""The data lane (contract 6.8) and the compare lane (6.9): W2-DA.

Fixtures are synthetic (fixtures_text); every project lives in a temporary folder and the learning store is redirected
(support.tool_env). The timing table of 10.7 item 2 is the only test that looks at the clock.
"""
import argparse
import ast
import contextlib
import copy
import ctypes
import io
import json
import os
import plistlib
import py_compile
import random
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import tracemalloc
import types
import unittest
from pathlib import Path
from unittest import mock

import support as S
import fixtures_text as FT
import venv
from bp import core, evidence, install
from bp.core import BlueprintError
from bp.study import compare, datafiles, engine, safety
from bp.version import TOOL_VERSION
from test_evidence import JSON_VALUES, damaged, places
from test_package import program_start_problems

FIVE_MIB = 5 * 1024 * 1024
BS = chr(92)
MODULES = [S.PACKAGE / "study" / "datafiles.py", S.PACKAGE / "study" / "compare.py"]
PEM = FT.SECRETS["private-key"]


# The data lane reads a SQLite schema in a child process, which a mock or a patched limit of this process does not
# reach. The tests read in this process, with the child's program as a module (HELPER); the tests of the child
# (ChildProject) read as the lane does.
HELPER = types.ModuleType("schema_helper")
exec(compile(datafiles._HELPER, "<datafiles._HELPER>", "exec"), HELPER.__dict__)
_SCHEMA = datafiles._schema


def schema_here(path, budget):
    """datafiles._schema without another process."""
    budget.check_time()
    left = budget.limits["timeLimit"] - (budget.clock() - budget.started)
    return datafiles._result(HELPER.serve(path, left, budget.clock))


_IN_PROCESS = mock.patch.object(datafiles, "_schema", schema_here)


def setUpModule():
    _IN_PROCESS.start()


def tearDownModule():
    _IN_PROCESS.stop()


def walk_strings(text):
    """A value as it may sit in a file: raw and JSON-escaped."""
    return (text, json.dumps(text)[1:-1])


class TempProject(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="bp data é "))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "proj"
        (self.root / ".blueprint").mkdir(parents=True)
        (self.root / ".blueprint" / "blueprint.json").write_text(
            json.dumps({"version": 2, "app": {"name": "T"}, "files": []}), encoding="utf-8")
        env = mock.patch.dict(os.environ, {"APP_BLUEPRINT_HOME": S.TEST_STORE, "APP_BLUEPRINT_NO_CAPTURE": "1"})
        env.start()
        self.addCleanup(env.stop)

    def put(self, rel, data):
        p = self.tmp / "target" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p

    def study(self, target, sid="S-t", replace=False, own=True, **kw):
        return engine.run_study(self.root, "data", target, study_id=sid, own=own, replace=replace, lanes=[datafiles],
                                **kw)

    def records(self, sid="S-t"):
        return evidence.load(self.root, sid)

    def facts(self, sid="S-t"):
        return {(r["kind"], r["key"]): r["data"] for r in self.records(sid)}

    def keys(self, kind, sid="S-t"):
        return sorted(r["key"] for r in self.records(sid) if r["kind"] == kind)

    def cli(self, *args):
        return S.run_script(S.LAUNCHER, [str(a) for a in args] + ["--root", str(self.root)], self.root)

    def stored_text(self):
        out = []
        for p in sorted((self.root / ".blueprint").rglob("*")):
            if p.is_file():
                out.append(p.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(out)

    def sql(self, name, *statements):
        p = self.tmp / "target" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(p))
        try:
            for s in statements:
                con.execute(s)
            con.commit()
        finally:
            con.close()
        return p


def expected(facts):
    return {(k, key): d for k, v in facts["kinds"].items() for key, d in v.items()}


# ------------------------------------------------------------------------------------------------ every kind of 6.8

BUILDERS = {
    "app.db": FT.make_sqlite,
    "Info.plist": lambda p: FT.make_plist(p, "xml"),
    "binary.plist": lambda p: FT.make_plist(p, "binary"),
    "api.json": FT.make_openapi_json,
    "swagger.json": lambda p: FT.make_openapi_json(p, swagger=True),
    "api.yaml": FT.make_openapi_yaml,
    "crlf.yml": lambda p: FT.make_openapi_yaml(p, "crlf"),
    "schema.graphql": FT.make_graphql,
    "intro.json": lambda p: FT.make_graphql(p, True),
    "svc.proto": FT.make_proto,
}


class FixtureTest(TempProject):
    def test_every_kind_of_every_fixture_as_a_file_target(self):
        seen = set()
        for n, (name, build) in enumerate(BUILDERS.items()):
            path, facts = build(self.tmp / "one" / name)
            self.study(path, sid=f"S-f{n}")
            self.assertEqual(self.facts(f"S-f{n}"), expected(facts), name)
            seen.update(k for k, _ in self.facts(f"S-f{n}"))
            for r in self.records(f"S-f{n}"):
                self.assertEqual(r["source"]["path"], ".", name)
                self.assertEqual(r["source"]["digest"], core.proof_digest(path) if name == "none" else
                                 core.sha256_bytes(path.read_bytes()), name)
                self.assertEqual(r["by"].split("@")[0], "tool:data")
        self.assertEqual(seen, set(datafiles.KINDS))

    def test_a_folder_of_all_fixtures(self):
        for name, build in BUILDERS.items():
            build(self.tmp / "target" / name)
        self.put("README.md", "# nothing\n")
        self.put("package.json", '{"name": "x"}')
        study = self.study(self.tmp / "target")
        self.assertEqual(study["coverage"]["skipped"], {"unsupported": 2})
        self.assertEqual(study["coverage"]["filesScanned"], len(BUILDERS) + 2 - 1)  # README.md is only looked at
        for r in self.records():
            path = self.tmp / "target" / r["source"]["path"]
            self.assertEqual(r["source"]["digest"], core.proof_digest(path), r["source"]["path"])
            self.assertEqual(evidence.freshness(self.root, study, r, target=self.tmp / "target"), "fresh")

    def test_content_detection_beats_the_extension(self):
        src, facts = FT.make_sqlite(self.tmp / "a.db")
        self.put("hidden.json", src.read_bytes())
        plist, pfacts = FT.make_plist(self.tmp / "p", "binary")
        self.put("noext", plist.read_bytes())
        self.study(self.tmp / "target")
        self.assertEqual(self.keys("data.view"), ["open_items"])
        self.assertIn("ApiKey", self.keys("data.plist-key"))

    def test_text_that_mentions_plist_is_not_a_plist(self):
        self.put("api.json", json.dumps({"openapi": "3", "info": {"x": "<plist>"}, "paths": {"/a": {"get": {}}}}))
        self.study(self.tmp / "target")
        self.assertEqual(self.keys("data.endpoint"), ["GET /a"])

    def test_detect(self):
        for name, build in BUILDERS.items():
            path, _ = build(self.tmp / "d" / name)
            self.assertTrue(datafiles.detect(path), name)
        self.assertTrue(datafiles.detect(self.tmp / "d"))
        for name, data in (("x.db", b""), ("y.txt", b"hello"), ("z", b"<html><plist")):
            self.assertEqual(datafiles.detect(self.put(name, data)), name == "z", name)
        self.assertFalse(datafiles.detect(self.put("w.bin", b"a <plist")))
        self.assertTrue(datafiles.detect(self.put("W.JSON", b"")))
        with self.assertRaises(BlueprintError) as cm:
            self.study(self.put("y.txt", b"hello"))
        self.assertEqual(cm.exception.error, "target-unsupported")

    def test_the_variants_give_the_outcomes_of_6_2(self):
        ext = {"sqlite": "db", "plist": "plist", "openapi_json": "json", "openapi_yaml": "yaml", "graphql": "graphql",
               "proto": "proto"}
        n = 0
        for kind, suffix in ext.items():
            for variant in FT.VARIANTS[kind]:
                n += 1
                path = self.tmp / "v" / str(n) / f"f.{suffix}"
                _, facts = FT.make_variant(path, kind, variant)
                study = self.study(path.parent, sid=f"S-v{n}")
                allowed, skipped = facts["expect"]["skip"], list(study["coverage"]["skipped"])
                if variant == "deep" and kind == "openapi_json" and sys.version_info >= (3, 14):
                    allowed = allowed + ["unsupported"]  # that json reader parses 50,000 levels
                self.assertTrue((None in allowed and not skipped) or any(x in skipped for x in allowed),
                                (kind, variant, skipped, allowed))
                got = self.facts(f"S-v{n}")
                for key, data in expected(facts).items():
                    if key[0] == "secret.embedded":
                        key = (key[0], key[1].replace("@.", f"@f.{suffix}"))
                    self.assertEqual(got.get(key), data, (kind, variant, key))
                extra = [k for k in got if k[0] != "secret.embedded" and k not in expected(facts)]
                self.assertEqual(extra, [], (kind, variant))
                for limitation in facts.get("limitations", []):
                    self.assertTrue(any(limitation in r["limitations"] for r in self.records(f"S-v{n}")),
                                    (kind, variant, limitation))

    def test_a_replacement_byte_makes_records_partial(self):
        self.put("a.graphql", b"# \xff\ntype A { x: Int }\n")
        study = self.study(self.tmp / "target")
        [r] = self.records()
        self.assertEqual((r["coverage"], r["limitations"]), ("partial", [safety.UTF8_NOTE]))
        self.assertIn(safety.UTF8_NOTE, study["coverage"]["notes"])


# ------------------------------------------------------------------------------------------------ SQLite

class SqliteTest(TempProject):
    def test_no_row_value_and_no_path_anywhere(self):
        path, _ = FT.make_sqlite(self.tmp / "target" / "app.db")
        for target, sid in ((path, "S-file"), (self.tmp / "target", "S-dir")):
            r = self.cli("study", "data", target, "--id", sid, "--own", "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            text = self.stored_text() + r.stdout + r.stderr
            for bad in ("fixture-row-user", "SECRET-ROW-TITLE-fixture", "row-tag-fixture", FT.SECRETS["aws-key"]):
                for form in walk_strings(bad):
                    self.assertNotIn(form, text)
            for bad in (str(self.tmp), self.tmp.as_posix(), str(self.tmp.resolve())):
                for form in walk_strings(bad):
                    self.assertNotIn(form, self.stored_text())

    def test_the_scanner_of_the_row_check_can_fire(self):
        self.put("x.proto", "message row_tag_fixture {}")
        self.study(self.tmp / "target")
        self.assertIn("row_tag_fixture", self.stored_text())

    def test_a_broken_database_names_no_path(self):
        self.put("bad.db", datafiles.SQLITE_MAGIC + b"\x01" * 2000)
        r = self.cli("study", "data", self.tmp / "target", "--id", "S-t", "--own", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        study = json.loads(r.stdout)["data"]["study"]
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 1})
        self.assertEqual(study["coverage"]["notes"], ["the data lane did not read 1 file(s): malformed"])
        for bad in (str(self.tmp), self.tmp.as_posix(), "bad.db"):
            for form in walk_strings(bad):
                self.assertNotIn(form, self.stored_text())

    def test_opened_read_only_and_immutable_and_nothing_is_written(self):
        path, _ = FT.make_sqlite(self.tmp / "target" / ("a b#%é.db" if os.name == "nt" else "a b?#%é.db"))
        before, stamp = path.read_bytes(), path.stat().st_mtime_ns
        seen, real = [], sqlite3.connect

        def connect(*args, **kw):
            seen.append((args, kw))
            return real(*args, **kw)

        with mock.patch.object(sqlite3, "connect", connect):
            self.study(self.tmp / "target")
        [(args, kw)] = seen
        self.assertTrue(args[0].startswith("file:") and args[0].endswith("?mode=ro&immutable=1"), args[0])
        self.assertEqual(kw, {"uri": True})
        self.assertEqual(self.keys("data.view"), ["open_items"])
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (before, stamp))
        self.assertEqual([p.name for p in (self.tmp / "target").iterdir()], [path.name])

    def test_the_authorizer_lets_only_sqlite_master_be_read(self):
        path, _ = FT.make_sqlite(self.tmp / "a.db")
        con = sqlite3.connect(HELPER.uri(path), uri=True)
        self.addCleanup(con.close)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("CREATE TABLE z (a)")  # read-only by the URI alone
        con.set_authorizer(HELPER.authorizer)
        self.assertTrue(con.execute(HELPER.SCHEMA_QUERY).fetchall())
        for sql in ("SELECT name FROM users", "SELECT * FROM open_items", "SELECT upper(name) FROM sqlite_master",
                    "PRAGMA table_info(users)", "ATTACH 'x' AS y"):
            with self.assertRaises(sqlite3.DatabaseError, msg=sql):
                con.execute(sql).fetchall()

    def test_the_connection_is_set_up_defensively(self):
        path, _ = FT.make_sqlite(self.tmp / "target" / "a.db")
        log = []
        real = sqlite3.connect

        class Proxy:
            def __init__(self, con):
                object.__setattr__(self, "con", con)

            def __getattr__(self, name):
                attr = getattr(self.con, name)
                if callable(attr):
                    def call(*a):
                        log.append((name,) + tuple(x for x in a if isinstance(x, (str, int))))
                        return attr(*a)
                    return call
                return attr

            def __setattr__(self, name, value):
                setattr(self.con, name, value)

        with mock.patch.object(sqlite3, "connect", lambda *a, **k: Proxy(real(*a, **k))):
            self.study(path)
        for call in (("execute", "PRAGMA query_only=1"), ("execute", "PRAGMA trusted_schema=OFF"),
                     ("execute", "PRAGMA cell_size_check=ON"), ("set_progress_handler", datafiles.PROGRESS_STEP),
                     ("set_authorizer",), ("close",)):
            self.assertIn(call, log)

    def test_hostile_schema_text(self):
        secret = FT.SECRETS["github-token"]
        path = self.sql(
            "h.db",
            'CREATE TABLE "a""b\nc" ("x); DROP TABLE y; --" TEXT, [%s] INT, `q``r` DOUBLE PRECISION DEFAULT 5, '
            "/* , */ 'str col' VARCHAR ( 10 , 2 ) NOT NULL, -- , no\n z, gen INT AS (z + 1), "
            "CONSTRAINT c CHECK (z > 0), PRIMARY KEY (z), UNIQUE (z), CHECK (z < 9), FOREIGN KEY (z) REFERENCES t(a))"
            % secret,
            'CREATE TABLE "%s" (a)' % secret,
            'CREATE VIEW boom AS SELECT * FROM missing_table',
            "CREATE TABLE d (w TEXT DEFAULT 'default-value-fixture', v TEXT CHECK (v IN ('check-value-fixture')))",
            'CREATE INDEX "i;\'" ON d (w)')
        study = self.study(path)
        facts = self.facts()
        self.assertEqual(facts[("data.table", 'a"b c')]["columns"],
                         [{"name": "x); DROP TABLE y; --", "type": "TEXT"}, {"name": "q`r", "type": "DOUBLE PRECISION"},
                          {"name": "str col", "type": "VARCHAR ( 10 , 2 )"}, {"name": "z", "type": ""},
                          {"name": "gen", "type": "INT"}])
        self.assertEqual(sorted(k for kind, k in facts if kind == "data.table"), ['a"b c', "d"])
        self.assertIn(datafiles.SECRET_NAME_NOTE, study["coverage"]["notes"])
        self.assertIn(("data.view", "boom"), facts)
        self.assertEqual(facts[("data.index", "i;'")], {"table": "d"})
        self.assertEqual(study["coverage"]["skipped"], {})
        for bad in (secret, "default-value-fixture", "check-value-fixture"):
            self.assertNotIn(bad, self.stored_text())

    def test_a_virtual_table_has_no_guessed_columns(self):
        try:
            path = self.sql("v.db", "CREATE VIRTUAL TABLE docs USING fts5(title, body)")
        except sqlite3.OperationalError:
            self.skipTest("this SQLite has no fts5")
        self.study(path)
        facts = {r["key"]: r for r in self.records()}
        self.assertEqual(facts["docs"]["data"], {"columns": []})
        self.assertIn(datafiles.VIRTUAL_NOTE, facts["docs"]["limitations"])
        self.assertIn("docs_data", facts)  # its shadow tables are tables of the schema

    def edit_schema(self, path, sql, *args):
        con = sqlite3.connect(str(path))
        try:
            con.execute("PRAGMA writable_schema=ON")
            con.execute(sql, args)
            con.commit()
        except sqlite3.DatabaseError as e:
            self.skipTest(f"writable_schema is not available: {e}")
        finally:
            con.close()

    def test_odd_entries_of_sqlite_master(self):
        path = self.sql("o.db", "CREATE TABLE keep (a)", "CREATE TABLE other (b)")
        insert = "INSERT INTO sqlite_master VALUES (?, ?, ?, 0, ?)"
        self.edit_schema(path, insert, "view", "n" * (datafiles.NAME_MAX + 1), "t", "CREATE VIEW x AS SELECT 1")
        self.edit_schema(path, insert, "view", "nul\0" + "n" * datafiles.NAME_MAX, "t", "CREATE VIEW y AS SELECT 1")
        rows = [("table", "keep", "keep", "CREATE TABLE keep (a)", ),
                ("table", None, "x", None), ("table", "  ", "x", None), ("weird", "w", "w", None),
                ("table", "big", "big", None), ("table", "open", "open", "CREATE TABLE open (a, b")]
        with mock.patch.object(datafiles, "_schema", lambda p, b: (rows, datafiles.OBJECTS_NOTE)):
            study = self.study(path)
        facts = {r["key"]: r for r in self.records()}
        self.assertEqual(sorted(facts), ["big", "keep", "open"])
        self.assertIn(datafiles.NO_SQL_NOTE, facts["big"]["limitations"])
        self.assertIn(datafiles.NO_SQL_NOTE, facts["open"]["limitations"])
        self.assertEqual(facts["keep"]["coverage"], "partial")
        self.assertIn(datafiles.OBJECTS_NOTE, facts["keep"]["limitations"])
        self.assertIn(datafiles.BAD_NAME_NOTE, study["coverage"]["notes"])
        self.assertIn(datafiles.OBJECTS_NOTE, study["coverage"]["notes"])

    def test_a_blank_name_is_said(self):
        path = self.sql("n.db", "CREATE TABLE keep (a)")
        with mock.patch.object(datafiles, "_schema", lambda p, b: ([("table", " ", "x", None)], None)):
            study = self.study(path)
        self.assertEqual(self.records(), [])
        self.assertIn(datafiles.BAD_NAME_NOTE, study["coverage"]["notes"])
        self.assertEqual(study["coverage"]["skipped"], {"limit": 1})

    def test_the_query_bounds_every_column_in_bytes(self):
        path = self.sql("b.db", "CREATE TABLE t (a)")
        con = sqlite3.connect(str(path))
        self.addCleanup(con.close)
        con.execute("CREATE TEMP TABLE m (type, name, tbl_name, sql)")
        con.execute("INSERT INTO m VALUES ('table', ?, x'00', ?)", ("a\0" + "b" * datafiles.NAME_MAX,
                                                                     "s" * (datafiles.SQL_MAX + 1)))
        [row] = con.execute(HELPER.SCHEMA_QUERY.replace("sqlite_master", "m")).fetchall()
        self.assertEqual(row, ("table", None, None, 0))     # 0: longer than is read, which no text is

    def test_the_object_cap_is_applied(self):
        path = self.sql("c.db", *["CREATE TABLE t%d (a)" % i for i in range(5)])
        with mock.patch.object(HELPER, "OBJECTS_MAX", 3):
            self.study(path)
        self.assertEqual(self.keys("data.table"), ["t0", "t1", "t2"])
        self.assertEqual({r["coverage"] for r in self.records()}, {"partial"})

    def test_the_schema_text_cap_is_applied(self):
        path = self.sql("s.db", *["CREATE TABLE t%d (a, %s TEXT)" % (i, "c" * 100) for i in range(5)])
        with mock.patch.object(HELPER, "SCHEMA_BYTES", 300):
            study = self.study(path)
        self.assertEqual(self.keys("data.table"), ["t0", "t1"])
        self.assertEqual({r["coverage"] for r in self.records()}, {"partial"})
        self.assertIn(datafiles.SCHEMA_NOTE, study["coverage"]["notes"])

    def test_rows_come_out_sorted_whatever_their_order_in_the_file(self):
        path = self.sql("o.db", "CREATE TABLE zz (a)", "CREATE TABLE aa (a)")
        rows, left = datafiles._schema(path, safety.Budget())
        self.assertEqual(([r[1] for r in rows], left), (["aa", "zz"], None))

    def test_a_database_that_takes_too_many_steps_is_a_limit_skip(self):
        path = self.sql("p.db", *["CREATE TABLE t%d (a)" % i for i in range(400)])
        with mock.patch.object(HELPER, "PROGRESS_CALLS", 1), mock.patch.object(HELPER, "PROGRESS_STEP", 10):
            study = self.study(path)
        self.assertEqual((study["coverage"]["skipped"], self.records()), ({"limit": 1}, []))

    def test_the_time_limit_stops_a_long_schema_read(self):
        path = self.sql("p.db", *["CREATE TABLE t%d (a)" % i for i in range(200)])
        now = [0.0]
        budget = safety.Budget({"timeLimit": 1}, clock=lambda: now[0])
        real = sqlite3.connect

        def connect(*a, **k):
            now[0] = 5.0
            return real(*a, **k)

        with mock.patch.object(sqlite3, "connect", connect), \
                mock.patch.object(HELPER, "PROGRESS_STEP", 10):
            with self.assertRaises(safety.Stop):
                datafiles._schema(path, budget)

    def test_cut_and_damaged_files(self):
        path = self.sql("c.db", *["CREATE TABLE t%d (a TEXT, b TEXT)" % i for i in range(200)],
                        "CREATE TABLE p (x BLOB)", "INSERT INTO p VALUES (zeroblob(200000))")
        data = path.read_bytes()
        for n, cut in enumerate((data[:-4096], data[:8192], data[:99], data[:100])):
            p = self.put(f"cut{n}.db", cut)
            self.study(p, sid=f"S-c{n}")
            self.assertEqual(evidence.load_study(self.root, f"S-c{n}")["coverage"]["skipped"], {"malformed": 1}, n)
        for n, name in enumerate((b"\x00" * 100, b"\xff" * 4096)):
            p = self.put(f"enc{n}.db", datafiles.SQLITE_MAGIC + name)
            self.assertEqual(self.study(p, sid=f"S-e{n}")["coverage"]["skipped"], {"malformed": 1}, n)

    def test_a_file_that_cannot_be_opened_is_an_error_skip(self):
        path, _ = FT.make_sqlite(self.tmp / "target" / "a.db")
        with mock.patch.object(sqlite3, "connect",
                               side_effect=sqlite3.OperationalError("unable to open database file")):
            self.assertEqual(self.study(path)["coverage"]["skipped"], {"error": 1})

    def test_wal_mode_is_said(self):
        path = self.sql("w.db", "PRAGMA journal_mode=WAL", "CREATE TABLE t (a)")
        self.study(path)
        [r] = self.records()
        self.assertEqual((r["coverage"], r["limitations"]), ("partial", [datafiles.WAL_NOTE]))

    def test_schema_text_that_is_not_utf8_is_said(self):
        path = self.sql("u.db", "CREATE TABLE abcdef (x)")
        path.write_bytes(path.read_bytes().replace(b"abcdef", b"abc\xffef"))
        study = self.study(path)
        [r] = self.records()
        self.assertEqual((r["coverage"], r["limitations"]), ("partial", [safety.UTF8_NOTE]))
        self.assertIn(safety.UTF8_NOTE, study["coverage"]["notes"])

    def test_the_size_counts_after_the_records(self):
        path, _ = FT.make_sqlite(self.tmp / "target" / "a.db")
        with mock.patch.dict(safety.LIMITS, {"totalBytes": path.stat().st_size + datafiles.HEAD - 1}):
            study = self.study(path)
        self.assertEqual(study["coverage"]["stoppedBy"], "byte-limit")
        self.assertEqual(len(self.records()), 9)
        study = self.study(path, replace=True)
        self.assertEqual(study["coverage"]["bytesRead"], path.stat().st_size + datafiles.HEAD)
        self.assertEqual(study["coverage"]["filesScanned"], 1)

    def test_a_database_over_the_hash_limit_is_too_large(self):
        FT.make_sqlite(self.tmp / "target" / "a.db")
        with mock.patch.dict(safety.LIMITS, {"hashBytes": 100}):
            self.assertEqual(self.study(self.tmp / "target")["coverage"]["skipped"], {"too-large": 1})

    def test_a_large_database_has_no_read_cap(self):
        _, facts = FT.make_variant(self.tmp / "target" / "big.db", "sqlite", "oversized")
        self.assertEqual(self.study(self.tmp / "target")["coverage"]["skipped"], {})
        self.assertIn("padding", self.keys("data.table"))

    def test_an_empty_database_is_read(self):
        path = self.sql("e.db", "CREATE TABLE gone (a)", "DROP TABLE gone")
        study = self.study(path)
        self.assertEqual((study["coverage"]["skipped"], self.records()), ({}, []))

    def test_uri_of_odd_paths(self):
        if os.name == "nt":
            self.assertEqual(HELPER.uri(BS * 2 + "host" + BS + "share" + BS + "a b.db"),
                             "file:////host/share/a%20b.db?mode=ro&immutable=1")
            self.assertEqual(HELPER.uri(BS * 2 + "?" + BS + "C:" + BS + "a.db"),
                             "file:///C:/a.db?mode=ro&immutable=1")
        else:
            self.assertEqual(HELPER.uri("/a/?#%.db"), "file:///a/%3F%23%25.db?mode=ro&immutable=1")
            name = os.fsdecode(b"/x/\xff.db")
            self.assertEqual(HELPER.uri(name), "file:///x/%FF.db?mode=ro&immutable=1")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_named_pipe_and_a_link_are_never_opened(self):
        outside, _ = FT.make_sqlite(self.tmp / "outside.db")
        (self.tmp / "target").mkdir()
        os.mkfifo(self.tmp / "target" / "pipe.db")
        os.symlink(outside, self.tmp / "target" / "link.db")
        study = self.study(self.tmp / "target")
        self.assertEqual((study["coverage"]["skipped"], self.records()), ({"symlink": 1, "unsupported": 1}, []))


# ------------------------------------------------------------------------------------------------ property lists

def bplist(objects, top=0):
    """A binary property list from encoded objects (references are one byte or two)."""
    out, offsets = bytearray(b"bplist00"), []
    for o in objects:
        offsets.append(len(out))
        out += o
    table = len(out)
    for off in offsets:
        out += struct.pack(">I", off)
    out += b"\x00" * 6 + struct.pack(">BBQQQ", 4, 2, len(objects), top, table)
    return bytes(out)


def b_len(high, n):
    return bytes([high | n]) if n < 15 else bytes([high | 15, 0x12]) + struct.pack(">I", n)


def b_str(s):
    return b_len(0x50, len(s)) + s.encode("ascii")


def b_array(refs):
    return b_len(0xA0, len(refs)) + b"".join(struct.pack(">H", r) for r in refs)


def b_dict(pairs):
    return (b_len(0xD0, len(pairs)) + b"".join(struct.pack(">H", k) for k, _ in pairs)
            + b"".join(struct.pack(">H", v) for _, v in pairs))


class PlistTest(TempProject):
    def read(self, data, name="a.plist"):
        study = self.study(self.put(name, data), sid="S-t", replace=True)
        return study, self.records()

    def types(self):
        return {r["key"]: r["data"]["type"] for r in self.records() if r["kind"] == "data.plist-key"}

    def test_every_type_in_both_formats(self):
        value = {"s": "x", "i": 1, "r": 1.5, "b": False, "d": __import__("datetime").datetime(2001, 1, 1),
                 "x": b"\x01", "a": [{"k": 1}, {"other": 2}], "o": {}, "u": plistlib.UID(3), "ü€": "n"}
        want = {"s": "string", "i": "integer", "r": "real", "b": "bool", "d": "date", "x": "data", "a": "array",
                "a[]": "dict", "a[].k": "integer", "o": "dict", "ü€": "string"}
        xml = dict(value)
        del xml["u"]
        self.read(plistlib.dumps(xml))
        self.assertEqual(self.types(), want)
        self.read(plistlib.dumps(value, fmt=plistlib.FMT_BINARY))
        self.assertEqual(self.types(), dict(want, u="integer"))

    def test_values_are_not_stored(self):
        for fmt in (plistlib.FMT_XML, plistlib.FMT_BINARY):
            self.read(plistlib.dumps({"k": "value-that-stays-out", "n": 987654321}, fmt=fmt))
            self.assertNotIn("value-that-stays-out", self.stored_text())
            self.assertNotIn("987654321", self.stored_text())

    def test_a_root_array_and_a_root_scalar(self):
        self.read(plistlib.dumps([{"name": 1}, {"z": 2}]))
        self.assertEqual(self.types(), {"[]": "dict", "[].name": "integer"})
        self.read(plistlib.dumps("x", fmt=plistlib.FMT_BINARY))
        self.assertEqual(self.types(), {})

    def test_depth_counts_array_segments(self):
        self.read(plistlib.dumps({"a": [[[[[[1]]]]]]}))
        self.assertEqual(sorted(self.types(), key=len)[-1], "a[][][][][]")
        note = safety.deeper_note(6)
        self.assertEqual({r["coverage"] for r in self.records()}, {"partial"})
        self.assertTrue(all(note in r["limitations"] for r in self.records()))
        self.read(plistlib.dumps({"a": [[[[[1]]]]]}))
        self.assertEqual({(r["coverage"], tuple(r["limitations"])) for r in self.records()}, {("complete", ())})

    def test_the_first_paths_in_sorted_order_are_kept(self):
        # "a-" sorts between "a" and "a.x", so a walk in tree order would keep other paths
        self.read(plistlib.dumps({"a": {"x": 1}, "a-b": 2, "b": 3}))
        with mock.patch.object(datafiles, "PLIST_PATHS", 2):
            for fmt in (plistlib.FMT_XML, plistlib.FMT_BINARY):
                self.read(plistlib.dumps({"b": 3, "a-b": 2, "a": {"x": 1}}, fmt=fmt, sort_keys=False))
                self.assertEqual(sorted(self.types()), ["a", "a-b"])
                self.assertIn("more than 2 plist key paths; 2 not recorded", self.records()[0]["limitations"])

    def test_the_cap_of_500(self):
        study, records = self.read(plistlib.dumps({"k%04d" % i: i for i in range(501)}))
        self.assertEqual(len(records), 500)
        self.assertNotIn("k0500", self.types())
        self.assertIn("more than 500 plist key paths; 1 not recorded", study["coverage"]["notes"])
        study, records = self.read(plistlib.dumps({"k%04d" % i: i for i in range(500)}))
        self.assertEqual((len(records), records[0]["limitations"]), (500, []))

    def test_an_unusable_entry_is_said(self):
        data = bplist([b_dict([(1, 2), (3, 4), (5, 6), (7, 8)]), b"\x10\x05", b_str("x"), b_str(""), b_str("y"),
                       b_str("nil"), b"\x00", b_str("ok"), b"\x09"])
        study, records = self.read(data)
        self.assertEqual(self.types(), {"ok": "bool"})
        self.assertEqual((records[0]["coverage"], records[0]["limitations"]), ("partial", [datafiles.NOT_TEXT_NOTE]))

    def test_a_cycle_ends_at_the_depth_limit(self):
        data = bplist([b_dict([(1, 0), (2, 3)]), b_str("loop"), b_str("list"), b_array([3])])
        self.read(data)
        self.assertIn("list[][][][][]", self.types())
        self.assertNotIn("list[][][][][][]", self.types())
        self.assertIn("loop.loop.loop.loop.loop.loop", self.types())
        self.assertNotIn("loop.loop.loop.loop.loop.loop.loop", self.types())

    def test_shared_objects_are_counted_without_being_walked_each_time(self):
        keys = [b_str("k%d" % i) for i in range(40)]
        objects = list(keys)
        leaf = len(objects)
        objects.append(b"\x09")
        below = leaf
        for _ in range(6):
            objects.append(b_dict([(i, below) for i in range(40)]))
            below = len(objects) - 1
        # 4 thousand million paths: walked one by one they would run into the time limit
        study = self.study(self.put("a.plist", bplist(objects, top=below)), time_limit=60)
        records = self.records()
        self.assertEqual(len(records), 500)     # counted to PLIST_COUNT, not walked to the end
        self.assertIn(f"more than 500 plist key paths; at least {datafiles.PLIST_COUNT - 500} not recorded",
                      study["coverage"]["notes"])

    def wide(self, keys, own_values):
        """`keys` root keys that share one dictionary of `keys` equal keys: every path is given `keys` times. With
        own_values each of the equal keys has its own value, so none of them can be left out."""
        objects = [b_str("k%05d" % i) for i in range(keys)] + [b_str("e")]
        first = len(objects)
        values = list(range(first, first + keys)) if own_values else [first] * keys
        objects += [b"\x09"] * (keys if own_values else 1)
        inner = len(objects)
        objects.append(b_dict([(keys, v) for v in values]))
        objects.append(b_dict([(i, inner) for i in range(keys)]))
        return bplist(objects, top=len(objects) - 1)

    def test_equal_keys_do_not_use_up_the_time(self):
        data = self.wide(20_000, False)
        started = time.monotonic()
        study = self.study(self.put("a.plist", data), time_limit=60)
        self.assertLess(time.monotonic() - started, 5 + len(data) / 50_000)
        self.assertEqual((len(self.records()), study["coverage"]["stoppedBy"]), (500, None))
        self.assertIn("more than 500 plist key paths; 39500 not recorded", study["coverage"]["notes"])

    def test_the_walk_over_the_paths_stops_after_a_number_of_steps(self):
        data = self.wide(20_000, True)      # 20,000 steps for each path: about 100 paths are reached
        started = time.monotonic()
        study = self.study(self.put("a.plist", data), time_limit=60)
        self.assertLess(time.monotonic() - started, 10 + len(data) / 50_000)
        self.assertEqual((study["coverage"]["skipped"], study["coverage"]["stoppedBy"]), ({"limit": 1}, None))
        self.assertIn(datafiles.STEPS_NOTE, study["coverage"]["notes"])
        records = self.records()     # what was found before the walk stopped is kept, and says that it is not all
        self.assertTrue(0 < len(records) < 500)
        self.assertTrue(all((r["coverage"], datafiles.STEPS_NOTE in r["limitations"]) == ("partial", True)
                            for r in records))

    def test_the_steps_at_their_limit(self):
        target = self.put("a.plist", plistlib.dumps({"k%04d" % i: i for i in range(600)}, fmt=plistlib.FMT_BINARY))
        for steps, records, skipped, note in (
                (600, 500, {}, "more than 500 plist key paths; 100 not recorded"),
                (550, 500, {}, "more than 500 plist key paths; at least 50 not recorded"),
                (500, 500, {}, datafiles.STEPS_NOTE), (499, 499, {"limit": 1}, datafiles.STEPS_NOTE),
                (0, 0, {"limit": 1}, datafiles.STEPS_NOTE)):
            with mock.patch.object(datafiles, "PLIST_STEPS", steps):
                study = self.study(target, replace=True)
            self.assertEqual((len(self.records()), study["coverage"]["skipped"]), (records, skipped), steps)
            self.assertIn(note, study["coverage"]["notes"], steps)
            self.assertEqual({r["coverage"] for r in self.records()} - {"partial"}, set())

    def test_crafted_sizes_are_bounded(self):
        data = bplist([b_str("k"), b_dict([(0, 0)] * 100)], top=1)
        self.assertEqual(len(self.read(data)[1]), 1)
        for name, patch in (("PLIST_WORK", 99), ("PLIST_KEY_BYTES", 50)):
            with mock.patch.object(datafiles, name, patch):
                study, records = self.read(data)
                self.assertEqual((study["coverage"]["skipped"], records), ({"limit": 1}, []), name)

    def test_damaged_binary_lists(self):
        good = plistlib.dumps({"a": 1}, fmt=plistlib.FMT_BINARY)
        huge = b"\xdf\x13" + struct.pack(">Q", 2 ** 62)
        bad = {
            "short": b"bplist00", "huge dict": bplist([huge]), "bad marker": bplist([b"\xdf\x20"]),
            "long marker": bplist([b"\xdf\x14" + b"\x00" * 16]), "set": bplist([b"\xc0"]),
            "offset size": good[:-26] + b"\x00" + good[-25:], "ref size": good[:-25] + b"\x09" + good[-24:],
            "no objects": good[:-24] + b"\x00" * 8 + good[-16:], "count": good[:-24] + b"\xff" * 8 + good[-16:],
            "top": good[:-16] + b"\xff" * 8 + good[-8:], "table": good[:-8] + b"\xff" * 8,
            "reference": bplist([b_array([9])]), "cut": good[:len(good) * 6 // 10],
        }
        # an offset that points outside the objects
        twisted = bytearray(bplist([b"\x09"]))
        struct.pack_into(">I", twisted, 9, 3)
        bad["offset"] = bytes(twisted)
        for name, data in bad.items():
            study, records = self.read(data)
            self.assertEqual((study["coverage"]["skipped"], records), ({"malformed": 1}, []), name)

    def test_a_reference_past_the_object_count(self):
        # the slot after the offset table lies in the trailer and reads as a plausible offset
        data = bytearray(bplist([b_array([3]), b_str("p" * 2000), b"\x09"]))
        data[-32:-26] = b"\x00\x00\x00\x00\x00\x00"
        data[-32:-28] = struct.pack(">I", 8)
        study, records = self.read(bytes(data))
        self.assertEqual((study["coverage"]["skipped"], records), ({"malformed": 1}, []))

    def test_equal_paths_take_one_place_under_the_cap(self):
        data = bplist([b_dict([(1, 2), (1, 2), (3, 2)]), b_str("a"), b"\x09", b_str("b")])
        with mock.patch.object(datafiles, "PLIST_PATHS", 2):
            self.read(data)
        self.assertEqual(sorted(self.types()), ["a", "b"])

    def test_a_long_key_is_cut(self):
        self.assertEqual(len(datafiles._short("a" * 10_000)), datafiles.SEGMENT_MAX)

    def test_xml_that_cannot_be_read(self):
        entity = (b'<?xml version="1.0"?><!DOCTYPE plist [<!ENTITY a "b">]><plist><dict><key>&a;</key><true/></dict>'
                  b"</plist>")
        for name, data in (("entity", entity), ("cut", b"<plist><dict><key>a"), ("no key", b"<plist><dict><true/>"),
                           ("end", b"<plist></dict></plist>"), ("key", b"<plist><array><key>a</key></array></plist>"),
                           ("int", b"<plist><integer>x</integer></plist>"),
                           ("date", b"<plist><date>x</date></plist>")):
            study, records = self.read(data)
            self.assertEqual((study["coverage"]["skipped"], records), ({"malformed": 1}, []), name)
        with mock.patch.object(datafiles.plistlib, "loads", side_effect=RecursionError):
            study, _ = self.read(b"<plist/>")
        self.assertEqual(study["coverage"]["skipped"], {"depth": 1})
        called = []
        with mock.patch.object(datafiles.plistlib, "loads", lambda *a, **k: called.append(a) or {}):
            self.read(entity)
        self.assertEqual(called, [])

    def test_very_deep_nesting_does_not_recurse(self):
        data = b"<plist>" + b"<array>" * 100_000 + b"</array>" * 100_000 + b"</plist>"
        study, records = self.read(data)
        self.assertEqual(len(records), 6)
        deep = [b_array([i + 1]) for i in range(30_000)] + [b"\x09"]
        study, records = self.read(bplist(deep))
        self.assertEqual(len(records), 6)

    def test_secrets_in_key_names(self):
        token = FT.SECRETS["jwt"]
        long_key = "x" * 190 + token + "y" * 500
        for fmt in (plistlib.FMT_XML, plistlib.FMT_BINARY):
            self.read(plistlib.dumps({long_key: {token: 1}, FT.SECRETS["aws-key"]: 2}, fmt=fmt))
            text = self.stored_text()
            for part in (token, token.split(".")[0], FT.SECRETS["aws-key"]):
                self.assertNotIn(part, text)
            self.assertEqual(self.types(), {})
            # the XML file still has its secret.embedded records; the binary one has nothing left to mark
            self.assertEqual(evidence.load_study(self.root, "S-t")["coverage"]["skipped"],
                             {} if fmt == plistlib.FMT_XML else {"limit": 1})


# ------------------------------------------------------------------------------------------------ text formats

class TextFormatTest(TempProject):
    def one(self, name, text):
        study = self.study(self.put(name, text), sid="S-t", replace=True)
        return study, self.facts()

    def test_openapi_keys_as_written(self):
        doc = {"openapi": "3", "servers": [{"url": "https://h/v9"}], "paths": {
            "/users/@me/": {"get": {"operationId": 5, "tags": ["a", 1, None]}},
            "/(g)/:id": {"put": {}}, "x-note": {"get": {}}, "/n": None, "/m": {"get": 3, "summary": "s"}},
            "components": {"securitySchemes": {"odd": {"type": ["a"]}, "none": 4}},
            "definitions": {"NotHere": {}}}
        study, facts = self.one("a.json", json.dumps(doc))
        self.assertEqual(facts, {
            ("data.endpoint", "GET /users/@me"): {"operationId": None, "tags": ["a"]},
            ("data.endpoint", "PUT /(g)/{id}"): {"operationId": None, "tags": []},
            ("data.security", "odd"): {"type": ""}, ("data.security", "none"): {"type": ""}})
        self.assertIn(datafiles.BAD_SECTION_NOTE, study["coverage"]["notes"])
        self.assertIn("the scheme has no type",
                      [x for r in self.records() if r["kind"] == "data.security" for x in r["limitations"]])

    def test_swagger_reads_its_own_sections(self):
        doc = {"swagger": "2.0", "components": {"schemas": {"No": {}}}, "definitions": {"Yes": {}}, "paths": []}
        _, facts = self.one("a.json", json.dumps(doc))
        self.assertEqual(sorted(k for _, k in facts), ["Yes"])

    def test_unrecognised_and_odd_json(self):
        for text, reason in (("[1]", "unsupported"), ('{"a": 1}', "unsupported"), ('{"data": 3}', "unsupported"),
                             ('{"__schema": 3}', "malformed"), ('{"__schema": {"types": 1}}', "malformed"),
                             ("{", "malformed"), ("[" * 200_000, "depth"),
                             ('{"openapi": "3", "n": %s}' % ("9" * 6000), "malformed")):
            if reason == "depth" and sys.version_info >= (3, 14):
                continue
            if "99999" in text and not hasattr(sys, "get_int_max_str_digits"):
                continue
            study, facts = self.one("a.json", text)
            self.assertEqual((list(study["coverage"]["skipped"]), facts), ([reason], {}), text[:40])

    def test_introspection_entries_that_are_not_types(self):
        schema = {"__schema": {"types": [None, 3, {"name": 1, "kind": "OBJECT"}, {"name": "X", "kind": ["OBJECT"]},
                                         {"name": "Query", "kind": "OBJECT", "fields": [None, {"name": 2},
                                                                                        {"name": "a"}]},
                                         {"name": "Mutation", "kind": "OBJECT", "fields": 7},
                                         {"name": "String", "kind": "SCALAR"}]}}
        study, facts = self.one("a.json", json.dumps(schema))
        self.assertEqual(sorted(facts), [("data.endpoint", "query a"), ("data.schema-type", "Mutation"),
                                         ("data.schema-type", "Query")])
        self.assertIn("GraphQL types without a name and a known kind were not read", study["coverage"]["notes"])

    def test_graphql_reads_structure_not_text(self):
        sdl = '''# type Commented { a: Int }
"""
type InDoc { a: Int }  \\""" still inside: type StillIn { b: Int }
"""
"type InString {"
directive @tag(type: String) on OBJECT | SCALAR
schema { query: Query }
type Query @tag(type: "x {") {
  "enum InField"
  a(input: In = {k: 1}, s: String = "}"): [T!]! @deprecated(reason: "no")
  b: Int @tag
}
extend type Query { c: Int }
extend type Other { d: Int }
extend schema { query: Query }
type Mutation implements Node & Other { m: Int }
input Query2 { q: Int }
enum E { type, input }
union U = | A | B
interface Subscription { nope: Int }
'''
        _, facts = self.one("a.graphql", sdl)
        self.assertEqual(sorted(k for k, _ in facts if k == "data.schema-type"), ["data.schema-type"] * 6)
        self.assertEqual(self.keys("data.schema-type"), ["E", "Mutation", "Query", "Query2", "Subscription", "U"])
        self.assertEqual(self.keys("data.endpoint"), ["mutation m", "query a", "query b", "query c"])
        self.assertEqual(self.records()[0]["limitations"], [])
        lines = {r["key"]: r["source"]["line"] for r in self.records()}
        self.assertEqual((lines["Query"], lines["query b"], lines["U"]), (8, 11, 19))

    def test_a_root_type_without_a_block_owns_no_later_block(self):
        _, facts = self.one("a.graphql", "type Query\nschema { query: Query }\n")
        self.assertEqual(sorted(k for _, k in facts), ["Query"])

    def test_graphql_and_proto_cut_inside_a_block(self):
        for name, text in (("a.graphql", "type Query { a: Int\n"), ("b.graphql", 'type Query { a: Int }\n"""cut'),
                           ("c.graphql", "type Query { a(x: Int"),
                           ("a.proto", "message A {"), ("b.proto", "message A {} /* cut")):
            study, facts = self.one(name, text)
            self.assertTrue(facts, name)
            for r in self.records():
                self.assertEqual((r["coverage"], r["limitations"]), ("partial", [datafiles.UNCLOSED_NOTE]), name)
            self.assertTrue(any(datafiles.UNCLOSED_NOTE in n for n in study["coverage"]["notes"]), name)
        self.one("d.graphql", "type A { x: Int } }}} type B { y: Int }")
        self.assertEqual(self.keys("data.schema-type"), ["A", "B"])

    def test_proto_structure(self):
        proto = r'''syntax = "proto3";
option x = "message InString {";
option y = 'message Single {';
// message Line {}
/* message Block {} */
message Outer {
  oneof choice { string message = 1; }
  message Inner { enum Kind { A = 0; } }
  string service = 2;
  rpc Not(A) returns (B);
}
extend Outer { optional int32 extra = 100; }
service S {
  option deprecated = true;
  rpc One(.pkg.Req) returns (stream google.protobuf.Empty);
  rpc Two(stream stream) returns (R) { option (http) = { get: "/x" }; }
  rpc Broken(A) gives (B);
  rpc (A) returns (B);
  rpc Cut(A) returns (B
}
'''
        _, facts = self.one("a.proto", proto)
        self.assertEqual(self.keys("data.schema-type"), ["Outer", "Outer.Inner", "Outer.Inner.Kind"])
        self.assertEqual(self.keys("data.rpc"), ["S.One", "S.Two"])
        self.assertEqual(facts[("data.rpc", "S.One")], {"request": ".pkg.Req", "response": "google.protobuf.Empty"})
        self.assertEqual(facts[("data.rpc", "S.Two")], {"request": "stream", "response": "R"})
        self.assertEqual({tuple(r["limitations"]) for r in self.records()}, {(datafiles.BAD_RPC_NOTE,)})

    def test_proto_nesting_is_capped(self):
        text = "message a {" * 70 + "}" * 70
        study, facts = self.one("a.proto", text)
        self.assertEqual(len(facts), 64)
        note = safety.deeper_note(64)
        self.assertTrue(all(note in r["limitations"] for r in self.records()))
        self.one("b.proto", "{" * 300_000 + "}" * 300_000 + "message After {}")
        self.assertEqual(self.keys("data.schema-type"), ["After"])

    def test_long_outer_names_stay_small(self):
        text = "message " + "n" * 100_000 + " {" + "message a {}" * 5 + "}"
        _, facts = self.one("a.proto", text)
        self.assertTrue(all(len(k) <= 200 for _, k in facts))

    def test_yaml_line_rules(self):
        text = ("openapi: 3.0.0\npaths:\n  /a:\n    get:\n# c\n  # c\n\n    post: {}\n    get:\n    getter:\n"
                "      put:\n  /b :\n    delete:\n  /c:\n x:\n    head:\n  /d/{id}: \r\n    patch:\r\n"
                "  /e:\ncomponents:\n    trace:\n")
        _, facts = self.one("a.yaml", text)
        self.assertEqual(self.keys("data.endpoint"), ["GET /a", "PATCH /d/{id}", "POST /a"])
        self.assertEqual({tuple(r["limitations"]) for r in self.records()}, {(datafiles.YAML_NOTE,)})
        self.assertEqual({r["source"]["line"] for r in self.records()}, {4, 8, 18})
        study, facts = self.one("b.yaml", "  openapi: 3\nswagger: '2'\n")
        self.assertEqual((study["coverage"]["skipped"], facts), ({"unsupported": 1}, {}))

    def test_yaml_paths_sit_at_two_spaces(self):
        _, facts = self.one("a.yaml", "openapi: 3\n/root:\n    get:\n /one:\n    put:\n")
        self.assertEqual(facts, {})

    def test_a_directive_named_like_a_keyword_declares_nothing(self):
        self.one("a.graphql", "type A @input { x: Int }\ntype B { y: Int }\n")
        self.assertEqual(self.keys("data.schema-type"), ["A", "B"])

    def test_proto_declarations_only_at_file_or_message_level(self):
        self.one("a.proto", "service S { message Inside {} }\nmessage M { oneof o { enum No {} } }")
        self.assertEqual(self.keys("data.schema-type"), ["M"])

    def test_proto_a_block_after_a_finished_statement_declares_nothing(self):
        self.one("a.proto", "message Stale; { } message Real {}")
        self.assertEqual(self.keys("data.schema-type"), ["Real"])

    def test_proto_declaration_after_a_long_statement(self):
        self.one("a.proto", "import " + "word " * 40 + "message Late {}")
        self.assertEqual(self.keys("data.schema-type"), ["Late"])

    def test_records_carry_an_excerpt_of_their_line(self):
        self.one("a.yaml", "openapi: 3\npaths:\n  /a:\n    get:\n")
        self.assertIn("get:", self.records()[0]["source"]["excerpt"])

    def test_one_record_per_key_and_file(self):
        self.one("a.graphql", "type Query { a: Int a: Int }\nextend type Query { a: Int }")
        self.assertEqual(len(self.records()), 2)


# ------------------------------------------------------------------------------------------------ secrets and leaks

SECRETS = [FT.SECRETS[k] for k in ("aws-key", "google-api-key", "jwt", "stripe-live", "slack", "github-token")]
SECRETS += [FT.SECRETS["bearer"], PEM]
URL_SECRET = "db://u:" + FT.URL_PASSWORD + "@h"     # url-password: only the password is the secret


def hostile_files():
    """Every secret pattern in names, defaults, comments, descriptions and examples of every format."""
    a, g, j, st, sl, gh, be, pem = SECRETS
    flat = [a, g, j, st, sl, gh, URL_SECRET]
    files = {}
    paths = {f"/x/{s}": {"get": {"operationId": s, "tags": [s], "description": s}} for s in flat}
    files["api.json"] = json.dumps({"openapi": "3", "info": {"description": pem + " " + be}, "paths": paths,
                                    "components": {"schemas": {s: {"example": s} for s in flat},
                                                   "securitySchemes": {s: {"type": s} for s in flat + [pem, be]}}})
    files["api.yaml"] = "openapi: 3\npaths:\n" + "".join(
        f"  /{s}:\n    get:  # {s} {be}\n" for s in flat) + "# " + pem.replace("\n", "\n# ") + "\n"
    names = [a, g, st, gh]
    files["s.graphql"] = "".join(f'"""{j} {be}"""\ntype {s} {{ x: Int }}\ntype Query {{ {s}: Int }} # {sl}\n'
                                 for s in names) + f'scalar Z @x(k: """{pem}""")\n'
    files["s.proto"] = "".join(f"message {s} {{}} // {j} {be}\nservice V {{ rpc {s}({s}) returns ({s}); }}\n"
                               for s in names) + f"/* {pem} */ {sl}"
    files["i.plist"] = plistlib.dumps({s: s for s in flat + [pem, be]}).decode("utf-8")
    files[f"{a}.proto"] = f"message M {{}} // {gh}\n"
    return files


class LeakTest(TempProject):
    def assert_clean(self, text):
        for s in SECRETS + [FT.TOKEN, FT.PEM_BODY, FT.URL_PASSWORD]:
            for form in walk_strings(s):
                self.assertNotIn(form, text, s[:6])

    def test_the_fixture_is_dirty(self):
        text = "".join(hostile_files().values())
        for s in SECRETS[:7]:
            self.assertTrue(any(f in text for f in walk_strings(s)), s[:6])
        with self.assertRaises(AssertionError):
            self.assert_clean(json.dumps({"claim": PEM}))

    def test_nothing_of_a_secret_is_stored_or_printed(self):
        for name, text in hostile_files().items():
            self.put(name, text)
        self.sql("s.db", *[f'CREATE TABLE "{s}" ("{s}" "{s}" DEFAULT \'{s}\')'
                           for s in SECRETS[:6] + [URL_SECRET]], f'CREATE TABLE p ("{PEM}" INT, "{FT.SECRETS["bearer"]}" TEXT)')
        r = self.cli("study", "data", self.tmp / "target", "--id", "S-t", "--own")
        self.assertEqual(r.returncode, 0, r.stderr)
        r2 = self.cli("study", "data", self.tmp / "target", "--id", "S-u", "--own", "--json")
        r3 = self.cli("study", "compare", "S-t", "S-u", "--json")
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assert_clean(self.stored_text() + r.stdout + r.stderr + r2.stdout + r3.stdout)
        kinds = {r["key"].split("@")[0] for r in self.records() if r["kind"] == "secret.embedded"}
        self.assertEqual(kinds, set(safety.SECRET_PATTERNS))

    def test_the_secret_record(self):
        self.put("a.proto", f"// {SECRETS[0]} {SECRETS[0]}\n")
        self.study(self.tmp / "target")
        [r] = self.records()
        self.assertEqual((r["key"], r["data"]), ("aws-key" + "@a.proto", {"count": 2}))
        self.assertEqual(r["claim"], "A credential-like string (aws-key) is embedded in a.proto.")

    def test_nothing_machine_specific_is_stored(self):
        for name, build in BUILDERS.items():
            build(self.tmp / "target" / name)
        r = self.cli("study", "data", self.tmp / "target", "--id", "S-t", "--own", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.cli("study", "compare", "S-t", "S-t")
        text = self.stored_text()
        machine = {str(self.tmp), str(self.tmp.resolve()), tempfile.gettempdir(), str(S.SKILL),
                   os.path.expanduser("~")}
        machine |= {m.replace(BS, "/") for m in machine}

        def found(value):
            return [m for m in machine for form in walk_strings(m) if form in value]

        self.assertTrue(found(json.dumps(str(self.tmp / "x"))))  # positive control
        self.assertEqual(found(text), [])


# ------------------------------------------------------------------------------------------------ determinism, limits

class DeterminismTest(TempProject):
    def test_two_runs_give_the_same_bytes(self):
        for order, sid in ((list(BUILDERS), "S-a"), (list(reversed(list(BUILDERS))), "S-b")):
            target = self.tmp / sid / "target"
            for name in order:
                BUILDERS[name](target / name)
            if sid == "S-b":
                shutil.copy(self.tmp / "S-a" / "target" / "app.db", target / "app.db")
            self.study(target, sid=sid)
        a, b = [(self.root / ".blueprint/studies" / s / "evidence.jsonl").read_bytes() for s in ("S-a", "S-b")]
        self.assertEqual(a.replace(b'"S-a"', b'"S-b"'), b)

    def test_a_directory_listing_in_another_order_changes_nothing(self):
        for name, build in BUILDERS.items():
            build(self.tmp / "target" / name)
        self.study(self.tmp / "target")
        first = (self.root / ".blueprint/studies/S-t/evidence.jsonl").read_bytes()
        real = os.walk

        def backwards(*a, **k):
            for dirpath, dirs, files in real(*a, **k):
                files.reverse()
                yield dirpath, dirs, files

        with mock.patch.object(safety.os, "walk", backwards):
            self.study(self.tmp / "target", replace=True)
        self.assertEqual((self.root / ".blueprint/studies/S-t/evidence.jsonl").read_bytes(), first)

    def test_the_time_limit_stops_between_records(self):
        self.put("a.proto", "".join("message M%d {}\n" % i for i in range(3000)))
        ticks = [0.0]

        def clock():
            ticks[0] += 1.0
            return ticks[0]

        study = self.study(self.tmp / "target", time_limit=200, clock=clock)
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        self.assertLess(len(self.records()), 200)

    def test_the_text_cap(self):
        self.put("big.proto", b"message A {}\n" + b" " * safety.LIMITS["textBytes"])
        self.assertEqual(self.study(self.tmp / "target")["coverage"]["skipped"], {"too-large": 1})

    def test_a_parser_error_costs_one_file(self):
        self.put("a.proto", "message A {}")
        self.put("b.proto", "message B {}")
        real = datafiles._proto

        def proto(f, text):
            if f.path == "a.proto":
                raise KeyError("x")
            real(f, text)

        with mock.patch.dict(datafiles._TEXT, {"proto": proto}):
            study = self.study(self.tmp / "target")
        self.assertEqual((study["coverage"]["skipped"], self.keys("data.schema-type")), ({"malformed": 1}, ["B"]))

    def test_a_file_that_goes_away(self):
        self.put("a.proto", "message A {}")
        real = engine.Target.head

        def head(target, rel, n):
            (target.path / rel).unlink()
            return real(target, rel, n)

        with mock.patch.object(engine.Target, "head", head):
            study = self.study(self.tmp / "target")
        self.assertEqual(study["coverage"]["skipped"], {"error": 1})
        self.assertIn("disappeared while reading", study["coverage"]["notes"])
        self.assertIn("the data lane did not read 1 file(s): error", study["coverage"]["notes"])


# ------------------------------------------------------------------------------------------------ damaged input

class MutationFuzzTest(TempProject):
    """10.7 item 3: 1,000 seeded byte mutations of each binary fixture: no exception but Skip, Stop, PARSE_ERRORS."""

    def mutations(self, good, seed, trailer=False):
        rng = random.Random(seed)
        for n in range(1000):
            data = bytearray(good)
            for _ in range(rng.choice((1, 1, 2, 4, 16))):
                i = rng.randrange(len(data))
                if trailer and rng.random() < 0.3:
                    i = len(data) - rng.randrange(1, 60)
                data[i] = rng.choice((0, 1, 0xFF, 0x7F, 0xD0, 0xAF, rng.randrange(256)))
            if n % 7 == 0:
                data = data[:rng.randrange(8, len(data))]
            yield bytes(data)

    def emitter(self):
        budget = safety.Budget()
        return engine.Emitter("S-t", "a", budget, "tool:data@1")

    def test_binary_plist(self):
        good = plistlib.dumps(FT.DEFAULT_PLIST, fmt=plistlib.FMT_BINARY)
        for data in self.mutations(good, 1, True):
            em = self.emitter()
            f = datafiles._File(em, ".", None)
            try:
                source = datafiles._Binary(data)
                datafiles._plist_records(f, source, source.top)
            except (safety.Skip, safety.Stop) + safety.PARSE_ERRORS:
                pass

    def test_sqlite(self):
        path, _ = FT.make_sqlite(self.tmp / "g.db")
        good = path.read_bytes()
        target = self.tmp / "m.db"
        for data in self.mutations(good, 2):
            target.write_bytes(data)
            t = engine.Target(target, safety.Budget())
            try:
                datafiles._sqlite(t, self.emitter(), ".", data[:datafiles.HEAD], [])
            except (safety.Skip, safety.Stop) + safety.PARSE_ERRORS:
                pass

    def test_text_formats(self):
        rng = random.Random(3)
        for name, build in BUILDERS.items():
            if name in ("app.db", "binary.plist"):
                continue
            path, _ = build(self.tmp / "t" / name)
            text = path.read_text(encoding="utf-8")
            parse = datafiles._TEXT[datafiles._sniff(text.encode()[:1024]) or datafiles._by_extension(name)]
            for _ in range(150):
                chars = list(text)
                for _ in range(rng.choice((1, 3, 10))):
                    i = rng.randrange(len(chars))
                    chars[i] = rng.choice(list('{}[]()<>"\'`*/#\n :;,=\\-.@') + ["\x00", "\ud800", "é", ""])
                em = self.emitter()
                try:
                    parse(datafiles._File(em, ".", None), "".join(chars))
                except (safety.Skip, safety.Stop) + safety.PARSE_ERRORS:
                    pass


# ------------------------------------------------------------------------------------------------ timing (10.7 item 2)

# every regex of the two modules: pattern -> (how, literal prefix, filler of its class, terminator)
REGEX_CASES = {
    r"\d+ records? that named a folder of this machine (?:was|were) not stored": ("fullmatch", "1", "1", "!"),
    r"\s+": ("match", " ", " ", "a"),
    r"[\w$]+": ("match", "a", "$", "!"),
    r"\w+": ("match", "a", "a", "!"),
    r"[\w.]+": ("match", "a", ".", "!"),
    r"'[^']*(?:''[^']*)*'?": ("match", "'", "a", "'"),
    r'"[^"]*(?:""[^"]*)*"?': ("match", '"', "a", '"'),
    r"`[^`]*(?:``[^`]*)*`?": ("match", "`", "a", "`"),
    r"\[[^\]]*\]?": ("match", "[", "a", "]"),
    r'"[^"\\\n]*(?:\\.[^"\\\n]*)*"?': ("match", '"', "\\a", '"'),
    r"'[^'\\\n]*(?:\\.[^'\\\n]*)*'?": ("match", "'", "\\a", "'"),
}
# hand-written scanners: (dialect or parser, prefix, filler, terminator)
SCANNER_CASES = [
    (datafiles._SQL, "'", "'", "x"), (datafiles._SQL, "/*", "*", "x"), (datafiles._SQL, "[", "[", "x"),
    (datafiles._SQL, "--", "-", "\n"), (datafiles._GRAPHQL, '"""', BS + '"""', "x"), (datafiles._GRAPHQL, '"', BS, "x"),
    (datafiles._PROTO, "/*", "/*", "x"), (datafiles._PROTO, "'", BS * 2, "x"),
]


def worst_cases(prefix, filler, term, n=FIVE_MIB):
    a = (prefix * (n // len(prefix) + 1))[:n]
    b = (prefix + filler * n)[:n]
    return a, b, b[:n - len(term)] + term


class LinearTest(unittest.TestCase):
    def test_every_regex_is_in_the_table(self):
        seen = set()
        for path in MODULES:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and \
                        isinstance(node.func.value, ast.Name) and node.func.value.id == "re" and node.args:
                    self.assertIsInstance(node.args[0], ast.Constant)
                    seen.add(node.args[0].value)
        self.assertEqual(seen, set(REGEX_CASES))

    def test_every_regex_is_linear(self):
        for pattern, (how, prefix, filler, term) in REGEX_CASES.items():
            rx = re.compile(pattern)
            for i, text in enumerate(worst_cases(prefix, filler, term)):
                started = time.monotonic()
                getattr(rx, how)(text)
                self.assertLess(time.monotonic() - started, 10, (pattern, i))

    def test_every_scanner_is_linear(self):
        for dialect, prefix, filler, term in SCANNER_CASES:
            for i, text in enumerate(worst_cases(prefix, filler, term)):
                started = time.monotonic()
                for _ in datafiles._tokens(text, dialect):
                    pass
                self.assertLess(time.monotonic() - started, 30, (prefix, filler, i))

    def test_parsers_on_hostile_texts(self):
        em = engine.Emitter("S-t", "a", safety.Budget(), "tool:data@1")
        texts = {"_yaml": "openapi: 3\n  /" + ":" * FIVE_MIB + " x\n" + "  /a:" + " " * 1000 + "x\n",
                 "_graphql": "type Query {" * 60_000, "_proto": "message a {" * 60_000 + "rpc x(" * 60_000}
        for name, text in texts.items():
            started = time.monotonic()
            getattr(datafiles, name)(datafiles._File(em, ".", None), text)
            self.assertLess(time.monotonic() - started, 30, name)


# ------------------------------------------------------------------------------------------------ the package scan

class PackageScanTest(unittest.TestCase):
    def test_the_lanes_run_load_and_fetch_nothing(self):
        for path in MODULES:
            src = path.read_text(encoding="utf-8")
            child = ["import subprocess", "subprocess."] if path.name != "datafiles.py" else []
            for bad in child + ["os.system", "ctypes", "importlib", "git_ls_files", "_git(", "shell=", "os.exec",
                                "os.spawn", "extractall", ".extract(", "socket", "urlopen", "load_extension",
                                "executescript"]:
                self.assertNotIn(bad, src, f"{path.name}: {bad}")
            # the data lane starts one program, its own reader of a SQLite schema (Python 3.10)
            self.assertEqual(src.count("subprocess.Popen("), 1 if path.name == "datafiles.py" else 0)
            self.assertEqual(re.findall(r"subprocess\.(run|call|check_call|check_output|getoutput)\b", src), [])
            self.assertIsNone(re.search(r"(?<![\w.])(exec|eval|compile|__import__)\(", src), path.name)
            for node in ast.walk(ast.parse(src, feature_version=(3, 10))):
                if isinstance(node, ast.ImportFrom) and node.module == "bp.study":
                    self.assertTrue({a.name for a in node.names} <= {"engine", "keys", "safety"}, path.name)


# ------------------------------------------------------------------------------------------------ compare

STATEMENT = "the vendor's licence allows analysis"


class CompareBase(TempProject):
    def args(self, a="S-a", b="S-b", id=None, replace=False, json_=False):
        return argparse.Namespace(study1=a, study2=b, id=id, replace=replace, json=json_, cmd="study compare")

    def compare(self, *args, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = compare.command("compare", self.args(*args, **kw), self.root)
        self.assertEqual(code, 0)
        return out.getvalue()

    def fails(self, error, *args, **kw):
        with self.assertRaises(BlueprintError) as cm:
            self.compare(*args, **kw)
        self.assertEqual(cm.exception.error, error, cm.exception.message)
        return cm.exception

    def versions(self, own=True, **kw):
        a, b, facts = FT.make_version_pair(self.tmp / "vp")
        self.study(a, sid="S-a", own=own, authorization=None if own else STATEMENT)
        self.study(b, sid="S-b", own=own, authorization=None if own else STATEMENT)
        return facts

    def path(self, sid, name):
        return self.root / ".blueprint" / "studies" / sid / name

    def study_json(self, sid):
        return json.loads(self.path(sid, "study.json").read_text(encoding="utf-8"))

    def write_study(self, sid, obj):
        self.path(sid, "study.json").write_text(json.dumps(obj), encoding="utf-8")

    def make(self, sid, records, kind="data", **changes):
        """A hand-written study: records are (kind, key, path, data) or dicts."""
        lines = []
        for r in records:
            if isinstance(r, tuple):
                rkind, key, path, data = r
                r = evidence.make_record(sid, rkind, key, "A claim.", "observed",
                                         {"artifact": "a", "path": path, "line": None, "offset": None,
                                          "digest": "sha256:" + "a" * 64, "excerpt": None}, data, by="agent:t")
            lines.append(json.dumps(r))
        study = dict(evidence.notes_study(), id=sid, kind=kind, lanes=["data"])
        study["coverage"] = evidence.empty_coverage()
        study["counts"] = evidence.counts_of([json.loads(x) for x in lines])
        study.update(changes)
        folder = self.path(sid, "")
        folder.mkdir(parents=True, exist_ok=True)
        self.write_study(sid, study)
        self.path(sid, "evidence.jsonl").write_text("".join(x + "\n" for x in lines), encoding="utf-8")

    def behaviours(self, sid, items):
        self.path(sid, "behaviours.json").write_text(json.dumps({"study": sid, "behaviours": items}), encoding="utf-8")

    def out(self, sid="S-a-vs-b"):
        return {(r["kind"], r["key"], r["source"]["path"]): r for r in self.records(sid)}


class CompareTest(CompareBase):
    def test_added_removed_changed_from_two_versions(self):
        facts = self.versions()
        out = self.compare()
        got = self.out()
        for name in ("added", "removed", "changed"):
            want = sorted(f"{x['kind']} {x['key']}" for x in facts[name])
            self.assertEqual(sorted(k for kind, k, _ in got if kind == f"compare.{name}"), want, name)
        self.assertEqual(len(got), 5)
        changed = got[("compare.changed", "data.endpoint GET /items", ".")]
        self.assertEqual(changed["data"], {"before": facts["changed"][0]["before"],
                                           "after": facts["changed"][0]["after"]})
        old = next(r for r in self.records("S-a") if r["key"] == "GET /items")
        new = next(r for r in self.records("S-b") if r["key"] == "GET /items")
        self.assertEqual(changed["links"], [old["id"], new["id"]])
        self.assertEqual(changed["source"], new["source"])
        self.assertEqual(changed["basis"], "derived")
        self.assertEqual(changed["by"], f"tool:compare@{compare.TOOL_VERSION}")
        removed = got[("compare.removed", "data.schema-type Error", ".")]
        self.assertEqual(removed["source"]["digest"], self.records("S-a")[0]["source"]["digest"])
        self.assertEqual(removed["data"], {"before": {"kind": "schema"}, "after": None})
        self.assertEqual(removed["limitations"], [])
        self.assertIn("2 added, 2 removed, 1 changed", out)
        self.assertIn("  data.schema-type ArchiveRequest", out)
        self.assertNotIn("Not committed", out)
        self.assertNotIn("Truncated", out)

    def test_the_study_it_writes(self):
        self.versions()
        self.compare()
        s = self.study_json("S-a-vs-b")
        self.assertEqual((s["kind"], s["lanes"], s["limits"]), ("compare", ["compare"], safety.LIMITS))
        self.assertEqual(s["target"], {"name": "S-a vs S-b", "path": None, "digest": None, "size": None, "own": True})
        self.assertEqual(s["authorization"]["statement"],
                         "comparison of S-a (the user's own software) and S-b (the user's own software)")
        self.assertIsNone(s["authorization"]["by"])
        self.assertEqual(s["coverage"], dict(evidence.empty_coverage()))
        self.assertEqual(s["counts"]["evidence"], 5)
        self.assertFalse(self.path("S-a-vs-b", ".gitignore").exists())
        self.assertIn('"study": "S-a-vs-b"', (self.root / ".blueprint/log.jsonl").read_text(encoding="utf-8"))

    def test_own_only_when_both_are(self):
        self.versions()
        for a, b in ((False, True), (True, False), (False, False)):
            for sid, own in (("S-a", a), ("S-b", b)):
                s = self.study_json(sid)
                s["target"]["own"] = own
                self.write_study(sid, s)
            out = self.compare(replace=True)
            self.assertIs(self.study_json("S-a-vs-b")["target"]["own"], False)
            self.assertEqual(self.path("S-a-vs-b", ".gitignore").read_bytes(), b"*\n")
            self.assertIn("Not committed: remove .gitignore in the study folder to share it.", out)

    def test_the_statement_is_cut_after_scrubbing(self):
        self.versions()
        secret = SECRETS[0]
        for sid in ("S-a", "S-b"):
            s = self.study_json(sid)
            s["authorization"]["statement"] = "w " * 82 + "see " + secret + "\nmore text " * 20
            self.write_study(sid, s)
        self.compare()
        text = self.study_json("S-a-vs-b")["authorization"]["statement"]
        self.assertLess(len(text), 500)
        self.assertNotIn("AKIA", text)
        self.assertNotIn("\n", text)
        part = text.split("S-a (", 1)[1].split(") and S-b", 1)[0]
        self.assertGreater(len(part), 160)
        self.assertLessEqual(len(part), compare.STATEMENT_CUT)

    def test_a_statement_that_names_a_path_is_redacted(self):
        self.versions()
        s = self.study_json("S-a")
        s["authorization"]["statement"] = "I wrote the app kept in /home/someone/private/app today"
        self.write_study("S-a", s)
        self.compare()
        self.assertNotIn("/home/someone", self.study_json("S-a-vs-b")["authorization"]["statement"])

    def test_not_authorized_without_a_statement(self):
        self.versions()
        clean = self.study_json("S-b")
        for value in (None, {}, {"statement": None}, {"statement": "   "}, {"statement": 7}, {"statement": ["x" * 20]},
                      {"statement": "x" * 2001}, "own"):
            self.write_study("S-b", dict(clean, authorization=value))
            e = self.fails("not-authorized")
            self.assertEqual((e.code, e.entry), (3, "study S-b"))
            self.assertEqual(e.next, "study it again with --authorization or --own, then run the same command again")
        self.assertFalse(self.path("S-a-vs-b", "").exists())

    def test_the_default_id(self):
        self.assertEqual(compare._default_id("S-acme-1", "S-acme-2"), "S-acme-1-vs-acme-2")
        long = "S-" + "a" * 20 + "-" + "b" * 20
        self.assertEqual(compare._default_id(long, long), "S-" + "a" * 20 + "-vs-" + "a" * 20)
        self.make(long, [])
        self.make("S-" + "c" * 48, [])
        self.compare(long, "S-" + "c" * 48)
        self.assertTrue(self.path("S-" + "a" * 20 + "-vs-" + "c" * 21, "study.json").is_file())

    def test_id_replace_and_refusals(self):
        self.versions()
        self.compare(id="S-mine")
        self.assertEqual(self.fails("study-exists", id="S-mine").code, 1)
        self.compare(id="S-mine", replace=True)
        for bad in ("", "x", "S-notes", "S-A"):
            self.assertEqual(self.fails("usage", id=bad).code, 64, bad)
        for own in ("S-a", "S-b"):
            self.assertEqual(self.fails("usage", id=own, replace=True).code, 64)
        self.assertEqual(self.records("S-a")[0]["study"], "S-a")
        self.fails("study-not-found", "S-a", "S-none")
        self.fails("study-not-found", "../x", "S-a")
        self.make("S-web", [], kind="web")
        self.assertEqual(self.fails("compare-mismatch", "S-a", "S-web").code, 1)

    def test_replace_keeps_cited_records(self):
        self.versions()
        self.compare()
        cited = self.records("S-a-vs-b")[0]["id"]
        self.behaviours("S-a", [{"id": "B-x", "evidence": [cited]}])
        self.make("S-b", [], authorization={"statement": STATEMENT})
        self.make("S-a", [], authorization={"statement": STATEMENT})
        self.compare(replace=True)
        kept = self.records("S-a-vs-b")
        self.assertEqual([(r["id"], r["superseded"]) for r in kept if r["kind"].startswith("compare.")
                          and "behaviour" not in r["kind"]], [(cited, True)])

    def test_same_key_in_several_files_and_aggregates(self):
        self.make("S-a", [("source.env", "K", "a.js", {}), ("source.env", "K", "b.js", {}),
                          ("source.language", "Go", None, {"files": 1}), ("web.route", "/x", "moved.js", {})])
        self.make("S-b", [("source.env", "K", "a.js", {}), ("source.env", "K", "c.js", {}),
                          ("source.language", "Go", None, {"files": 2}), ("web.route", "/x", "new.js", {})])
        self.compare()
        self.assertEqual(sorted((k, key, p or "") for k, key, p in self.out()), [
            ("compare.added", "source.env K", "c.js"), ("compare.added", "web.route /x", "new.js"),
            ("compare.changed", "source.language Go", ""), ("compare.removed", "source.env K", "b.js"),
            ("compare.removed", "web.route /x", "moved.js")])

    def test_several_records_of_one_identity(self):
        def rec(sid, n):
            return evidence.make_record(sid, "note.x", "k", f"Claim {n}.", "observed",
                                        {"artifact": "a", "path": "p", "line": n + 1, "offset": None,
                                         "digest": None, "excerpt": None}, {"v": n}, by="agent:t")
        self.make("S-a", [rec("S-a", 1), rec("S-a", 2), rec("S-a", 3)])
        self.make("S-b", [rec("S-b", 3), rec("S-b", 4)])
        self.compare()
        got = sorted((r["kind"], json.dumps(r["data"], sort_keys=True)) for r in self.records("S-a-vs-b"))
        self.assertEqual([k for k, _ in got], ["compare.changed", "compare.removed"])
        self.assertEqual(compare._pairs([(b"1", "a"), (b"1", "b")], [(b"1", "c")]), ([], [(b"1", "b")], []))

    def test_trace_and_superseded_records_are_ignored(self):
        old = evidence.make_record("S-a", "note.x", "k", "C.", "observed", {"artifact": "a", "path": "p"}, {},
                                   by="agent:t")
        self.make("S-a", [dict(old, superseded=True), ("trace.file", "s -> a", "a", {})])
        self.make("S-b", [("trace.file", "s -> b", "b", {})])
        self.assertIn("0 added, 0 removed, 0 changed", self.compare())
        self.assertEqual(self.records("S-a-vs-b"), [])

    def test_truncated_sides_say_so(self):
        self.versions()
        for sid, value in (("S-a", True), ("S-b", True), ("S-a", None), ("S-b", "no")):
            clean = self.study_json(sid)
            changed = copy.deepcopy(clean)
            changed["coverage"]["truncated"] = value
            self.write_study(sid, changed)
            out = self.compare(replace=True)
            records = self.records("S-a-vs-b")
            self.assertTrue(all(compare.TRUNCATED_NOTE in r["limitations"] and r["coverage"] == "partial"
                                for r in records), (sid, value))
            self.assertTrue(self.study_json("S-a-vs-b")["coverage"]["truncated"])
            self.assertIn("Truncated", out)
            self.write_study(sid, clean)

    def test_a_side_that_skipped_files_says_so(self):
        self.versions()
        clean = self.study_json("S-b")
        for skipped, noted in (({"too-large": 1}, True), ({"unsupported": 3}, False), (None, True)):
            changed = copy.deepcopy(clean)
            changed["coverage"]["skipped"] = skipped
            self.write_study("S-b", changed)
            self.compare(replace=True)
            for r in self.records("S-a-vs-b"):
                # S-b lacks only what was removed
                want = noted and r["kind"] == "compare.removed"
                self.assertEqual(compare.UNREAD_NOTE in r["limitations"], want, (skipped, r["kind"]))
        self.write_study("S-b", clean)
        a = self.study_json("S-a")
        a["coverage"]["skipped"] = {"malformed": 1}
        self.write_study("S-a", a)
        self.compare(replace=True)
        for r in self.records("S-a-vs-b"):
            self.assertEqual(compare.UNREAD_NOTE in r["limitations"], r["kind"] == "compare.added")

    def test_a_fact_the_engine_refused_may_only_be_unread(self):
        # the second file names a folder of this machine where the first does not: that record is not stored
        def api(value):
            return json.dumps({"openapi": "3.0.0", "paths": {"/a": {"get": {"operationId": value}}}})
        for value, sid in (("readA", "S-a"), (str(self.tmp / "target"), "S-b")):
            self.study(self.put("api.json", api(value)).parent, sid, replace=True)
        self.assertEqual((self.facts("S-a") != {}, self.facts("S-b")), (True, {}))
        self.compare(replace=True)
        removed = [r for r in self.records("S-a-vs-b") if r["kind"] == "compare.removed"]
        self.assertEqual([r["limitations"] for r in removed], [[compare.UNREAD_NOTE]])

    def test_damaged_lines_are_counted_and_said(self):
        self.versions()
        with self.path("S-b", "evidence.jsonl").open("a", encoding="utf-8") as f:
            f.write("{nope\n")
            base = {"id": "ev-" + "0" * 16, "study": "S-b", "kind": "note.x", "key": "k", "claim": "c",
                    "basis": "observed"}
            for n, change in enumerate(({"source": {"artifact": "a", "path": "/abs"}},
                                        {"source": {"artifact": "a/b"}}, {"source": {"artifact": 1}},
                                        {"source": {"artifact": "a"}, "data": [1]},
                                        {"source": {"artifact": "a"}, "data": {"x": 1}, "superseded": "yes",
                                         "claim": ""}), 1):
                f.write(json.dumps(dict(base, id="ev-%016x" % n, **change)) + "\n")
        study = self.study_json("S-b")
        study["counts"]["evidence"] += 5        # the five have the shape of a record; the first line has not
        self.write_study("S-b", study)
        self.compare()
        notes = self.study_json("S-a-vs-b")["coverage"]["notes"]
        self.assertEqual(notes, ["5 line(s) of the evidence of S-b could not be used"])
        records = self.records("S-a-vs-b")
        self.assertTrue(records and all(compare.DAMAGED_NOTE in r["limitations"] for r in records))

    def test_a_bad_digest_or_a_value_with_no_canonical_form(self):
        rec = evidence.make_record("S-b", "note.x", "k", "C.", "observed", {"artifact": "a", "path": "p"}, {},
                                   by="agent:t")
        self.make("S-a", [])
        self.make("S-b", [dict(rec, source=dict(rec["source"], digest="nonsense"))])
        self.compare()
        [r] = self.records("S-a-vs-b")
        self.assertIsNone(r["source"]["digest"])
        real = core.canonical_json
        for error in (ValueError, RecursionError):
            def canonical(value):
                if value == {"odd": 1}:
                    raise error("x")
                return real(value)

            self.make("S-b", [("note.x", "k", "p", {}), ("note.x", "j", "p", {})])
            text = self.path("S-b", "evidence.jsonl").read_text(encoding="utf-8")
            self.path("S-b", "evidence.jsonl").write_text(text.replace('"data": {}', '"data": {"odd": 1}', 1),
                                                           encoding="utf-8")
            with mock.patch.object(compare.core, "canonical_json", canonical):
                self.assertIsNone(compare._canonical({"odd": 1}), error)

    def test_a_study_that_appears_meanwhile_is_not_overwritten(self):
        self.versions()
        self.compare()
        with mock.patch.object(engine, "check_new_id", lambda root, sid, replace: sid):
            self.fails("study-exists")

    def test_equal_duplicates_pair_from_the_lowest_id(self):
        self.assertEqual(compare._pairs([(b"1", "b"), (b"1", "a")], [(b"1", "c")]), ([], [(b"1", "b")], []))

    def test_damaged_studies_are_bad_study(self):
        self.versions()
        self.path("S-b", "evidence.jsonl").unlink()
        self.fails("bad-study")
        self.path("S-b", "evidence.jsonl").mkdir()
        self.fails("bad-study")
        self.path("S-b", "evidence.jsonl").rmdir()
        self.path("S-b", "evidence.jsonl").write_bytes(b"")
        study = self.study_json("S-b")
        study["counts"]["evidence"] = 0
        self.write_study("S-b", study)
        self.compare()
        for body in ("{", "[]", '{"behaviours": 1}', "\xff"):
            self.path("S-a", "behaviours.json").write_text(body, encoding="latin-1")
            self.fails("bad-study", replace=True)
        self.path("S-a", "behaviours.json").unlink()
        self.path("S-a", "behaviours.json").mkdir()
        self.fails("bad-study", replace=True)
        self.path("S-a", "behaviours.json").rmdir()
        self.path("S-a", "study.json").write_text("{", encoding="utf-8")
        self.fails("bad-study", replace=True)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_named_pipes_are_not_opened(self):
        self.versions()
        for name in ("evidence.jsonl", "behaviours.json"):
            keep = self.path("S-b", name)
            data = keep.read_bytes() if keep.exists() else None
            if data is not None:
                keep.unlink()
            os.mkfifo(keep)
            self.fails("bad-study")
            keep.unlink()
            if data is not None:
                keep.write_bytes(data)

    def test_behaviours(self):
        def beh(n, key, then, **more):
            return dict({"id": f"B-{n}", "trigger": {"kind": "route", "key": key}, "when": "w", "then": then,
                         "evidence": [], "status": "candidate"}, **more)
        self.make("S-a", [])
        self.make("S-b", [])
        self.behaviours("S-a", [beh(1, "GET /same", "t", title="old"), beh(2, "GET /gone", "t"),
                                beh(3, "GET /change", "t"), {"id": "B-x"}, 7, beh(4, "", "t")])
        self.behaviours("S-b", [beh(9, "GET /same", "t", title="new", evidence=["ev-" + "1" * 16]),
                                beh(5, "GET /change", "u"), beh(6, "GET /new", "t", mustNot=5)])
        self.compare()
        got = {(r["kind"], r["key"]): r["data"] for r in self.records("S-a-vs-b")}
        blank = {"given": None, "when": "w", "mustNot": None, "status": "candidate"}
        self.assertEqual(got, {
            ("compare.behaviour-added", "route GET /new"): {"before": None, "after": dict(blank, then="t")},
            ("compare.behaviour-removed", "route GET /gone"): {"before": dict(blank, then="t"), "after": None},
            ("compare.behaviour-changed", "route GET /change"): {"before": dict(blank, then="t"),
                                                                 "after": dict(blank, then="u")}})
        self.assertIn("3 behaviour(s) of S-a without a usable trigger were not compared",
                      self.study_json("S-a-vs-b")["coverage"]["notes"])

    def test_the_caps(self):
        self.make("S-a", [])
        self.make("S-b", [("note.x", "k%d" % i, "p", {}) for i in range(6)])
        with mock.patch.dict(safety.LIMITS, {"evidencePerKind": 4}):
            self.compare()
        all_ids = []
        with mock.patch.dict(safety.LIMITS, {"evidence": 3}):
            self.compare(replace=True)
        self.assertEqual(len(self.records("S-a-vs-b")), 3)
        s = self.study_json("S-a-vs-b")
        self.assertEqual((s["coverage"]["truncated"], s["coverage"]["stoppedBy"]), (True, "evidence-limit"))
        self.assertIn("more than 3 records; the 3 with the lowest ids were kept", s["coverage"]["notes"])
        low = [r["id"] for r in self.records("S-a-vs-b")]
        self.compare(replace=True)
        all_ids = [r["id"] for r in self.records("S-a-vs-b")]
        self.assertEqual(low, sorted(all_ids)[:3])
        with mock.patch.dict(safety.LIMITS, {"evidencePerKind": 4}):
            self.compare(replace=True)
        self.assertEqual([r["id"] for r in self.records("S-a-vs-b")], sorted(all_ids)[:4])
        self.assertIn("compare.added: more than 4 records; the 4 with the lowest ids were kept",
                      self.study_json("S-a-vs-b")["coverage"]["notes"])

    def test_long_lists_are_cut_in_the_output(self):
        self.make("S-a", [])
        self.make("S-b", [("note.x", "k%02d" % i, "dir/p", {}) for i in range(23)])
        out = self.compare()
        self.assertIn("added (23):", out)
        self.assertIn("  note.x k19 (dir/p)", out)
        self.assertNotIn("k20", out)
        self.assertIn("  and 3 more", out)
        self.assertIn("evidence list --study S-a-vs-b", out)

    def test_values_the_record_rules_refuse_are_said(self):
        self.make("S-a", [])
        self.make("S-b", [("note.x", "k", "p", {})])
        with mock.patch.object(evidence, "make_record", side_effect=ValueError):
            self.compare()
        self.assertIn("1 difference(s) were not stored: a value the record rules refuse",
                      self.study_json("S-a-vs-b")["coverage"]["notes"])

    def test_the_cli_and_determinism(self):
        self.versions()
        r = self.cli("study", "compare", "S-a", "S-b", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        env = json.loads(r.stdout)
        self.assertEqual((env["ok"], env["command"]), (True, "study compare"))
        data = env["data"]
        self.assertEqual((data["added"], data["removed"], data["changed"], data["study"]["id"]),
                         (2, 2, 1, "S-a-vs-b"))
        first = self.path("S-a-vs-b", "evidence.jsonl").read_bytes()
        lines = self.path("S-b", "evidence.jsonl").read_text(encoding="utf-8").splitlines(True)
        self.path("S-b", "evidence.jsonl").write_text("".join(reversed(lines)), encoding="utf-8")
        r = self.cli("study", "compare", "S-a", "S-b")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--replace", r.stderr)
        r = self.cli("study", "compare", "S-a", "S-b", "--replace")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.path("S-a-vs-b", "evidence.jsonl").read_bytes(), first)
        s = self.study_json("S-a")
        del s["authorization"]
        self.write_study("S-a", s)
        r = self.cli("study", "compare", "S-a", "S-b", "--replace", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["error"]["code"]), (3, "not-authorized"))


# ------------------------------------------------------------------------------------------------ review round 1

def varint(n):
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append(0x80 | (n & 0x7F))
        n >>= 7
    return bytes(reversed(out))


def shared_chain_db(path, rows, size, kind="view", columns=""):
    """A database whose sqlite_master rows all continue in one overflow chain: each row is a view (or a table with a
    column default) with its own name and the same literal of about `size` bytes. SQLite does not notice when it
    reads."""
    page, local = 4096, (4096 - 12) * 32 // 255 - 23

    def payload(i, fill):
        name = ("v%07d" % i).encode()
        if columns:
            sql, root, serial = b"CREATE TABLE " + name + f"({columns})".encode() + b" " * fill, b"\x02", 1
        elif kind == "view":
            sql, root, serial = b"CREATE VIEW " + name + b" AS SELECT '" + b"a" * fill + b"'", b"", 8
        else:
            sql, root, serial = b"CREATE TABLE " + name + b"(a DEFAULT '" + b"a" * fill + b"')", b"\x02", 1
        word = kind.encode()
        types = b"".join(varint(13 + 2 * len(t)) for t in (word, name, name)) + bytes([serial])
        types += varint(13 + 2 * len(sql))
        return bytes([len(types) + 1]) + types + word + name + name + root + sql

    fill = size + (-(len(payload(0, size)) - local)) % (page - 4)   # so that every row keeps `local` bytes
    total = len(payload(0, fill))
    assert (total - local) % (page - 4) == 0
    per_leaf = 7
    leaves = [list(range(i, min(i + per_leaf, rows))) for i in range(0, rows, per_leaf)]
    first_leaf = 3
    first_chain = first_leaf + len(leaves)
    chain = payload(0, fill)[local:]
    pages = first_chain + len(chain) // (page - 4) - 1

    def btree(flag, cells, start=0, right=None):
        head = 12 if right else 8
        body, at, pointers = bytearray(page), page, []
        for cell in cells:
            at -= len(cell)
            body[at:at + len(cell)] = cell
            pointers.append(at)
        header = struct.pack(">BHHHB", flag, 0, len(cells), at % 65536, 0)
        if right:
            header += struct.pack(">I", right)
        header += b"".join(struct.pack(">H", p) for p in pointers)
        assert start + head + 2 * len(cells) <= at
        body[start:start + len(header)] = header
        return body

    top = btree(5, [struct.pack(">I", first_leaf + n) + varint(leaf[-1] + 1) for n, leaf in enumerate(leaves[:-1])],
                100, first_leaf + len(leaves) - 1)
    top[:100] = (b"SQLite format 3\x00" + struct.pack(">HBBBBBB", page, 1, 1, 0, 64, 32, 32)
                 + struct.pack(">IIIIIIIIIIII", 1, pages, 0, 0, 1, 4, 0, 0, 1, 0, 0, 0) + bytes(20)
                 + struct.pack(">II", 1, 3045000))
    with open(path, "wb") as f:
        f.write(top)
        f.write(btree(13, []))
        for leaf in leaves:
            f.write(btree(13, [varint(total) + varint(i + 1) + payload(i, fill)[:local] + struct.pack(">I", first_chain)
                               for i in leaf]))
        step = page - 4
        for n in range(len(chain) // step):
            after = first_chain + n + 1 if (n + 1) * step < len(chain) else 0
            f.write(struct.pack(">I", after) + chain[n * step:(n + 1) * step])
    return Path(path)


def sized_bplist(objects, top=0, offset_size=4, ref_size=2, offsets=None):
    """A binary plist with chosen table widths; objects may be a function of the reference width."""
    items = objects(lambda r: r.to_bytes(ref_size, "big")) if callable(objects) else objects
    out, at = bytearray(b"bplist00"), []
    for o in items:
        at.append(len(out))
        out += o
    table = len(out)
    for off in (offsets(at, table) if offsets else at):
        out += off.to_bytes(offset_size, "big")
    out += b"\x00" * 6 + struct.pack(">BBQQQ", offset_size, ref_size, len(items), top, table)
    return bytes(out)


class HeapTest(TempProject):
    """M2: what SQLite itself does before the first row is bounded by its allocator."""

    def db(self, rows, size, kind):
        (self.tmp / "target").mkdir(exist_ok=True)
        return shared_chain_db(self.tmp / "target" / "s.db", rows, size, kind)

    def test_the_builder_makes_a_database_sqlite_reads(self):
        for kind in ("view", "table"):
            path = self.db(20, 9000, kind)
            con = sqlite3.connect(str(path))
            got = con.execute("SELECT count(*), sum(length(sql) > 9000) FROM sqlite_master").fetchone()
            con.close()
            self.assertEqual(got, (20, 20), kind)
            self.study(path, replace=True)
            self.assertEqual(len(self.records()), 20, kind)

    def test_rows_that_share_one_chain_stop_at_the_memory_limit(self):
        for kind in ("view", "table"):
            path = self.db(400, datafiles.SQL_MAX - 8192, kind)     # each statement short enough to be parsed
            self.assertLess(path.stat().st_size, 4 * 1024 * 1024)
            started = time.monotonic()
            study = self.study(path, replace=True)
            self.assertLess(time.monotonic() - started, 15, kind)
            self.assertEqual((study["coverage"]["skipped"], study["coverage"]["stoppedBy"], self.records()),
                             ({"limit": 1}, None, []), kind)
            self.assertIn(datafiles.MEMORY_NOTE, study["coverage"]["notes"], kind)

    def proxy(self, answer, log=None):
        real = sqlite3.connect

        class Proxy:
            def __init__(self, con):
                object.__setattr__(self, "con", con)

            def execute(self, sql, *a):
                if log is not None:
                    log.append(sql)
                return answer(self.con, sql, a)

            def __getattr__(self, name):
                return getattr(self.con, name)

            def __setattr__(self, name, value):
                setattr(self.con, name, value)

        return mock.patch.object(sqlite3, "connect", lambda *a, **k: Proxy(real(*a, **k)))

    def test_the_limit_is_set_and_read_back_before_the_schema(self):
        path, _ = FT.make_sqlite(self.tmp / "target" / "a.db")
        log = []
        with self.proxy(lambda con, sql, a: con.execute(sql, *a), log):
            self.study(path)
        schema = log.index(HELPER.SCHEMA_QUERY)
        self.assertEqual(datafiles.HEAP_LIMIT, 256 * 1024 * 1024)
        self.assertLess(log.index(f"PRAGMA hard_heap_limit={datafiles.HEAP_LIMIT}"),
                        log.index("PRAGMA hard_heap_limit"))
        self.assertLess(log.index("PRAGMA hard_heap_limit"), schema)

    def test_without_the_limit_no_schema_is_read(self):
        path, _ = FT.make_sqlite(self.tmp / "target" / "a.db")
        for ask, told in (("PRAGMA hard_heap_limit", []), ("PRAGMA hard_heap_limit", [(0,)]),
                          ("PRAGMA hard_heap_limit", [(datafiles.HEAP_LIMIT * 2,)]),
                          ("PRAGMA compile_options", [("DEFAULT_MEMSTATUS=0",)])):
            log = []

            def answer(con, sql, a, ask=ask, told=told):
                if sql == ask:
                    return con.execute("SELECT 1 WHERE 0") if not told else con.execute("VALUES (%r)" % told[0][0])
                return con.execute(sql, *a)

            with self.proxy(answer, log):
                study = self.study(path, replace=True)
            self.assertNotIn(HELPER.SCHEMA_QUERY, log, (ask, told))
            self.assertEqual((study["coverage"]["skipped"], self.records()), ({"limit": 1}, []), (ask, told))
            self.assertIn(datafiles.NO_HEAP_NOTE, study["coverage"]["notes"])

    def test_out_of_memory_is_a_limit_not_damage(self):
        path, _ = FT.make_sqlite(self.tmp / "target" / "a.db")
        for error in (MemoryError(), sqlite3.OperationalError("out of memory")):
            with mock.patch.object(sqlite3, "connect", side_effect=error):
                study = self.study(path, replace=True)
            self.assertEqual(study["coverage"]["skipped"], {"limit": 1}, error)
            self.assertIn(datafiles.MEMORY_NOTE, study["coverage"]["notes"])

    def test_the_time_limit_is_looked_at_often(self):
        self.assertLessEqual(datafiles.PROGRESS_STEP, 50)
        self.assertGreaterEqual(datafiles.PROGRESS_STEP * datafiles.PROGRESS_CALLS, 20_000_000)


class PlistExpansionTest(TempProject):
    """M1: one node is opened once per path."""

    read, types = PlistTest.read, PlistTest.types

    def test_equal_keys_that_lead_back_cost_one_walk(self):
        def chain(width):
            objects = [b_str("k"), b"\x09"]
            below = 1
            for _ in range(6):
                objects.append(b_dict([(0, below)] * width))
                below = len(objects) - 1
            return bplist(objects, top=below)

        for name, small, big in (("cycle", bplist([b_str("k"), b_dict([(0, 1)])], top=1),
                                  bplist([b_str("k"), b_dict([(0, 1)] * 200)], top=1)),
                                 ("chain", chain(1), chain(20))):
            self.read(small)
            want = self.types()
            self.assertEqual(len(want), 6, name)
            started = time.monotonic()
            study = self.study(self.put("a.plist", big), replace=True, time_limit=30)
            self.assertLess(time.monotonic() - started, 5, name)
            self.assertEqual((self.types(), study["coverage"]["stoppedBy"]), (want, None), name)

    def test_the_header_checks(self):
        true = b"\x09"
        cases = {
            "offset width": sized_bplist([true], offset_size=9),
            "reference width": sized_bplist(lambda ref: [b"\xa1" + ref(1), true], ref_size=9),
            # the second offset points into the offset table, at a byte that reads as a bool
            "offset past the objects": sized_bplist(
                lambda ref: [b"\xa1" + ref(1), true], offsets=lambda at, table: [at[0], table + 3]),
            "length marker": sized_bplist(lambda ref: [b"\xdf\x20\x01" + ref(1) + ref(2), b_str("k"), true]),
        }
        good = sized_bplist(lambda ref: [b"\xdf\x10\x01" + ref(1) + ref(2), b_str("k"), true])
        self.read(good)
        self.assertEqual(self.types(), {"k": "bool"})
        for name, data in cases.items():
            study, records = self.read(data)
            self.assertEqual((study["coverage"]["skipped"], records), ({"malformed": 1}, []), name)


def _b(text):
    return FT._b64url(text)


PEM_KEY = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIFixtureKeyMaterial000000\n-----END RSA PRIVATE KEY-----"
SPLIT_SECRETS = [
    "AIza" + "FixtureNot-ARealKey-" + "0" * 20,
    "eyJ" + "hbGciOiJu-b25lIn0" + "." + _b('{"sub":"fixture"}') + "." + "fixturesig-nature0000",
    "xox" + "b-0000000000-FIXTUREFAKE00",
    "Bearer " + "fixturepart0000.fixturepiece-" + "1" * 12,
    PEM_KEY,
]
NAME_SECRETS = [FT.SECRETS[k] for k in ("aws-key", "google-api-key", "jwt", "stripe-live", "slack",
                                        "github-token", "bearer")] + SPLIT_SECRETS
# url-password, with and without the separators a tokenizer cuts at
NAME_SECRETS += ["db://u:" + p + "@h" for p in (FT.URL_PASSWORD, "fixtureurlpassword0000")]


def fragments(secret):
    """The secret and every piece a tokenizer could make of it that is long enough to matter."""
    pieces = [p for p in re.split(r"[\s.\-]+", secret) if len(p) >= 10 and p != "PRIVATE"]
    return [secret] + pieces + re.findall(r":([^:/@]{10,})@", secret)


def name_files(secret, folder):
    """The secret in every name position of every format."""
    q = json.dumps(secret)[1:-1]
    sql = secret.replace('"', '""')
    flat = " ".join(secret.split("\n"))
    files = {
        "types.graphql": "".join(f"{k} {secret} {{ a: Int }}\n" for k in ("type", "input", "enum", "interface"))
                         + f"union {secret} = A\nscalar {secret}\n",
        "fields.graphql": f"type Query {{ {secret}: Int }}\ntype Mutation {{ {secret}(x: Int): Int }}\n",
        "names.proto": f"message {secret} {{}}\nenum {secret} {{}}\nmessage Outer {{ message {secret} {{}} }}\n"
                       f"service {secret} {{ rpc Do(A) returns (B); }}\n",
        "rpc.proto": f"service S {{\n rpc {secret}(A) returns (B);\n rpc One({secret}) returns (B);\n"
                     f" rpc Two(A) returns ({secret});\n}}\n",
        "api.yaml": f"openapi: 3\npaths:\n  /{flat}:\n    get:\n  /x/{flat}:\n    put:\n",
        "api.json": json.dumps({"openapi": "3", "paths": {
            "/" + secret: {"get": {}}, "/ok": {"get": {"operationId": secret, "tags": [secret]}}},
            "components": {"schemas": {secret: {}}, "securitySchemes": {secret: {"type": "http"},
                                                                        "ok": {"type": secret}}}}),
        "swagger.json": json.dumps({"swagger": "2", "definitions": {secret: {}},
                                    "securityDefinitions": {secret: {"type": "x"}}}),
        "intro.json": json.dumps({"__schema": {"types": [{"name": secret, "kind": "OBJECT"}, {
            "name": "Query", "kind": "OBJECT", "fields": [{"name": secret}]}]}}),
        "keys.plist": plistlib.dumps({secret: 1, "outer": {secret: 2}}),
        "keys2.plist": plistlib.dumps({secret: 1, "outer": [{secret: 2}]}, fmt=plistlib.FMT_BINARY),
    }
    for name, data in files.items():
        (folder / name).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    for n, ddl in enumerate((
            [f'CREATE TABLE "{sql}" (a)', f'CREATE INDEX i ON "{sql}" (a)',
             f'CREATE TRIGGER g AFTER INSERT ON "{sql}" BEGIN SELECT 1; END'],
            [f'CREATE TABLE t ("{sql}" INT, b "{sql}")'],
            ['CREATE TABLE t (a)', f'CREATE VIEW "{sql}" AS SELECT 1', f'CREATE INDEX "{sql}" ON t (a)'],
            ['CREATE TABLE t (a)', f'CREATE TRIGGER "{sql}" AFTER INSERT ON t BEGIN SELECT 1; END'],
            [f"CREATE TABLE t (x {flat})"], [f"CREATE TABLE t ({flat} INT)"])):
        con = sqlite3.connect(str(folder / f"s{n}.db"))
        for statement in ddl:
            try:
                con.execute(statement)
            except sqlite3.DatabaseError:
                pass    # a secret that is not a valid bare identifier
        con.commit()
        con.close()


class _NoSecrets:
    spans = []

    def __init__(self, text):
        pass

    def overlaps(self, start, end):
        return False


class NameSecretTest(TempProject):
    """M3: no part of a secret is stored because it stands where a name is expected."""

    def leaks(self, secret, sid):
        folder = self.tmp / sid
        folder.mkdir()
        name_files(secret, folder)
        self.study(folder, sid=sid)
        base = self.root / ".blueprint" / "studies" / sid
        text = "".join(p.read_text(encoding="utf-8") for p in base.iterdir() if p.is_file())
        return [f for f in fragments(secret) for form in walk_strings(f) if form in text]

    def test_a_name_that_is_wholly_a_secret_is_not_stored_as_a_placeholder(self):
        for n, secret in enumerate(NAME_SECRETS):
            self.leaks(secret, f"S-p{n}")
            stored = [json.dumps([r["key"], r.get("data")]) for r in self.records(f"S-p{n}")
                      if r["kind"] != "secret.embedded"]
            self.assertTrue(stored)
            self.assertEqual([x for x in stored if "<secret:" in x], [], (n, secret[:8]))

    def test_pieces_in_sqlite_names(self):
        bearer = "Bearer " + "fixtureunquoted" + "0" * 12     # valid as a bare column name and type
        path = self.sql("p.db", f"CREATE TABLE t ({bearer} INT, kept INT)")
        self.study(path)
        # "t" is a letter of the secret as well: a name is judged where it stands, not by its spelling
        self.assertEqual(self.facts()[("data.table", "t")], {"columns": [{"name": "kept", "type": "INT"}]})
        # names of sqlite_master that are a piece of a secret of the statement
        secret = FT.SECRETS["jwt"]
        sql = f"CREATE VIEW x AS SELECT '{secret}'"
        piece = secret.split(".")[2]
        quoted = f'CREATE TABLE "{secret}" (a)'
        for n, row in enumerate((("view", piece, "x", sql), ("trigger", "g", piece, sql),
                                 ("table", secret, "t", quoted))):
            with mock.patch.object(datafiles, "_schema", lambda p, b, row=row: ([row], None)):
                study = self.study(path, sid=f"S-m{n}")
            self.assertEqual(self.records(f"S-m{n}"), [], row[0])
            self.assertIn(datafiles.SECRET_NAME_NOTE, study["coverage"]["notes"])

    def test_a_name_outside_the_secret_that_spells_a_piece_of_it_is_kept(self):
        piece = "fixtureunquoted"
        self.study(self.sql("k.db", f"CREATE TABLE {piece} (a DEFAULT 'Bearer {piece}{'0' * 12}')"))
        self.assertEqual(self.keys("data.table"), [piece])

    def test_nothing_is_named_after_a_dropped_name(self):
        aws = FT.SECRETS["aws-key"]
        self.put("a.proto", f"message {aws} {{ message Inner {{ enum Deep {{ A = 0; }} }} }}\n"
                            f"service {aws} {{ rpc Do(A) returns (B); }}\nmessage Kept {{}}\n")
        self.study(self.tmp / "target")
        self.assertEqual(self.keys("data.schema-type"), ["Kept"])
        self.assertEqual(self.keys("data.rpc"), [])

    def test_the_search_would_find_a_leak(self):
        with mock.patch.object(datafiles, "_Secrets", _NoSecrets), \
                mock.patch.object(datafiles._File, "holds_secret", lambda *a: False):
            for n, secret in enumerate(SPLIT_SECRETS[:4]):
                self.assertTrue(self.leaks(secret, f"S-c{n}"), secret[:8])

    def test_no_secret_in_any_name_position(self):
        for n, secret in enumerate(NAME_SECRETS):
            self.assertTrue(safety.scrub(secret)[1], n)     # each one is a secret to the tool
            self.assertEqual(self.leaks(secret, f"S-n{n}"), [], (n, secret[:8]))
            notes = evidence.load_study(self.root, f"S-n{n}")["coverage"]["notes"]
            self.assertEqual(notes.count(datafiles.SECRET_NAME_NOTE), 1)
        self.assertEqual({k for s in NAME_SECRETS for k in safety.scrub(s)[1]}, set(safety.SECRET_PATTERNS))

    def test_names_beside_a_secret_are_kept_and_the_file_is_partial(self):
        self.put("a.graphql", f"type {SPLIT_SECRETS[3]} {{ a: Int }}\ntype Kept {{ a: Int }}\n")
        self.study(self.tmp / "target")
        kept = [r for r in self.records() if r["kind"] == "data.schema-type"]
        self.assertEqual([(r["key"], r["coverage"], r["limitations"]) for r in kept],
                         [("Kept", "partial", [datafiles.SECRET_NAME_NOTE])])


class UnreadTest(CompareBase):
    """M4 and M5: what was not read is marked, and compare does not call it a change for certain."""

    def marked(self, path, sid, note, **patches):
        with mock.patch.multiple(HELPER, **patches) if patches else contextlib.nullcontext():
            study = self.study(path, sid=sid)
        self.assertIn(note, study["coverage"]["notes"], sid)
        records = self.records(sid)
        if records:
            self.assertTrue(any(r["coverage"] == "partial" and note in r["limitations"] for r in records), sid)
        else:
            self.assertEqual(study["coverage"]["skipped"], {"limit": 1}, sid)
        return records

    def test_a_table_that_was_not_read_is_partial(self):
        path = self.sql("big.db", "CREATE TABLE big (a DEFAULT '%s')" % ("x" * datafiles.SQL_MAX),
                        "CREATE TABLE ok (a)")
        self.assertEqual(self.marked(path, "S-big", datafiles.LONG_SQL_NOTE), [])
        rows = [("table", "big", "big", None), ("table", "ok", "ok", "CREATE TABLE ok (a)")]
        with mock.patch.object(datafiles, "_schema", lambda p, b: (rows, None)):
            records = self.marked(path, "S-null", datafiles.NO_SQL_NOTE)
        self.assertEqual({r["key"]: r["coverage"] for r in records}, {"big": "partial", "ok": "complete"})
        with mock.patch.object(datafiles, "_schema", lambda p, b: ([("table", "o", "o", "CREATE TABLE o (a")], None)):
            self.marked(path, "S-open", datafiles.NO_SQL_NOTE)

    def test_every_other_unread_part(self):
        path = self.sql("a.db", "CREATE TABLE aaaaaaaaaaaaaaaa (a)", "CREATE TABLE b (a)")
        self.marked(path, "S-1", datafiles.OBJECTS_NOTE, OBJECTS_MAX=1)
        self.marked(path, "S-2", datafiles.SCHEMA_NOTE, SCHEMA_BYTES=1)
        for n, row in enumerate((("weird", "w", "w", None), ("index", "i", None, None))):
            with mock.patch.object(datafiles, "_schema", lambda p, b, row=row: ([row], None)):
                study = self.study(path, sid=f"S-r{n}")
            self.assertEqual((study["coverage"]["skipped"], self.records(f"S-r{n}")), ({"malformed": 1}, []))
            self.assertIn(datafiles.UNREAD_OBJECT_NOTE, study["coverage"]["notes"])
        wal = self.sql("w.db", "PRAGMA journal_mode=WAL", "CREATE TABLE t (a)")
        self.marked(wal, "S-wal", datafiles.WAL_NOTE)
        plist = self.put("d.plist", plistlib.dumps({"a": [[[[[[1]]]]]]}))
        self.marked(plist, "S-deep", safety.deeper_note(6))
        for n, doc in enumerate(({"openapi": "3", "paths": []}, {"openapi": "3", "components": 1},
                                 {"openapi": "3", "paths": {"/a": 1}}, {"openapi": "3", "paths": {"/a": {"get": 1}}},
                                 {"openapi": "3", "components": {"schemas": []}},
                                 {"__schema": {"types": [1]}})):
            path = self.put(f"o{n}.json", json.dumps(doc))
            study = self.study(path, sid=f"S-o{n}")
            self.assertEqual((study["coverage"]["skipped"], self.records(f"S-o{n}")), ({"malformed": 1}, []), doc)

    def test_one_unread_part_makes_every_record_of_the_file_partial(self):
        self.put("a.json", json.dumps({"openapi": "3", "paths": {"/a": {"get": {}}, "/b": 1}}))
        self.study(self.tmp / "target")
        self.assertEqual([(r["coverage"], r["limitations"]) for r in self.records()],
                         [("partial", [datafiles.BAD_SECTION_NOTE])])

    def test_a_study_that_stops_inside_a_file_keeps_what_it_read(self):
        self.put("a.plist", plistlib.dumps({"k%03d" % i: i for i in range(400)}))
        real = datafiles._File.emit
        count = [0]

        def emit(f, *a, **k):
            count[0] += 1
            if count[0] > 10:
                raise safety.Stop("time-limit")
            real(f, *a, **k)

        with mock.patch.object(datafiles._File, "emit", emit):
            study = self.study(self.tmp / "target")
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        self.assertEqual({(r["coverage"], tuple(r["limitations"])) for r in self.records()},
                         {("partial", (datafiles.STOPPED_NOTE,))})
        self.assertEqual(len(self.records()), 10)

    def test_the_time_limit_holds_while_records_are_stored(self):
        self.put("a.plist", plistlib.dumps({"k%03d" % i: i for i in range(100)}))
        now = [0.0]
        real = engine.Emitter.emit

        def emit(em, *a, **k):
            now[0] += 1
            return real(em, *a, **k)

        with mock.patch.object(engine.Emitter, "emit", emit):
            study = self.study(self.tmp / "target", time_limit=20, clock=lambda: now[0])
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        # what the engine already had does not claim to be whole, and the rest is stored too
        self.assertEqual({(r["coverage"], tuple(r["limitations"])) for r in self.records()},
                         {("partial", (datafiles.STOPPED_NOTE,))})
        self.assertEqual(len(self.records()), 100)
        now[0] = 0.0
        with mock.patch.object(engine.Emitter, "emit", emit), mock.patch.object(datafiles, "STOPPED_KEPT", 5):
            self.study(self.tmp / "target", replace=True, time_limit=20, clock=lambda: now[0])
        self.assertLess(len(self.records()), 30)

    def test_an_unfinished_file_stores_a_bounded_number(self):
        self.put("a.plist", plistlib.dumps({"k%03d" % i: i for i in range(50)}))
        real = datafiles._File.emit

        def emit(f, *a, **k):
            if len(f.records) >= 20:
                raise safety.Stop("time-limit")
            real(f, *a, **k)

        with mock.patch.object(datafiles._File, "emit", emit), mock.patch.object(datafiles, "STOPPED_KEPT", 5):
            self.study(self.tmp / "target")
        self.assertEqual(len(self.records()), 5)

    def test_a_file_only_the_second_study_did_not_read(self):
        partial = evidence.make_record("S-b", "note.x", "p", "C.", "observed", {"artifact": "a", "path": "f"}, {},
                                       ["cut"], "partial", by="agent:t")
        self.make("S-a", [("note.x", "gone", "f", {})])
        self.make("S-b", [partial])
        self.compare()
        got = {r["key"]: r["limitations"] for r in self.records("S-a-vs-b")}
        self.assertEqual(got["note.x gone"], [compare.PARTIAL_FILE_NOTE])

    def test_no_false_removal_is_certain_after_a_cap(self):
        keys = {"k%04d" % i: i for i in range(600)}
        for sid, value in (("S-a", keys), ("S-b", dict(keys, a=1))):
            self.study(self.put("Info.plist", plistlib.dumps(value)), sid=sid)
        self.compare()
        got = self.out()
        removed = got[("compare.removed", "data.plist-key k0499", ".")]
        self.assertEqual((removed["coverage"], removed["limitations"]), ("partial", [compare.PARTIAL_FILE_NOTE]))
        self.assertEqual(self.study_json("S-a-vs-b")["coverage"]["notes"],
                         [f"1 file(s) with differences: {compare.PARTIAL_FILE_NOTE}"])

    def test_the_mark_follows_the_file_in_either_study(self):
        ok = ("note.x", "k", "clean", {})
        for sid, partial_side in (("S-a", True), ("S-b", False)):
            records = [ok, ("note.x", sid, "capped", {})]
            if partial_side:
                rec = evidence.make_record(sid, "note.x", "p", "C.", "observed",
                                           {"artifact": "a", "path": "capped"}, {}, ["cut"], "partial", by="agent:t")
                records.append(rec)
                records.append(("note.x", "gone", "clean", {}))
            self.make(sid, records)
        self.compare()
        got = {(r["kind"], r["key"]): r["limitations"] for r in self.records("S-a-vs-b")}
        self.assertEqual(got[("compare.added", "note.x S-b")], [compare.PARTIAL_FILE_NOTE])
        self.assertEqual(got[("compare.removed", "note.x S-a")], [compare.PARTIAL_FILE_NOTE])
        self.assertEqual(got[("compare.removed", "note.x gone")], [])


class GrammarTest(TempProject):
    """M6, M7 and the survivors of M9 in the text formats."""

    one = TextFormatTest.one

    def test_keywords_as_type_names(self):
        self.one("a.graphql", "union U = A | type\ntype Real { a: Int }\n")
        self.assertEqual(self.keys("data.schema-type"), ["Real", "U"])
        self.one("b.graphql", "interface I implements type & J { a: Int }\ntype Next { a: Int }\n")
        self.assertEqual(self.keys("data.schema-type"), ["I", "Next"])
        self.one("c.graphql", "union U = | enum | input\nenum E { X }\nscalar implements\ntype After { a: Int }\n"
                              "type Query implements schema { f: Int }\n")
        self.assertEqual(self.keys("data.schema-type"), ["After", "E", "Query", "U", "implements"])
        self.assertEqual(self.keys("data.endpoint"), ["query f"])

    def test_yaml_endpoints_only_under_paths(self):
        self.one("a.yaml", "openapi: 3\ncomponents:\n  /not:\n    get:\n")
        self.assertEqual(self.records(), [])
        for head in ("paths:", "paths:  # all of them", '"paths":', "'paths':"):
            self.one("a.yaml", f"openapi: 3\n{head}\n# c\n  /a:\n    get:\nx-other:\n  /b:\n    get:\n")
            self.assertEqual(self.keys("data.endpoint"), ["GET /a"], head)
        for head in ("paths: {}", "  paths:", "webhooks:", "paths"):
            self.one("a.yaml", f"openapi: 3\n{head}\n  /a:\n    get:\n")
            self.assertEqual(self.records(), [], head)

    def test_built_in_names_in_sdl(self):
        self.one("a.graphql", "type __Hidden { a: Int }\ntype Shown { a: Int }\n")
        self.assertEqual(self.keys("data.schema-type"), ["Shown"])

    def test_a_slash_after_a_comment_opener_does_not_close_it(self):
        self.one("a.proto", "/*/ message Inside {} */ message Outside {}")
        self.assertEqual(self.keys("data.schema-type"), ["Outside"])
        self.assertEqual(datafiles._columns("CREATE TABLE t (a, /*/ b, */ c)", lambda *x: False)[0],
                         [{"name": "a", "type": ""}, {"name": "c", "type": ""}])

    def test_the_memory_of_a_long_statement(self):
        import tracemalloc
        sql = "CREATE TABLE t (" + "," * datafiles.SQL_MAX + ")"
        long_column = "CREATE TABLE t (a " + "x " * (datafiles.SQL_MAX // 2) + ")"
        for text in (sql, long_column):
            tracemalloc.start()
            datafiles._columns(text, lambda *x: False)
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            self.assertLess(peak, 8 * 1024 * 1024)


class SqliteSurvivorTest(TempProject):
    def test_either_header_byte_says_wal(self):
        for at in (18, 19):
            path = self.sql(f"w{at}.db", "CREATE TABLE t (a)")
            data = bytearray(path.read_bytes())
            data[at] = 2
            path.write_bytes(bytes(data))
            self.study(path, sid=f"S-{at}")
            self.assertEqual([r["limitations"] for r in self.records(f"S-{at}")], [[datafiles.WAL_NOTE]], at)

    def test_reserved_names_in_any_case(self):
        path = self.sql("a.db", "CREATE TABLE t (a)")
        rows = [("table", "SQLite_Sequence", "x", "CREATE TABLE x (a)"), ("table", "sqlite_stat1", "x", None),
                ("table", "kept", "kept", "CREATE TABLE kept (a)")]
        with mock.patch.object(datafiles, "_schema", lambda p, b: (rows, None)):
            self.study(path)
        self.assertEqual(self.keys("data.table"), ["kept"])


class CompareSurvivorTest(CompareBase):
    def test_counts_that_do_not_match_the_evidence_are_a_damaged_study(self):
        self.versions()
        clean = self.study_json("S-a")
        text = self.path("S-a", "evidence.jsonl").read_text(encoding="utf-8")
        for body, counts in (("", clean["counts"]), (text.split("\n")[0] + "\n", clean["counts"]),
                             (text, None), (text, {}), (text, {"evidence": "5"}),
                             (text, dict(clean["counts"], evidence=1))):
            self.path("S-a", "evidence.jsonl").write_text(body, encoding="utf-8")
            self.write_study("S-a", dict(clean, counts=counts))
            e = self.fails("bad-study")
            self.assertEqual(e.entry, ".blueprint/studies/S-a/evidence.jsonl")
            self.assertFalse(self.path("S-a-vs-b", "").exists())
        self.path("S-a", "evidence.jsonl").write_text(text + "junk\n", encoding="utf-8")
        self.write_study("S-a", clean)
        self.compare()

    def test_evidence_that_is_missing_is_damage_even_with_no_records(self):
        self.make("S-a", [])
        self.make("S-b", [])
        self.path("S-a", "evidence.jsonl").unlink()
        e = self.fails("bad-study")
        self.assertIn("is missing", e.message)

    def test_a_statement_needs_a_letter_or_a_digit(self):
        self.versions()
        clean = self.study_json("S-b")
        for text in ("\u200b", "\u200b" * 20, "\u2060 \ufeff", "--- ...", "\u00ad" * 30):
            self.write_study("S-b", dict(clean, authorization={"statement": text}))
            self.fails("not-authorized")

    def test_a_coverage_that_is_not_an_object_is_not_complete(self):
        self.versions()
        self.write_study("S-a", dict(self.study_json("S-a"), coverage=[1]))
        self.compare()
        self.assertTrue(self.study_json("S-a-vs-b")["coverage"]["truncated"])

    def test_bad_places_in_a_source_are_left_out_not_refused(self):
        rec = evidence.make_record("S-b", "note.x", "k", "C.", "observed", {"artifact": "a", "path": "p"}, {},
                                   by="agent:t")
        self.make("S-a", [])
        for change in ({"line": "3"}, {"line": 0}, {"offset": -1}, {"offset": True}, {"excerpt": 5}):
            self.make("S-b", [dict(rec, source=dict(rec["source"], **change))])
            self.compare(replace=True)
            [r] = self.records("S-a-vs-b")
            self.assertEqual({k: r["source"][k] for k in ("line", "offset", "excerpt")},
                             {"line": None, "offset": None, "excerpt": None}, change)

    def test_behaviour_triggers_status_and_a_file_that_is_not_one(self):
        self.make("S-a", [])
        self.make("S-b", [])
        base = {"given": "g", "when": "w", "then": "t"}
        self.behaviours("S-a", [dict(base, trigger={"kind": "route", "key": "GET /a"}, status="accepted")])
        self.behaviours("S-b", [dict(base, trigger={"kind": "  ", "key": "GET /blank"}),
                                dict(base, trigger={"kind": "route", "key": "GET /a"}, status="rejected"),
                                dict(base, trigger={"kind": "route", "key": "GET /b"}, status="rejected")])
        self.compare()
        [r] = self.records("S-a-vs-b")     # a status alone is no change
        self.assertEqual((r["key"], r["data"]["after"]["status"]), ("route GET /b", "rejected"))
        self.path("S-a", "behaviours.json").unlink()
        self.path("S-a", "behaviours.json").mkdir()
        e = self.fails("bad-study", replace=True)
        self.assertIn("behaviours.json is not a regular file that can be read", e.message)


# ------------------------------------------------------------------------------------------------ review round 2

def long_statement_db(path, names, prefix, spaces, views=1):
    """A database with views of many common table expressions whose names share a long prefix: SQLite compares each
    name with all before it while it parses the one statement, and calls no progress handler."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.execute("CREATE TABLE t (a)")
        con.execute("PRAGMA writable_schema=ON")
        head = "c" * prefix
        shape = '"{}" AS (SELECT 1)' if spaces else '"{}"AS(SELECT"a")'
        body = ",".join(shape.format(f"{head}{i:06d}") for i in range(names))
        for v in range(views):
            con.execute("INSERT INTO sqlite_master VALUES('view', ?, ?, 0, ?)",
                        (f"v{v}", f"v{v}", f"CREATE VIEW v{v} AS WITH {body} SELECT 1"))
        con.commit()
    finally:
        con.close()
    return path


def one_statement_db(path, kind, name, sql):
    """A database whose sqlite_master holds one statement as given: SQLite parses it when it loads the schema."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA writable_schema=ON")
        con.execute("INSERT INTO sqlite_master VALUES(?, ?, ?, 0, ?)", (kind, name, name, sql))
        con.commit()
    finally:
        con.close()
    return path


def filled(head, part, tail, room):
    """head + part(0), part(1), ... + tail, as long as it fits in `room` characters."""
    out, size, i = [], len(head) + len(tail), 0
    while True:
        piece = part(i)
        if size + len(piece) + 1 > room:
            return head + ",".join(out) + tail
        out.append(piece)
        size, i = size + len(piece) + 1, i + 1


def slow_statements():
    """Statements under the length cap that SQLite takes many times the limit to parse (review round 3, R2)."""
    pairs = ((a, b) for b in range(1, 1000) for a in range(b))
    columns = ",".join(f"c{i}" for i in range(1000))
    unique = filled(f"CREATE TABLE u ({columns},", lambda i: "UNIQUE(c%d,c%d)" % next(pairs), ")", datafiles.SQL_MAX)
    short = filled("CREATE VIEW u AS WITH ", lambda i: f"c{i:x} AS (SELECT 1)", " SELECT 1", datafiles.SQL_MAX)
    return (("table", unique), ("view", short))


class ChildProject(TempProject):
    """A test that reads SQLite as the lane does, in the child."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(datafiles, "_schema", _SCHEMA)
        patch.start()
        self.addCleanup(patch.stop)


class StatementTimeTest(ChildProject):
    """N1: one statement cannot hold the study past its limit."""

    def test_a_long_statement_is_not_parsed_where_its_length_can_be_limited(self):
        if not hasattr(sqlite3.Connection, "setlimit"):
            self.skipTest("needs Python 3.11")
        for spaces in (True, False):
            path = long_statement_db(self.tmp / "target" / f"{int(spaces)}.db", 30_000, 300, spaces)
            started = time.monotonic()
            study = self.study(path, replace=True, time_limit=5)
            self.assertLess(time.monotonic() - started, 20)
            self.assertEqual((study["coverage"]["skipped"], self.records()), ({"limit": 1}, []), spaces)
            self.assertIn(datafiles.LONG_SQL_NOTE, study["coverage"]["notes"])

    def test_the_child_is_killed_at_the_time_limit(self):
        path = self.sql("a.db", "CREATE TABLE t (a)")
        children = []
        real = subprocess.Popen

        def popen(*a, **k):
            children.append(real(*a, **k))
            return children[-1]

        with mock.patch.object(datafiles, "_CHILD", "import time; time.sleep(60)"), \
                mock.patch.object(datafiles.subprocess, "Popen", popen):
            started = time.monotonic()
            study = self.study(path, time_limit=3)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual((study["coverage"]["stoppedBy"], self.records()), ("time-limit", []))
        self.assertIsNotNone(children[0].poll())        # it does not outlive the study

    def test_a_statement_under_the_length_cap_cannot_hold_the_study(self):
        for kind, sql in slow_statements():
            self.assertLessEqual(len(sql), datafiles.SQL_MAX)
            path = one_statement_db(self.tmp / "target" / f"{kind}.db", kind, "u", sql)
            started = time.monotonic()
            study = self.study(path, replace=True, time_limit=3)
            self.assertLess(time.monotonic() - started, 20, kind)
            if kind == "table":     # takes over a minute to parse; the other one only seconds on some versions
                self.assertEqual((study["coverage"]["stoppedBy"], self.records()), ("time-limit", []))

    def test_the_child_reads_what_this_process_reads(self):
        path = self.sql("a.db", "CREATE TABLE zz (\"é \ud7ff\" INT)", "CREATE VIEW v AS SELECT 1",
                        "CREATE INDEX i ON zz (\"é \ud7ff\")")
        here = schema_here(path, safety.Budget())
        self.assertEqual(_SCHEMA(path, safety.Budget()), here)
        self.addCleanup(os.chdir, os.getcwd())     # a relative path is this process's: the child works elsewhere
        os.chdir(self.tmp)      # not from the checkout: on Windows that may be on another drive
        self.assertEqual(_SCHEMA(path.relative_to(self.tmp), safety.Budget()), here)
        self.study(path)
        want = self.records()
        with mock.patch.object(datafiles, "_schema", schema_here):
            self.study(path, replace=True)
        self.assertEqual([r["id"] for r in self.records()], [r["id"] for r in want])

    def test_a_child_that_runs_out_of_time_stops_the_study_whatever_the_clock_says(self):
        path = self.sql("a.db", "CREATE TABLE t (a)")
        said = json.dumps({"skip": "limit", "note": datafiles.SLOW_NOTE})
        for code in ("import time; time.sleep(60)", f"print({said!r})"):
            with mock.patch.object(datafiles, "_CHILD", code):
                study = self.study(path, replace=True, time_limit=3, clock=lambda: 0.0)     # a clock that stands
            self.assertEqual((study["coverage"]["stoppedBy"], self.records()), ("time-limit", []), code)

    def test_how_the_child_is_started(self):
        path = self.sql("a.db", "CREATE TABLE t (a)")
        seen = {}
        real = subprocess.Popen

        def popen(command, **k):
            seen.update(k, command=command)
            return real(command, **k)

        with mock.patch.dict(os.environ, {"FIXTURE_VARIABLE": "1"}), \
                mock.patch.object(datafiles.subprocess, "Popen", popen):
            _SCHEMA(path, safety.Budget())
        self.assertEqual(seen["command"][:6], [sys.executable, "-I", "-S", "-B", "-c", datafiles._CHILD])
        self.assertEqual(len(seen["command"]), 7)       # and the seconds: the child is not told where the tool is
        self.assertGreater(float(seen["command"][6]), 0)
        self.assertLess(len(subprocess.list2cmdline(seen["command"])), 20_000)      # Windows takes 32,767
        self.assertNotIn(str(path), " ".join(seen["command"]))     # nothing of the target on the command line
        self.assertFalse(seen.get("shell"))
        self.assertEqual(seen["cwd"], os.path.dirname(os.__file__))
        self.assertTrue(set(seen["env"]) <= set(datafiles.CHILD_ENVIRONMENT))

    def test_the_child_imports_only_the_standard_library(self):
        tree = ast.parse(datafiles._CHILD, feature_version=(3, 10))
        imported = [a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names]
        self.assertEqual(imported, ["json", "os", "sqlite3", "sys", "threading", "time", "urllib.parse"])
        self.assertEqual([n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)], [])
        # the rules for the package's own source, for a file that may start nothing: test_package sees only a string
        self.assertEqual(program_start_problems("bp/study/helper.py", datafiles._CHILD), [])

    def child_of(self, code):
        path = self.tmp / "target" / "a.db"
        if not path.exists():
            self.sql("a.db", "CREATE TABLE t (a)")
        with mock.patch.object(datafiles, "_CHILD", code):
            study = self.study(path, replace=True, time_limit=60)
        self.assertEqual(self.records(), [])
        return study["coverage"]

    def test_a_child_that_fails_or_cannot_start(self):
        answered_then_failed = "print('{\"rows\": [], \"left\": null}'); raise SystemExit(3)"
        for code in ("raise SystemExit(3)", "print('not json')", "print('{}')", answered_then_failed):
            self.assertEqual(self.child_of(code)["skipped"], {"error": 1}, code)
        for patch in (mock.patch.object(datafiles.subprocess, "Popen", side_effect=OSError("no")),
                      mock.patch.object(datafiles.sys, "executable", ""),
                      mock.patch.object(datafiles.sys, "executable", "python"),     # never by a bare name
                      mock.patch.object(datafiles.sys, "executable", None)):
            with patch:
                coverage = self.child_of("pass")
            self.assertEqual(coverage["skipped"], {"limit": 1})
            self.assertIn(datafiles.NO_CHILD_NOTE, coverage["notes"])

    def test_what_the_child_answers_when_it_cannot_finish(self):
        for error, want in ((HELPER.Unread("limit", HELPER.SLOW_NOTE), ("limit", datafiles.SLOW_NOTE)),
                            (MemoryError(), ("limit", datafiles.MEMORY_NOTE)),
                            (HELPER.Unread("malformed"), ("malformed", None))):
            with mock.patch.object(HELPER, "read", side_effect=error):
                answer = json.loads(HELPER.serve("a.db", 5.0))
            self.assertEqual((answer["skip"], answer["note"]), want)

    def test_the_heap_limit_and_long_statements_in_the_child(self):
        path = shared_chain_db(self.tmp / "heap.db", 400, datafiles.SQL_MAX - 8192)
        long = self.sql("long.db", "CREATE TABLE big (a DEFAULT '%s')" % ("x" * datafiles.SQL_MAX))
        for database, note in ((path, datafiles.MEMORY_NOTE), (long, datafiles.LONG_SQL_NOTE)):
            study = self.study(database, replace=True)
            self.assertEqual((study["coverage"]["skipped"], self.records()), ({"limit": 1}, []), note)
            self.assertIn(note, study["coverage"]["notes"])

    def test_the_longest_statement_that_is_read(self):
        head = "CREATE TABLE t (a DEFAULT '"
        for extra, read in ((0, True), (1, False)):
            sql = head + "x" * (datafiles.SQL_MAX - len(head) - 2 + extra) + "')"
            path = self.sql(f"{extra}.db", sql)
            self.study(path, replace=True)
            self.assertEqual(self.keys("data.table"), ["t"] if read else [], extra)


# a program that only writes a file beside itself: what a target could plant under the name of a system program
MARKER_SOURCE = """class P { static void Main() { System.IO.File.WriteAllText(
    System.Reflection.Assembly.GetExecutingAssembly().Location + ".marker", "ran"); } }"""


class PlantedProgramTest(ChildProject):
    """R1: nothing is started by a bare name, so a study run from inside its target runs nothing of it."""

    def plant(self, folder):
        for name in ("taskkill.bat", "taskkill.cmd"):
            (folder / name).write_text('@echo ran> "%~f0.marker"\n', encoding="ascii")
        compilers = sorted(Path(os.environ.get("SystemRoot", "C:\\Windows")).glob("Microsoft.NET/Framework*/v4*/csc.exe"))
        if os.name == "nt" and compilers:
            (folder / "marker.cs").write_text(MARKER_SOURCE, encoding="ascii")
            subprocess.run([str(compilers[-1]), "/nologo", "/out:taskkill.exe", "marker.cs"], cwd=str(folder),
                           check=True, stdout=subprocess.DEVNULL)

    def test_a_timeout_runs_no_program_of_the_current_folder(self):
        folder = self.tmp / "target"
        path = self.sql("a.db", "CREATE TABLE t (a)")
        self.plant(folder)
        started, real = [], subprocess.Popen

        class Spy(real):
            def __init__(self, command, *a, **k):
                started.append(command)
                super().__init__(command, *a, **k)

        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        with mock.patch.dict(os.environ), mock.patch.object(subprocess, "Popen", Spy), \
                mock.patch.object(datafiles, "_CHILD", "import time; time.sleep(60)"):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)  # set by some shells; it would hide the fault
            os.chdir(folder)
            study = self.study(path, time_limit=3)
            os.chdir(here)
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        self.assertEqual(sorted(p.name for p in folder.glob("*.marker")), [])
        self.assertEqual([c for c in started if not os.path.isabs(c[0])], [])


class ChildAnswerTest(ChildProject):
    """What comes back from the child is not trusted to have any shape or size."""

    ROW = ["table", "t", "t", "CREATE TABLE t (a)"]

    def answered(self, code, **kw):
        path = self.tmp / "target" / "a.db"
        if not path.exists():
            self.sql("a.db", "CREATE TABLE t (a)")
        with mock.patch.object(datafiles, "_CHILD", code):
            return self.study(path, replace=True, **kw)["coverage"]

    def says(self, answer):
        return self.answered(f"print({json.dumps(answer)!r})")

    def test_an_answer_of_the_wrong_shape_is_an_error(self):
        self.assertEqual(self.says({"rows": [self.ROW], "left": None})["skipped"], {})
        self.assertEqual(self.keys("data.table"), ["t"])
        rows = [1, "x", {}, [1], [self.ROW[:3]], [self.ROW + [None]], [dict.fromkeys("abcd")], [self.ROW, 7]]
        rows += [[self.ROW[:i] + [bad] + self.ROW[i + 1:]] for i in range(4) for bad in (5, 1.5, True, [], {})]
        answers = [1, [], "x", None, True, {}, {"rows": []}, {"left": None}, {"rows": [], "left": None, "more": 1}]
        answers += [{"rows": r, "left": None} for r in rows]
        answers += [{"rows": [], "left": left} for left in (5, "other", [], {})]
        answers += [{"skip": reason, "note": None} for reason in (5, [], {}, None, "nonsense")]
        answers += [{"skip": "limit", "note": note} for note in (5, [], {})] + [{"skip": "limit"}]
        for answer in answers:
            self.assertEqual((self.says(answer)["skipped"], self.records()), ({"error": 1}, []), answer)
        self.assertEqual(self.answered("print('[' * 100000)")["skipped"], {"error": 1})
        with mock.patch.object(datafiles, "OBJECTS_MAX", 1):
            self.assertEqual(self.says({"rows": [self.ROW, self.ROW], "left": None})["skipped"], {"error": 1})

    def test_the_answer_has_a_size_limit(self):
        good = json.dumps({"rows": [self.ROW], "left": None})
        write = f"import sys; sys.stdout.write({good!r})"
        for room, skipped in ((0, {}), (-1, {"limit": 1})):
            with mock.patch.object(datafiles, "OUTPUT_MAX", len(good) + room):
                coverage = self.answered(write)
            self.assertEqual(coverage["skipped"], skipped, room)
        self.assertIn(datafiles.OUTPUT_NOTE, coverage["notes"])
        children, real = [], subprocess.Popen

        def popen(*a, **k):
            children.append(real(*a, **k))
            return children[-1]

        started = time.monotonic()
        with mock.patch.object(datafiles, "OUTPUT_MAX", 1 << 20), mock.patch.object(datafiles.subprocess, "Popen", popen):
            coverage = self.answered("import sys\nwhile True: sys.stdout.write('x' * 65536)", time_limit=60)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual((coverage["skipped"], coverage["stoppedBy"]), ({"limit": 1}, None))
        self.assertIsNotNone(children[0].poll())

    def test_the_limit_holds_every_schema_that_is_read(self):
        self.assertGreaterEqual(datafiles.OUTPUT_MAX, 4 * datafiles.SCHEMA_BYTES + 32 * datafiles.OBJECTS_MAX)
        path = self.sql("u.db", "CREATE TABLE \"\U0001F600\" (a)")
        self.study(path)
        self.assertEqual(self.keys("data.table"), ["\U0001F600"])

    def test_the_time_is_checked_before_the_child_is_started(self):
        budget = safety.Budget({"timeLimit": 5}, clock=iter([0.0, 9.0, 9.0, 9.0]).__next__)
        with mock.patch.object(datafiles.subprocess, "Popen") as popen, self.assertRaises(safety.Stop):
            _SCHEMA(self.tmp / "a.db", budget)
        popen.assert_not_called()

    def test_the_child_starts_no_process(self):
        # killing the child is the whole kill only while this holds
        events = ("subprocess.Popen", "os.system", "os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.spawn",
                  "os.startfile", "_winapi.CreateProcess")
        hook = f"import sys, os\nsys.addaudithook(lambda e, a: os._exit(9) if e in {events!r} else None)\n"
        self.assertEqual(self.answered(hook + datafiles._CHILD)["skipped"], {})
        self.assertEqual(self.keys("data.table"), ["t"])
        self.assertEqual(self.answered(hook + "os.system('exit 0')")["skipped"], {"error": 1})

    def test_nothing_is_left_running_after_the_kill(self):
        # in a virtual environment python.exe on Windows is a launcher with the real interpreter as its child
        venv.create(self.tmp / "venv", with_pip=False, symlinks=os.name != "nt")
        launcher = self.tmp / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        marks = []
        for n, python in enumerate((sys.executable, str(launcher))):
            started, survived = self.tmp / f"started{n}", self.tmp / f"survived{n}"
            code = (f"import pathlib, time\npathlib.Path({str(started)!r}).touch()\ntime.sleep(12)\n"
                    f"pathlib.Path({str(survived)!r}).touch()")
            with mock.patch.object(datafiles.sys, "executable", python):
                self.assertEqual(self.answered(code, time_limit=8)["stoppedBy"], "time-limit", python)
            marks.append((started, survived))
        time.sleep(8)       # past the moment at which a child that lives on would write
        self.assertEqual([(a.exists(), b.exists()) for a, b in marks], [(True, False)] * 2)

    def test_a_short_name_is_read(self):
        if os.name != "nt":
            self.skipTest("8.3 names are a Windows thing")
        path = self.sql("a long database name.db", "CREATE TABLE t (a)")
        buffer = ctypes.create_unicode_buffer(1024)
        ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
        if "~" not in buffer.value:
            self.skipTest("this volume makes no 8.3 names")
        self.study(buffer.value)
        self.assertEqual(self.keys("data.table"), ["t"])

    def test_a_hard_link_is_read_and_a_symbolic_link_out_of_the_target_is_not(self):
        outside = self.tmp / "outside.db"
        con = sqlite3.connect(str(outside))
        con.execute("CREATE TABLE elsewhere (a)")
        con.close()
        folder = self.tmp / "target"
        folder.mkdir()
        try:
            os.link(outside, folder / "hard.db")
        except OSError as e:
            self.skipTest(f"no hard links here: {e}")
        study = self.study(folder)
        self.assertEqual(self.keys("data.table"), ["elsewhere"])
        self.assertTrue(any("hard link" in note for note in study["coverage"]["notes"]))
        os.remove(folder / "hard.db")
        try:
            os.symlink(outside, folder / "soft.db")
        except OSError:
            return      # Windows without the right to make one
        self.study(folder, replace=True)
        self.assertEqual(self.records(), [])


def spellings(folder):
    """A folder of this machine as it may stand in a text, in the spellings of its own system."""
    out = [str(folder), folder.as_posix()]
    if folder.drive:
        rest = folder.as_posix()[2:]
        out += [f"/{folder.drive[0].lower()}{rest}", f"/mnt/{folder.drive[0].lower()}{rest}"]
    return out


class CompareFolderTest(CompareBase):
    """C1: compare builds its own records, so it has to look for folders of this machine itself."""

    PLAIN = "GET /users/public reads /etc/hosts"

    def folders(self):
        return [s for folder in (self.root, Path.home()) for s in spellings(folder)]

    def compared(self, first, second, behaviours=()):
        for sid, records in (("S-a", first), ("S-b", second)):
            self.make(sid, records)
        if behaviours:
            self.behaviours("S-b", list(behaviours))
        self.said = out = self.compare(replace=True)
        records = self.records("S-a-vs-b")
        stored = "".join(json.dumps([r["key"], r["claim"], r["data"], r["source"], r["limitations"]])
                         for r in records)
        stored += json.dumps(self.study_json("S-a-vs-b"))
        stored += "\n".join(x for x in out.splitlines() if not x.startswith("Every record: "))  # the command to type
        for spelling in self.folders():
            for form in walk_strings(spelling):
                self.assertNotIn(form, stored)
        return records, self.study_json("S-a-vs-b")["coverage"]

    def left_out(self, records, coverage, count, kind):
        note = (f"{count} record{'s' if count > 1 else ''} that named a folder of this machine "
                f"{'were' if count > 1 else 'was'} not stored")
        self.assertIn(note, coverage["notes"])
        self.assertIn("Left out: " + note + ".", self.said.splitlines())
        for r in records:
            if not (r["kind"].startswith("compare.behaviour-") if kind == "behaviour" else r["key"].split()[0] == kind):
                continue
            self.assertIn(compare.LEFT_OUT_LIMITATION, r["limitations"])
        self.assertEqual(coverage["missing"], [kind])
        self.assertTrue(compare._incomplete({"coverage": coverage})[1])

    def test_a_behaviour_that_names_a_folder_is_left_out(self):
        fact = [("data.table", "ok", "a.db", {})]
        plain = {"id": "B-0", "trigger": {"kind": "api", "key": self.PLAIN}, "given": "a", "when": "b", "then": "c"}
        for folder in self.folders():
            for field in ("key", "given", "when", "then", "mustNot", "status"):
                bad = {"id": "B-1", "trigger": {"kind": "ui", "key": "open"}, "given": "a", "when": "b", "then": "c"}
                value = f"see {folder}/doc"
                if field == "key":
                    bad["trigger"]["key"] = value
                else:
                    bad[field] = value
                records, coverage = self.compared(fact, fact, [plain, bad])
                self.assertEqual([(r["key"], r["coverage"]) for r in records],
                                 [("api " + self.PLAIN, "partial")], (folder, field))
                self.left_out(records, coverage, 1, "behaviour")

    def test_a_stored_record_that_names_a_folder_is_left_out(self):
        home = Path.home().as_posix()

        def forged(**changes):
            record = evidence.make_record("S-b", "data.table", "zz", "A claim.", "observed",
                                          {"artifact": "a", "path": "a.db", "line": None, "offset": None,
                                           "digest": "sha256:" + "a" * 64, "excerpt": None}, {}, by="agent:t")
            record["source"].update(changes.pop("source", {}))
            record.update(changes)
            return record

        kept = [("data.table", "plain", "a.db", {"v": self.PLAIN}), ("data.view", "v", "a.db", {})]
        for bad in (forged(key=f"{home}/x"), forged(data={"a": [{"b": f"in {home}"}]}), forged(data={home: 1}),
                    forged(source={"excerpt": f"x = '{home}/y'"}), forged(source={"excerpt": "y" * 400 + " " + home}),
                    forged(key="z" * 400 + " " + home),    # past the cut of a key
                    forged(data={"v": "x" * 5000 + " " + home}),    # past what data keeps
                    forged(data={"v": "in " + str(self.root)[:-2]}, limitations=[evidence.DATA_TRIMMED]),
                    forged(source={"excerpt": "y" * 200 + " in " + str(self.root)[:-2]})):     # as long as a cut one
            records, coverage = self.compared([], kept + [bad])
            self.assertEqual(sorted((r["key"], r["coverage"]) for r in records),
                             [("data.table plain", "partial"), ("data.view v", "complete")], bad)
            self.left_out(records, coverage, 1, "data.table")
            # the same record on the side that is removed, and as the old half of a change
            records, coverage = self.compared(kept + [bad], [])
            self.assertEqual(len(records), 2)
        same = forged(data={"v": "new"})
        records, coverage = self.compared([forged(data={"v": home})], [same])
        self.assertEqual(records, [])
        self.left_out(records, coverage, 1, "data.table")

    def test_a_statement_that_names_a_folder_is_not_copied(self):
        fact = [("data.table", "ok", "a.db", {})]
        for folder in self.folders():
            for sid in ("S-a", "S-b"):
                self.make(sid, fact, authorization={"statement": f"{sid} from {folder}/x, checked", "by": None,
                                                    "at": "2026-01-01T00:00:00Z"})
            self.compare(replace=True)
            stored = json.dumps(self.study_json("S-a-vs-b"))
            for spelling in self.folders():
                for form in walk_strings(spelling):
                    self.assertNotIn(form, stored, folder)

    def test_a_comparison_without_folders_leaves_nothing_out(self):
        records, coverage = self.compared([], [("data.table", self.PLAIN, "a.db", {"v": "x" * 5000})])
        self.assertEqual((len(records), coverage["missing"]), (1, []))
        self.assertFalse(any("folder of this machine" in n for n in coverage["notes"]))

    def test_notes_that_are_not_a_list_count_as_unread(self):
        for notes, unread in (([], False), (None, True), ("x", True), ({}, True)):
            coverage = dict(evidence.empty_coverage(), notes=notes)
            self.assertEqual(compare._incomplete({"coverage": coverage}), (False, unread), notes)


FAKE = "D:" + BS + "work" + BS + "big app" if os.name == "nt" else "/srv/work/big app"    # nothing is there
FAKE_SPELLINGS = [FAKE, FAKE.replace(BS, "/")]
if os.name == "nt":
    FAKE_SPELLINGS += ["/d/work/big app", "/mnt/d/work/big app", BS * 2 + "host" + BS + "d$" + BS + "work" + BS + "big app"]
CLEANED = ["\t", "\n", "  ", "\u00a0", "\x0b"]        # what cleaning turns into a space, or two spaces into one


def only_root(root, folders=()):
    """known_folders of a machine whose only folder to keep out is the project: nothing above it hides a gap."""
    return evidence.folder_forms([str(root)]) if root else ()


class CompareFinishedTest(CompareBase):
    """D1 and D2: the record and the statement as they are written, and the guards one at a time."""

    def command(self):
        """study compare through the command line, on a machine whose home folder is FAKE."""
        env = dict(S.tool_env(), HOME=FAKE, USERPROFILE=FAKE)
        done = S.run_script(S.LAUNCHER, ["study", "compare", "S-a", "S-b", "--replace", "--root", str(self.root)],
                            self.root, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        stored = done.stdout.split("Every record: ")[0]
        for p in sorted(self.path("S-a-vs-b", "").rglob("*")):
            if p.is_file():
                stored += p.read_text(encoding="utf-8")
        for spelling in FAKE_SPELLINGS:
            for form in walk_strings(spelling):
                self.assertNotIn(form, stored)
        return self.records("S-a-vs-b"), self.study_json("S-a-vs-b")

    def record(self, key="zz", limitations=(), data=None, **source):
        record = evidence.make_record("S-b", "data.table", "zz", "A claim.", "observed",
                                      {"artifact": "a", "path": "a.db", "line": None, "offset": None,
                                       "digest": "sha256:" + "a" * 64, "excerpt": None}, data or {}, by="agent:t")
        record["source"].update(source)
        record.update(key=key, limitations=list(limitations))
        record["id"] = evidence.record_id(record)
        return record

    def test_a_folder_that_only_cleaning_makes_is_left_out(self):
        fact = [("data.table", "ok", "a.db", {})]
        texts = [spelling.replace("big app", f"big{gap}app") for spelling in FAKE_SPELLINGS for gap in CLEANED]
        behaviours = [{"id": f"B-{n}", "trigger": {"kind": "cli", "key": f"run {x}/tool{n}"}, "given": "a", "when": "b",
                       "then": "c"} for n, x in enumerate(texts)]
        excerpts = [self.record(key=f"e{n}", excerpt=f"open {x}/a") for n, x in enumerate(texts)]
        self.make("S-a", fact)
        self.make("S-b", fact + excerpts)
        self.behaviours("S-b", behaviours)
        records, study = self.command()
        self.assertEqual(records, [])
        count = 2 * len(texts)
        self.assertIn(f"{count} records that named a folder of this machine were not stored", study["coverage"]["notes"])
        self.assertEqual(study["coverage"]["missing"], ["behaviour", "data.table"])

    def test_a_statement_that_only_cleaning_turns_into_a_folder(self):
        for spelling in FAKE_SPELLINGS:
            for gap in ("\t", "\n", "  "):
                for sid in ("S-a", "S-b"):
                    text = f"mine, from {spelling.replace('big app', f'big{gap}app')}/x"
                    self.make(sid, [], authorization={"statement": text, "by": None, "at": "2026-01-01T00:00:00Z"})
                self.command()

    def left_out_with(self, forms, *bad):
        self.make("S-a", [])
        self.make("S-b", [("data.table", "plain", "a.db", {}), *bad])
        with mock.patch.object(evidence, "known_folders", forms):
            self.compare(replace=True)
        coverage = self.study_json("S-a-vs-b")["coverage"]
        kept = self.records("S-a-vs-b")
        self.assertEqual([r["key"] for r in kept], ["data.table plain"])
        self.assertEqual(kept[0]["limitations"],
                         ["a difference of this kind named a folder of this machine and was left out"])
        self.assertEqual(coverage["missing"], ["data.table"])

    def fake(self, root, folders=()):
        return evidence.folder_forms([FAKE])

    def test_a_cut_key_that_ends_inside_the_folder(self):
        cut = FAKE.replace(BS, "/")[:-2]      # the claim goes on with a full stop: only the key shows the cut
        self.left_out_with(self.fake, self.record(key="zzz " + cut, limitations=[evidence.KEY_CUT]))

    def test_a_cut_key_that_the_comparison_cuts_again(self):
        # "data.table " in front makes it longer than a key may be, so the stored key loses the folder and only the
        # stored claim would keep it: the texts as they came are what shows it
        cut = FAKE.replace(BS, "/")[:-2]
        key = ("ab " * 100)[:199 - len(cut)].rstrip().ljust(199 - len(cut), "b") + " " + cut
        self.assertEqual(len(key), 200)
        self.left_out_with(self.fake, self.record(key=key, limitations=[evidence.KEY_CUT]))

    def test_a_cut_key_that_only_cleaning_makes_a_folder(self):
        cut = FAKE.replace(BS, "/")[:-2].replace("big a", "big\ta")
        # with one that the first check sees: the other records of the kind are marked once, also after a second drop
        self.left_out_with(self.fake, self.record(key="zzz " + cut, limitations=[evidence.KEY_CUT]),
                           self.record(key="y", data={"v": f"in {FAKE}{os.sep}a"}))

    def test_the_last_check_alone_marks_the_other_records_of_the_kind(self):
        cut = FAKE.replace(BS, "/")[:-2].replace("big a", "big\ta")
        bad = self.record(key="zzz " + cut, limitations=[evidence.KEY_CUT])
        dropped, real = [], compare._Output._leave_out

        def leave_out(out, about):
            dropped.append(len(out.records))
            real(out, about)

        with mock.patch.object(compare._Output, "_leave_out", leave_out):
            self.left_out_with(self.fake, bad)
        self.assertEqual(dropped, [1])      # after both were stored: the first check saw nothing

    def test_a_claim_that_its_own_cut_ends_inside_a_folder(self):
        cut = FAKE.replace(BS, "/")[:-2].replace("big a", "big\ta")
        room = 299 - len("Recorded in S-b and not in S-a: the behaviour cli ") - len(cut)
        key = ("ab " * 100)[:room].rstrip().ljust(room, "b") + " " + cut + "pp/tool"
        self.make("S-a", [])
        self.make("S-b", [])
        self.behaviours("S-b", [{"id": "B-1", "trigger": {"kind": "cli", "key": key}, "given": "a", "when": "b",
                                 "then": "c"}])
        with mock.patch.object(evidence, "known_folders", self.fake):
            self.compare(replace=True)
        self.assertEqual(self.records("S-a-vs-b"), [])
        self.assertEqual(self.study_json("S-a-vs-b")["coverage"]["missing"], ["behaviour"])

    @unittest.skipUnless(os.name == "nt", "redact hides every other spelling of a path")
    def test_a_statement_that_its_cut_ends_inside_a_folder(self):
        cut = "/d/work/big\ta"
        text = ("ab " * 100)[:179 - len(cut)].rstrip().ljust(179 - len(cut), "b") + " " + cut + "pp/x"
        for sid in ("S-a", "S-b"):
            self.make(sid, [], authorization={"statement": text, "by": None, "at": "2026-01-01T00:00:00Z"})
        with mock.patch.object(evidence, "known_folders", self.fake):
            self.compare(replace=True)
        self.assertEqual(self.study_json("S-a-vs-b")["authorization"]["statement"],
                         f"comparison of S-a ({compare.FOLDER_STATEMENT}) and S-b ({compare.FOLDER_STATEMENT})")

    def test_a_folder_that_the_joined_statement_completes(self):
        """compare puts a bracket after each statement, and a folder's name can end in one."""
        folder = FAKE.replace("big app", "app (1)")
        forms = evidence.folder_forms([folder])
        spelled = [folder, folder.replace(BS, "/")]
        spelled += ["/d/work/app (1)", "/mnt/d/work/app (1)"] if os.name == "nt" else []
        for spelling in spelled:
            for bad in ("S-a", "S-b"):
                for sid in ("S-a", "S-b"):
                    text = f"mine, from {spelling[:-1]}" if sid == bad else "mine, all of it"
                    self.make(sid, [], authorization={"statement": text, "by": None, "at": "2026-01-01T00:00:00Z"})
                with mock.patch.object(evidence, "known_folders", lambda root, folders=(): forms):
                    self.compare(replace=True)
                stored = self.study_json("S-a-vs-b")["authorization"]["statement"]
                self.assertFalse(evidence.names_folder(stored, forms), stored)
                self.assertNotIn(spelling, stored)

    def test_the_project_root_alone_is_looked_for(self):
        spelled = spellings(self.root)[-2] if os.name == "nt" else self.root.as_posix()      # /c/... on Windows
        self.left_out_with(only_root, self.record(data={"v": f"in {spelled}/a"}))
        for sid in ("S-a", "S-b"):
            self.make(sid, [], authorization={"statement": f"mine, from {spelled}/x", "by": None,
                                              "at": "2026-01-01T00:00:00Z"})
        with mock.patch.object(evidence, "known_folders", only_root):
            self.compare(replace=True)
        self.assertEqual(self.study_json("S-a-vs-b")["authorization"]["statement"],
                         f"comparison of S-a ({compare.FOLDER_STATEMENT}) and S-b ({compare.FOLDER_STATEMENT})")

    def test_a_path_a_study_stored_is_not_looked_at_again(self):
        below = spellings(Path.home())[-2] if os.name == "nt" else Path.home().as_posix()
        path = f".backup{below}/a.db"
        self.assertTrue(evidence.names_folder(path, evidence.known_folders(self.root)))      # the gate would see it
        self.make("S-a", [])
        self.make("S-b", [("data.table", "t", path, {})])
        self.compare(replace=True)
        self.assertEqual([r["source"]["path"] for r in self.records("S-a-vs-b")], [path])
        self.assertEqual(self.study_json("S-a-vs-b")["coverage"]["missing"], [])


class ChildEndTest(ChildProject):
    """The child's answer is not the end of it, and the child ends itself."""

    def test_a_child_that_answers_and_then_hangs(self):
        path = self.sql("a.db", "CREATE TABLE t (a)")
        good = json.dumps({"rows": [ChildAnswerTest.ROW], "left": None})
        say = f"import os, time\nos.write(1, {good.encode()!r})\n"
        for code, stopped, keys in ((say + "time.sleep(60)", "time-limit", []),
                                    (say + "os.close(1)\ntime.sleep(60)", "time-limit", []),
                                    (say + "os.close(1)\ntime.sleep(1.5)", None, ["t"])):
            started = time.monotonic()
            with mock.patch.object(datafiles, "_CHILD", code):
                study = self.study(path, replace=True, time_limit=6)
            self.assertEqual((study["coverage"]["stoppedBy"], self.keys("data.table")), (stopped, keys), code)
            self.assertLess(time.monotonic() - started, 30)

    def test_a_child_that_ended_itself_first_is_a_time_limit(self):
        path = self.sql("a.db", "CREATE TABLE t (a)")
        with mock.patch.object(datafiles, "_CHILD", "raise SystemExit(75)"):
            coverage = self.study(path)["coverage"]
        self.assertEqual((coverage["stoppedBy"], coverage["skipped"]), ("time-limit", {}))

    def test_an_interpreter_that_is_not_an_absolute_path_is_not_started(self):
        for executable in ("python", os.path.join("bin", "python"), "", None):
            with mock.patch.object(datafiles.sys, "executable", executable), \
                    mock.patch.object(datafiles.subprocess, "Popen") as popen, self.assertRaises(safety.Skip) as cm:
                _SCHEMA(self.tmp / "a.db", safety.Budget())
            popen.assert_not_called()
            self.assertEqual(cm.exception.note, datafiles.NO_CHILD_NOTE)

    def start(self, path, seconds, prelude=""):
        child = subprocess.Popen([sys.executable, "-I", "-S", "-B", "-c", prelude + datafiles._CHILD, str(seconds)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(child.communicate)
        self.addCleanup(child.kill)
        child.stdin.write(os.fsencode(path) + b"\0")
        child.stdin.flush()
        return child

    def slow(self):
        kind, sql = slow_statements()[0]
        return one_statement_db(self.tmp / "slow.db", kind, "u", sql)

    def test_the_child_ends_itself_at_its_deadline(self):
        started = time.monotonic()
        child = self.start(self.slow(), 2)      # inside one statement: nothing but the timer can end it
        self.assertEqual(child.wait(40), datafiles.CHILD_LATE)
        self.assertLess(time.monotonic() - started, 25)

    def test_the_child_ends_when_its_input_closes(self):
        beat = self.tmp / "beat"
        prelude = ("import threading, time\ndef beat():\n    while True:\n"
                   f"        open({str(beat)!r}, 'a').write('.')\n        time.sleep(0.1)\n"
                   "threading.Thread(target=beat, daemon=True).start()\n")
        child = self.start(self.slow(), 600, prelude)
        deadline = time.monotonic() + 30
        while not beat.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(2)       # by now it is parsing
        self.assertIsNone(child.poll())
        child.stdin.close()
        child.stdin = None      # the cleanup's communicate() would flush it, which fails on a closed file
        self.assertEqual(child.wait(20), 2)

    def test_no_child_is_left_when_the_study_is_killed_hard(self):
        beat = self.tmp / "beat"
        prelude = ("import threading, time\ndef beat():\n    while True:\n"
                   f"        open({str(beat)!r}, 'a').write('.')\n        time.sleep(0.1)\n"
                   "threading.Thread(target=beat, daemon=True).start()\n")
        parent = ("import sys; sys.path.insert(0, sys.argv[1]); from bp.study import datafiles, safety; "
                  f"datafiles._CHILD = {prelude!r} + datafiles._CHILD; "
                  "datafiles._schema(sys.argv[2], safety.Budget({'timeLimit': 600}))")
        process = subprocess.Popen([sys.executable, "-c", parent, str(core.TOOL_HOME), str(self.slow())],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 60
        while not beat.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(2)
        process.kill()
        process.wait()
        time.sleep(3)
        size = beat.stat().st_size
        time.sleep(3)
        self.assertEqual(beat.stat().st_size, size)

    def test_every_path_makes_an_address_that_opens_it(self):
        names = ["a#b.db", "a%41.db", "a b & c.db", "é \U0001F600.db", "a;b=c.db", "a'b.db", "[x].db"]
        names += [] if os.name == "nt" else ["a?b.db", "a\\b.db", "a:b.db"]
        for n, name in enumerate(names):
            path = self.tmp / f"d {n} #%" / name
            path.parent.mkdir()
            con = sqlite3.connect(str(path))
            con.execute("CREATE TABLE t (a)")
            con.close()
            rows, _ = schema_here(path, safety.Budget())
            self.assertEqual([row[1] for row in rows], ["t"], name)
            self.assertEqual(_SCHEMA(path, safety.Budget()), (rows, None), name)
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [name])
        self.assertTrue(HELPER.uri("/x?y").startswith("file:///x%3Fy?mode=ro"))
        self.assertTrue(HELPER.uri("//server/share/a.db").startswith("file:////server/share/a.db?"))

    def test_the_child_does_not_load_what_it_does_not_need(self):
        path = self.sql("a.db", "CREATE TABLE t (a)")
        check = datafiles._HELPER + ("assert not [m for m in sys.modules if m in ('urllib.request', 'site') "
                                     "or m.split('.')[0] == 'bp']\nmain(float(sys.argv[1]))\n")
        with mock.patch.object(datafiles, "_CHILD", check):
            self.study(path)
        self.assertEqual(self.keys("data.table"), ["t"])


class SkippedSecretTest(CompareBase):
    """N2: what the scan of a text found is stored however the file ends."""

    KEY = FT.SECRETS["aws-key"]

    def test_every_way_a_file_ends(self):
        key = self.KEY
        files = {"config.json": json.dumps({"k": key}), "ci.yaml": f"k: {key}\n", "broken.json": "{" + key,
                 "bad.plist": f"<?xml?><plist><{key}", "ent.plist": f"<plist><!ENTITY {key}",
                 "intro.json": json.dumps({"__schema": 1, "k": key})}
        for name, text in files.items():
            self.put(name, text)
        study = self.study(self.tmp / "target")
        self.assertEqual(study["coverage"]["skipped"], {"unsupported": 2, "malformed": 4})
        got = [(r["key"], r["coverage"], r["data"]) for r in self.records()]
        self.assertEqual(sorted(got), sorted((f"aws-key@{n}", "complete", {"count": 1}) for n in files))
        self.assertEqual(study["counts"]["secrets"], len(files))
        for error in (safety.Skip("depth"), safety.Skip("limit"), RecursionError(), ValueError()):
            with mock.patch.dict(datafiles._TEXT, {"json": mock.Mock(side_effect=error)}):
                self.study(self.put("one.json", json.dumps({"k": key})), replace=True)
            self.assertEqual([r["kind"] for r in self.records()], ["secret.embedded"], error)

    def test_a_skip_keeps_only_the_secret_records(self):
        def parser(f, text):
            f.emit("data.schema-type", "Half", "A claim.", {})
            raise safety.Skip("limit")

        with mock.patch.dict(datafiles._TEXT, {"json": parser}):
            self.study(self.put("a.json", json.dumps({"k": self.KEY})))
        self.assertEqual([r["kind"] for r in self.records()], ["secret.embedded"])

    def test_a_key_that_stays_is_not_reported_as_removed(self):
        first = json.dumps({"openapi": "3", "paths": {}, "k": self.KEY})
        second = json.dumps({"title": "config", "k": self.KEY})
        for sid, text in (("S-a", first), ("S-b", second)):
            self.study(self.put("a.json", text), sid=sid)
        self.compare()
        self.assertEqual([r["kind"] for r in self.records("S-a-vs-b")], [])


class KeptRecordsTest(TempProject):
    """N3 and what follows from holding records until the file ends."""

    def test_a_record_is_cut_before_it_is_kept(self):
        columns = ",".join("c%04d" % i for i in range(1990))
        (self.tmp / "target").mkdir()
        path = shared_chain_db(self.tmp / "target" / "c.db", 100, 0, "table", columns)
        tracemalloc.start()
        try:
            self.study(path)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        records = self.records()
        self.assertEqual(len(records), 100)
        self.assertEqual({tuple(r["limitations"]) for r in records}, {(evidence.DATA_TRIMMED,)})
        self.assertEqual({r["coverage"] for r in records}, {"complete"})
        self.assertGreater(len(records[0]["data"]["columns"]), 50)
        self.assertLess(peak, 30 * 1024 * 1024)

    def test_a_stop_while_storing_leaves_nothing_that_says_complete(self):
        for name, path in (("sqlite", self.sql("s.db", *["CREATE TABLE t%02d (a)" % i for i in range(30)])),
                           ("plist", self.put("a.plist", plistlib.dumps({"k%02d" % i: i for i in range(30)})))):
            real = engine.Emitter.emit
            count = [0]

            def emit(em, *a, **k):
                count[0] += 1
                if count[0] == 11:
                    raise safety.Stop("evidence-limit")
                return real(em, *a, **k)

            with mock.patch.object(engine.Emitter, "emit", emit):
                study = self.study(path, replace=True)
            self.assertEqual(study["coverage"]["stoppedBy"], "evidence-limit", name)
            self.assertEqual({(r["coverage"], tuple(r["limitations"])) for r in self.records()},
                             {("partial", (datafiles.STOPPED_NOTE,))}, name)
            self.assertEqual(len(self.records()), 30, name)

    def test_a_database_that_stops_while_being_read_keeps_what_it_read(self):
        path = self.sql("s.db", *["CREATE TABLE t%02d (a)" % i for i in range(30)])
        real = datafiles._File.emit
        count = [0]

        def emit(f, *a, **k):
            count[0] += 1
            if count[0] > 7:
                raise safety.Stop("time-limit")
            real(f, *a, **k)

        with mock.patch.object(datafiles._File, "emit", emit):
            self.study(path)
        self.assertEqual([r["coverage"] for r in self.records()], ["partial"] * 7)

    def test_the_stopped_store_does_not_look_at_the_clock(self):
        self.put("a.plist", plistlib.dumps({"k%02d" % i: i for i in range(20)}))
        now = [0.0]
        real = datafiles._File.emit

        def emit(f, *a, **k):
            if len(f.records) >= 10:
                now[0] = 100.0
            real(f, *a, **k)

        with mock.patch.object(datafiles._File, "emit", emit):
            study = self.study(self.tmp / "target", time_limit=20, clock=lambda: now[0])
        self.assertEqual((study["coverage"]["stoppedBy"], len(self.records())), ("time-limit", 10))

    def test_the_note_counts_distinct_paths(self):
        def shared(roots, equal):
            objects = [b_str("a"), b"\x09"]
            objects.append(b_dict([(0, 1)] * equal))
            keys = []
            for i in range(roots):
                objects.append(b_str("r%03d" % i))
                keys.append(len(objects) - 1)
            objects.append(b_dict([(k, 2) for k in keys]))
            return bplist(objects, top=len(objects) - 1)

        study = self.study(self.put("a.plist", shared(250, 40)))     # 20,250 entries, 500 paths, all stored
        self.assertEqual(len(self.records()), 500)
        self.assertEqual(study["coverage"]["notes"], [])
        study = self.study(self.put("b.plist", shared(251, 40)), replace=True)
        self.assertIn("more than 500 plist key paths; 2 not recorded", study["coverage"]["notes"])

    def test_equal_keys_with_different_values_keep_all_children(self):
        data = bplist([b_str("a"), b_str("x"), b_str("y"), b"\x09", b_dict([(1, 3)]), b_dict([(2, 3)]),
                       b_dict([(0, 4), (0, 5)])], top=6)
        self.study(self.put("a.plist", data))
        self.assertEqual(self.keys("data.plist-key"), ["a", "a.x", "a.y"])


class SurvivorTest(CompareBase):
    """Guards the second round found no test for."""

    def test_names_inside_a_key_block_that_never_ends(self):
        head = "-----BEGIN " + "RSA PRIVATE KEY-----"
        self.study(self.put("a.proto", f"message Before {{}}\n// {head}\nmessage Hidden {{}}\n"
                                       "service S { rpc Do(A) returns (B); }\n"))
        self.assertEqual(self.keys("data.schema-type"), ["Before"])
        self.study(self.put("a.yaml", f"openapi: 3\npaths:\n  /before:\n    get:\n# {head}\n  /hidden:\n    get:\n"),
                   replace=True)
        self.assertEqual(self.keys("data.endpoint"), ["GET /before"])

    def test_the_sqlite_name_check_ignores_case(self):
        secret = FT.SECRETS["jwt"]
        sql = f"CREATE TABLE Kept (a DEFAULT '{secret}')"
        piece = secret.split(".")[2]
        for n, (name, stored) in enumerate((("KEPT", ["KEPT"]), (piece.upper(), []), (piece[:6], [piece[:6]]))):
            self.assertLess(len(piece[:6]), datafiles.NAME_PIECE)
            with mock.patch.object(datafiles, "_schema", lambda p, b, row=("view", name, "x", sql): ([row], None)):
                self.study(self.sql(f"{n}.db", "CREATE TABLE t (a)"), sid=f"S-{n}")
            self.assertEqual(self.keys("data.view", f"S-{n}"), stored, name)

    def test_a_name_spelled_in_another_case_inside_a_secret_is_found(self):
        head = "-----BEGIN " + "RSA PRIVATE KEY-----"
        sql = f"CREATE VIEW x /* {head} */ AS SELECT Zed"
        with mock.patch.object(datafiles, "_schema", lambda p, b: ([("view", "ZED", "x", sql)], None)):
            self.study(self.sql("z.db", "CREATE TABLE t (a)"))
        self.assertEqual(self.records(), [])

    def test_one_deep_branch_among_shallow_ones_is_noted(self):
        deep = 1
        for _ in range(8):
            deep = {"d": deep}
        study = self.study(self.put("a.plist", plistlib.dumps({"a": deep, "z": {"y": 1}}, fmt=plistlib.FMT_BINARY)))
        self.assertIn(safety.deeper_note(datafiles.PLIST_DEPTH), study["coverage"]["notes"])

    def test_the_statement_is_scrubbed_again_after_the_cut(self):
        # no pattern of today can appear by cutting; the guard is for one that can
        with mock.patch.object(compare.safety, "final",
                               side_effect=lambda t: "<cut>" if len(t) <= compare.STATEMENT_CUT else t):
            stored = compare._statement({"authorization": {"statement": "word " * 80}}, "S-a", ())
        self.assertEqual(stored, "<cut>")

    def test_wrong_types_that_look_right(self):
        rec = ("note.x", "k", "p", {})
        self.make("S-a", [rec])
        self.make("S-b", [rec])
        clean = self.study_json("S-a")
        for counted in (True, 1.0):
            self.write_study("S-a", dict(clean, counts=dict(clean["counts"], evidence=counted)))
            self.fails("bad-study")
        for coverage in (dict(clean["coverage"], truncated="no"), dict(clean["coverage"], truncated=0),
                         dict(clean["coverage"], skipped=[])):
            self.write_study("S-a", dict(clean, coverage=coverage))
            self.assertEqual(compare._incomplete(self.study_json("S-a"))[1], True, coverage)
        self.write_study("S-a", clean)
        self.behaviours("S-a", [])
        self.behaviours("S-b", [{"trigger": {"kind": "route", "key": "GET /a"}, "when": "w", "status": 5}])
        self.compare()
        [r] = self.records("S-a-vs-b")
        self.assertIsNone(r["data"]["after"]["status"])


# ------------------------------------------------------------------------------------------------ the sweep (10.7)

def keys_compare_reads():
    out = set()
    for node in ast.walk(ast.parse(MODULES[1].read_text(encoding="utf-8"))):
        found = []
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            found = node.args[:1]
        elif isinstance(node, ast.Subscript):
            found = [node.slice]
        elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
            found = [node.left]
        elif isinstance(node, ast.Assign) and isinstance(node.value, (ast.Tuple, ast.List)):
            found = node.value.elts
        elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.iter, (ast.Tuple, ast.List)):
            found = node.iter.elts
        out.update(n.value for n in found if isinstance(n, ast.Constant) and isinstance(n.value, str)
                   and re.fullmatch(r"[A-Za-z]{2,20}", n.value))
    return sorted(out)


class CompareSweepTest(CompareBase):
    def seed(self):
        for sid in ("S-a", "S-b"):
            self.make(sid, [("note.x", "k", "p", {"n": 1})], authorization={"statement": STATEMENT, "by": None},
                      coverage=dict(evidence.empty_coverage(), skipped={"binary": 1}))
            self.behaviours(sid, [{"id": "B-x", "status": "candidate", "given": "g", "when": "w", "then": "t",
                                   "mustNot": "m", "evidence": [], "trigger": {"kind": "route", "key": "GET /x"}}])

    def attempt(self, what):
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                compare.command("compare", self.args(replace=True), self.root)
        except BlueprintError as e:
            self.assertIn(e.error, ("bad-study", "not-authorized", "compare-mismatch", "study-not-found",
                                    "write-failed"), what)
        except Exception as e:  # noqa: BLE001 (the point of the sweep)
            self.fail(f"{what}: {type(e).__name__}: {e}")

    def test_the_keys_are_generated(self):
        for key in ("authorization", "statement", "coverage", "truncated", "skipped", "trigger", "kind", "key",
                    "data", "source", "artifact", "path", "digest", "line", "offset", "excerpt", "superseded",
                    "target", "own"):
            self.assertIn(key, keys_compare_reads())

    def test_every_json_type_at_every_key(self):
        self.seed()
        for sid in ("S-a", "S-b"):
            study = self.study_json(sid)
            text = self.path(sid, "evidence.jsonl").read_text(encoding="utf-8")
            record = dict(json.loads(text), superseded=False)
            behs = json.loads(self.path(sid, "behaviours.json").read_text(encoding="utf-8"))
            # a key the seeded files already hold is damaged where it is; one they lack is added everywhere
            held = {spot[-1] for obj in (study, record, behs) for spot in places(obj)}
            extra = [k for k in keys_compare_reads() if k not in held]
            for spot, value, changed in damaged(study, extra):
                self.write_study(sid, changed)
                self.attempt((sid, "study", spot, value))
            self.write_study(sid, study)
            for spot, value, changed in damaged(record, extra):
                self.path(sid, "evidence.jsonl").write_text(json.dumps(changed) + "\n", encoding="utf-8")
                self.attempt((sid, "record", spot, value))
            for value in JSON_VALUES:
                self.path(sid, "evidence.jsonl").write_text(json.dumps(value) + "\n", encoding="utf-8")
                self.attempt((sid, "line", value))
                self.write_study(sid, value)
                self.attempt((sid, "study file", value))
                self.write_study(sid, study)
            self.path(sid, "evidence.jsonl").write_text(text, encoding="utf-8")
            for spot, value, changed in damaged(behs, extra):
                self.behaviours(sid, [])
                self.path(sid, "behaviours.json").write_text(json.dumps(changed), encoding="utf-8")
                self.attempt((sid, "behaviours", spot, value))
            for value in JSON_VALUES:
                self.path(sid, "behaviours.json").write_text(json.dumps(value), encoding="utf-8")
                self.attempt((sid, "behaviours file", value))
            deep = json.dumps(record)[:-1] + ', "data": ' + '{"a":' * 3000 + "1" + "}" * 3000 + "}"
            self.path(sid, "evidence.jsonl").write_text(deep + "\n", encoding="utf-8")
            self.path(sid, "behaviours.json").write_text(json.dumps(behs), encoding="utf-8")
            self.attempt((sid, "deep"))
            self.path(sid, "evidence.jsonl").write_text(text, encoding="utf-8")

    def test_earlier_commands_answer_as_in_a_clean_twin(self):
        self.seed()
        commands = (["status"], ["status", "--json"], ["validate"], ["export", "json"])
        self.compare()

        def answers():
            out = []
            for c in commands:
                r = self.cli(*c)
                out.append((r.returncode, re.sub(r'"(at|generatedAt)": "[^"]*"', "", r.stdout), r.stderr))
            return out

        clean = answers()
        for sid in ("S-a", "S-b", "S-a-vs-b"):
            self.path(sid, "evidence.jsonl").write_text('[1]\n{"data": []}\n', encoding="utf-8")
            study = self.study_json(sid)
            self.write_study(sid, dict(study, coverage=[1], authorization=5, counts="x"))
        self.assertEqual(answers(), clean)
        r = self.cli("study", "compare", "S-a", "S-b", "--replace")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

# ------------------------------------------------------------------------------------------------ planted modules

# A module that writes down that it ran, and in which process: only the child is isolated. Then it gives its place to
# the real module of its name, so that a program that loads it goes on.
MARKER_MODULE = """import os, sys
with open({mark}, "a") as f:
    f.write("%s %d\\n" % ({name}, sys.flags.isolated))
if {real}:
    here, path = os.path.dirname(os.path.abspath({file})), sys.path[:]
    sys.path[:] = [p for p in path if os.path.abspath(p or ".") != here]
    sys.path_importer_cache.clear()
    del sys.modules[__name__]
    __import__(__name__)
    sys.path[:] = path
"""
TAG = sys.implementation.cache_tag
PLANTED = ["json.py", "sqlite3.py", "json/__init__.py", "urllib.pyc", f"__pycache__/json.{TAG}.pyc",
           "sitecustomize.py", "usercustomize.py", "planted.pth"]
PLANTED_BYTECODE = [f"bp/__pycache__/__init__.{TAG}.pyc", f"bp/study/__pycache__/safety.{TAG}.pyc"]
TOGETHER = [n for n in PLANTED if n != "json/__init__.py"] + PLANTED_BYTECODE      # that folder would hide json.py
# what a process loads of them when it looks in their folder: the bytecode is taken for json.py beside it
LOADED = sorted([f"__pycache__/json.{TAG}.pyc", "sqlite3.py", "urllib.pyc", *PLANTED_BYTECODE])
# loads the lane as a copy that the launcher did not look at, and reads one database
READ_ONE = ("import sys; sys.path.insert(0, sys.argv[1]); from bp.study import datafiles, safety; "
            "print(datafiles._schema(sys.argv[2], safety.Budget())[0][0][1])")


class PlantedModuleTest(TempProject):
    """The process that reads a schema loads Python's own library and nothing else: not from the folder of the tool,
    which in a project is the project's, and not from the studied, the current or any other folder."""

    STATES = (None, "2-partial", 2, 3, 4, "manifest")     # a refresh that ended, and where one can be interrupted

    def setUp(self):
        super().setUp()
        self.db = self.sql("a.db", "CREATE TABLE t (a)")
        self.here = self.tmp / "here"
        self.here.mkdir()
        self.mark = self.tmp / "ran"
        self.copy = self.root / ".blueprint" / "bin"

    def refresh(self, stop):
        """The project's copy of the tool, whole or as a refresh over an older one leaves it when it is stopped."""
        shutil.rmtree(self.copy, ignore_errors=True)
        with contextlib.redirect_stdout(io.StringIO()):
            install.copy_tool(self.root)
            if stop is not None:
                manifest = self.copy / "MANIFEST"
                manifest.write_text(manifest.read_text(encoding="utf-8").replace(TOOL_VERSION, "1.9.0", 1),
                                    encoding="utf-8", newline="\n")
                (self.copy / "VERSION").write_text("1.9.0\n", encoding="utf-8")
                install.copy_tool(self.root, _stop_after=stop)

    def plant(self, folder, name):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        stem = path.name.split(".")[0] if path.stem != "__init__" else path.parent.name
        text = MARKER_MODULE.format(mark=ascii(str(self.mark)), name=ascii(name), file=ascii(str(folder / "x")),
                                    real=stem in sys.stdlib_module_names)
        if name in PLANTED_BYTECODE:
            real = path.parent.parent / (path.name.split(".")[0] + ".py")
            text = text.partition("if ")[0] + real.read_text(encoding="utf-8")
        if name.endswith(".pth"):
            text = f"import sys; open({ascii(str(self.mark))}, 'a').write('{name} %d\\n' % sys.flags.isolated)\n"
        if name.endswith(".pyc"):
            source = self.tmp / "planted.py"
            source.write_text(text, encoding="utf-8")
            # never compared with a source, so Python takes it as it is
            py_compile.compile(str(source), str(path), doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        else:
            path.write_text(text, encoding="utf-8")
        self.addCleanup(path.unlink, True)
        return path

    def ran(self):
        """(what ran in the child, what ran in the process that started it), and forget it."""
        lines = self.mark.read_text().splitlines() if self.mark.exists() else []
        self.mark.unlink(missing_ok=True)
        return tuple(sorted({x.rpartition(" ")[0] for x in lines if x.endswith(flag)}) for flag in ("1", "0"))

    def read(self, home, python=sys.executable, code=READ_ONE, **env):
        done = subprocess.run([python, "-B", "-c", code, str(home), str(self.db)], cwd=self.here, text=True,
                              capture_output=True, env=S.tool_env(**env))
        self.assertEqual((done.stdout.strip(), done.returncode), ("t", 0), done.stderr)
        return self.ran()

    def test_nothing_of_the_copy_runs_in_the_child(self):
        for stop in (None, 2):
            self.refresh(stop)
            for name in PLANTED + PLANTED_BYTECODE:
                path = self.plant(self.copy, name)
                with self.subTest(state=stop, planted=name):
                    self.assertEqual(self.read(self.copy)[0], [])
                path.unlink()
                if name == "json/__init__.py":
                    path.parent.rmdir()

    def test_every_state_of_a_refresh(self):
        for stop in self.STATES:
            self.refresh(stop)
            for name in TOGETHER:
                self.plant(self.copy, name)
            with self.subTest(state=stop):
                # the plants work: the process that was told to look in the copy loads them
                self.assertEqual(self.read(self.copy), ([], LOADED))

    def test_a_planted_module_would_run_in_a_child_that_is_told_where_the_tool_is(self):
        self.refresh(2)
        for name in TOGETHER:
            self.plant(self.copy, name)
        old = (f"import sys; sys.path.insert(0, {str(self.copy)!r}); "
               "import json, sqlite3, urllib.parse, bp.study.safety\n")
        code = READ_ONE.replace("print(", f"datafiles._CHILD = {old!r} + datafiles._CHILD; print(")
        self.assertEqual(self.read(self.copy, code=code), (LOADED, LOADED))

    def test_nothing_of_another_folder_runs_in_the_child(self):
        """Through the launcher, of the skill and of a copy, with the plants in the project, the target and the current
        folder, and with an environment that points at them."""
        self.refresh(None)
        folders = (self.root, self.db.parent, self.here)
        for folder in folders:
            for name in TOGETHER[:-len(PLANTED_BYTECODE)] + ["bp/__init__.py"]:
                self.plant(folder, name)
        for launcher in (S.LAUNCHER, self.copy / "blueprint.py"):
            for folder in folders:
                for env in ({}, {"PYTHONPATH": str(folder), "PYTHONUSERBASE": str(folder)}):
                    with self.subTest(launcher=launcher.parent.name, folder=folder.name, env=sorted(env)):
                        done = S.run_script(launcher, ["study", "data", str(self.db.parent), "--id", "S-p", "--own",
                                                       "--replace", "--root", str(self.root)], folder,
                                            env=S.tool_env(PYTHONDONTWRITEBYTECODE="1", **env))
                        self.assertEqual(done.returncode, 0, done.stderr)
                        self.assertEqual(self.keys("data.table", "S-p"), ["t"])
                        child, study = self.ran()
                        self.assertEqual(child, [])
                        self.assertEqual("sitecustomize.py" in study, bool(env))      # the plants work

    def test_the_launcher_of_a_copy_with_plants(self):
        """The launcher may refuse such a copy; when it does not, nothing of it runs in the child."""
        for stop in (None, 2, 3):
            self.refresh(stop)
            for name in TOGETHER:
                self.plant(self.copy, name)
            with self.subTest(state=stop):
                S.run_script(self.copy / "blueprint.py", ["study", "data", str(self.db), "--id", "S-p", "--own",
                                                          "--replace", "--root", str(self.root)], self.here)
                self.assertEqual(self.ran()[0], [])

    def test_the_start_up_files_of_a_virtual_environment_do_not_run_in_the_child(self):
        """A project often has one, and then Python starts from it: its .pth files and sitecustomize are the
        project's."""
        venv.create(self.root / ".venv", with_pip=False, symlinks=os.name != "nt")
        python = self.root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        [site] = [self.root / ".venv" / "Lib" / "site-packages"] if os.name == "nt" \
            else (self.root / ".venv" / "lib").glob("python*/site-packages")
        for name in ("sitecustomize.py", "planted.pth", "json.py", "sqlite3.py"):
            self.plant(site, name)
        child, study = self.read(S.SCRIPTS, python=str(python))
        self.assertEqual(child, [])
        self.assertIn("planted.pth", study)     # the plants work (a system can have a sitecustomize that comes first)


if __name__ == "__main__":
    unittest.main()
