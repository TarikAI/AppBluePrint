"""W2-M: the mobile lane (study/mobile.py) and its readers axml, aabproto and dex, contract 6.7.

The archives come from fixtures_archives (built by another workstream from the same contract, checked against aapt2
output); the hostile inputs are built here. Only this lane is used. Every secret-looking value is built from pieces."""
import ast
import json
import os
import plistlib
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

import fixtures_archives as A
import fixtures_text as FT
from bp import evidence
from bp.core import BlueprintError
from bp.study import aabproto, axml, dex, engine, jsscan, mobile, safety
from test_study_core import isolated_launcher, leaks, machine_strings

NAMES = ("mobile", "axml", "aabproto", "dex")
OWN_SOURCES = [S.PACKAGE / "study" / f"{n}.py" for n in NAMES]
LANE_FILES = {f"study/{p.name}": p.read_text(encoding="utf-8")
              for p in OWN_SOURCES + [S.PACKAGE / "study" / "jsscan.py"]}
GOLDEN = S.SKILL / "tests" / "data" / "android"
PKG = A.PACKAGE
APP = A.APPLE_APP_DIR
AXML, DEX, BUNDLE = "AndroidManifest.xml", "classes.dex", "assets/index.android.bundle"
NAME_ONLY = "name only; content not read"

ANDROID_FACTS = {
    "mobile.package": {PKG: {"versionName": "1.2.3", "versionCode": 42, "minSdk": 24, "targetSdk": 34}},
    "mobile.permission": {"android.permission.INTERNET": {}, "android.permission.CAMERA": {}},
    "mobile.setting": {"allowBackup": {"value": "false"}, "usesCleartextTraffic": {"value": "true"}},
    "mobile.screen": {f"{PKG}.MainActivity": {"exported": True, "launcher": True},
                      f"{PKG}.ui.SettingsActivity": {"exported": False, "launcher": False}},
    "mobile.service": {f"{PKG}.SyncService": {"type": "service", "exported": False},
                       f"{PKG}.BootReceiver": {"type": "receiver", "exported": True},
                       f"{PKG}.FilesProvider": {"type": "provider", "exported": False}},
    "mobile.deeplink": {"https://snagdesk.example.test/t": {"activity": f"{PKG}.MainActivity", "autoVerify": True}},
    "mobile.endpoint": {k: {"from": "dex"} for k in (
        "https://api.example.test/v1/items", "https://api.example.test/v1/auth/login", "/api/tickets", "/v2/search")},
    "mobile.sdk": {k: {"classes": 1} for k in ("com/google/firebase", "io/sentry", "okhttp3", "retrofit2")},
}
IOS_FACTS = {
    "mobile.package": {"com.example.snag": {"version": "2.0.1", "build": "7", "minimumOS": "15.0"}},
    "mobile.permission": {k: {} for k in ("NSCameraUsageDescription", "NSLocationWhenInUseUsageDescription", "fetch",
                                          "remote-notification")},
    "mobile.setting": {"NSAllowsArbitraryLoads": {"value": "false"}, "aps-environment": {"value": "development"}},
    "mobile.deeplink": {k: {"activity": None, "autoVerify": None} for k in (
        "snagdesk://", "https://snagdesk.example.test")},
    "mobile.endpoint": {"legacy.example.test": {"from": "ats"},
                        "https://api.example.test/v1": {"from": "bundle"},
                        "https://api.example.test/v1/auth/login": {"from": "bundle"}},
    "mobile.framework": {"react-native": {}},
    "secret.embedded": {f"aws-key@{APP}main.jsbundle": {"count": 1}},
    "web.api-call": {"ANY /v1": {"host": "api.example.test"}, "POST /v1/auth/login": {"host": "api.example.test"}},
}


def apk(manifest=A.SNAGDESK_MANIFEST, strings=None, types=None, files=None):
    return A.apk_bytes(manifest, strings, types, files)


def stored_zip(files):
    """A zip of stored members (the fixtures deflate in pure Python, slow for large members)."""
    return A.zip_bytes([A.ZipEntry(k, v, method=0) for k, v in files.items()])


def run_lane(path, clock=None, **limits):
    """The lane alone, with the engine's Target and Emitter and nothing written: (records, coverage, the Stop)."""
    budget = safety.Budget(limits, **({"clock": clock} if clock else {}))
    target = engine.Target(path, budget)
    em = engine.Emitter("S-lane", "." if target.kind == "folder" else target.name, budget, "tool:mobile@1")
    em.target = target
    target.on_skip, target.on_note = em.skip, em.note
    stopped = None
    try:
        mobile.run(target, em, {})
    except safety.Skip as e:
        em.skip(".", e.reason, e.note)
    except safety.Stop as e:
        stopped = e.stoppedBy
    finally:
        target.close()
    records, coverage = em.finish()
    return records, coverage, stopped


def peak(call):
    """(the result, the most memory in MiB that Python held for it)"""
    tracemalloc.start()
    try:
        return call(), tracemalloc.get_traced_memory()[1] / 2 ** 20
    finally:
        tracemalloc.stop()


def bplist(objects, count=None, offsets=None, top=0, offset_size=2, ref_size=1):
    """A binary property list of the given objects, written by hand."""
    body, at = b"bplist00", []
    for o in objects:
        at.append(len(body))
        body += o
    at = offsets or at
    table = len(body)
    return body + b"".join(o.to_bytes(offset_size, "big") for o in at) + struct.pack(
        ">6xBBQQQ", offset_size, ref_size, count if count is not None else len(at), top, table)


def filters(*datas, name=".A", data="data", filter="intent-filter"):  # noqa: A002
    """The elements of an activity with one browsable intent filter that holds the data elements given."""
    return [(2, "activity", {"android:name": name}), (3, filter, {}),
            (4, "action", {"android:name": "android.intent.action.VIEW"}),
            (4, "category", {"android:name": "android.intent.category.BROWSABLE"})] + [
                (4, data, {f"android:{k}": v for k, v in d.items()}) for d in datas]


HEAD = [(0, "manifest", {"package": "a.b"}), (1, "application", {})]


def facts(records):
    out = {}
    for r in records:
        out.setdefault(r["kind"], {})[r["key"]] = r["data"]
    return out


def by_key(records, kind):
    return {r["key"]: r for r in records if r["kind"] == kind}


class Project(unittest.TestCase):
    """A planned project in a folder whose path has spaces and non-ASCII letters; targets lie outside it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bp mobile é ü "))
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
        p.write_bytes(data)
        return p

    def lane(self, data, name="a.apk", **limits):
        records, coverage, stopped = run_lane(self.put(name, data), **limits)
        self.assertIsNone(stopped)
        return records, coverage

    def ios(self, info=None, files=None, **limits):
        return self.lane(A.ipa_bytes(info if info is not None else A.IPA_INFO, files), "a.ipa", **limits)

    def study(self, target, root=None, sid=None, **kw):
        self.n += 1
        root = root or self.root
        record = engine.run_study(root, "mobile", target, study_id=sid or f"S-t{self.n}", own=True, lanes=[mobile],
                                  **kw)
        return record, evidence.load(root, record["id"])

    def stored(self, root=None):
        return "\n".join(p.read_text(encoding="utf-8")
                         for p in sorted(((root or self.root) / ".blueprint").rglob("*")) if p.is_file())


# ------------------------------------------------------------------------------------------------ the readers

def chunk(kind, body, header=8):
    return struct.pack("<HHI", kind, header, 8 + len(body)) + body


def element(name=0, attrs=(), width=20, count=None):
    body = struct.pack("<II", 1, axml._NONE) + struct.pack("<IIHHHHHH", axml._NONE, name, 20, width,
                                                           len(attrs) if count is None else count, 0, 0, 0)
    return chunk(0x0102, body + b"".join(struct.pack("<IIIHBBI", *a) for a in attrs), 16)


END = chunk(0x0103, struct.pack("<IIII", 1, axml._NONE, axml._NONE, 0), 16)


def pool(strings=("manifest", "v"), offsets=None, flags=0x100, body=None):
    raw, at = b"", []
    for s in strings:
        at.append(len(raw))
        e = s.encode("utf-8")
        raw += bytes((len(s), len(e))) + e + b"\0"
    raw = body if body is not None else raw
    at = offsets if offsets is not None else at
    head = struct.pack("<5I", len(at), 0, flags, 28 + 4 * len(at), 0)
    return chunk(1, head + struct.pack(f"<{len(at)}I", *at) + raw, 28)


def wide_pool(strings):
    """A UTF-16 pool: a string of any length."""
    body, offsets = b"", []
    for text in strings:
        offsets.append(len(body))
        n = len(text)
        body += (struct.pack("<H", n) if n < 0x8000 else struct.pack("<HH", 0x8000 | n >> 16, n & 0xFFFF)) \
            + text.encode("utf-16-le") + b"\0\0"
    head = struct.pack("<5I", len(offsets), 0, 0, 28 + 4 * len(offsets), 0)
    return chunk(1, head + struct.pack(f"<{len(offsets)}I", *offsets) + body + b"\0" * (-len(body) % 4), 28)


def document(*chunks):
    return chunk(3, b"".join(chunks))


class AxmlTest(unittest.TestCase):
    def test_the_aapt2_golden_gives_the_source_manifest(self):
        got = axml.parse((GOLDEN / "manifest.axml").read_bytes())
        self.assertEqual([(d, n) for d, n, _ in got], [(d, n) for d, n, _ in A.SNAGDESK_MANIFEST])
        for (_, name, attrs), (_, _, want) in zip(got, A.SNAGDESK_MANIFEST):
            want = {k: "@0x01030224" if isinstance(v, A.Ref) else v for k, v in want.items()}
            if name == "manifest":
                want.update(A.AAPT2_ADDED_ATTRS)
            self.assertEqual(attrs, want)
            self.assertEqual({k: type(v) for k, v in attrs.items()}, {k: type(v) for k, v in want.items()})

    def test_encodings_and_layouts(self):
        want = axml.parse(A.make_axml(A.SNAGDESK_MANIFEST))
        self.assertEqual(len(want), len(A.SNAGDESK_MANIFEST))
        for options in ({"utf8": True}, {"attr_size": 24}, {"attr_start": 28}, {"extra_chunk": chunk(0x7777, b"abcd")}):
            with self.subTest(options):
                self.assertEqual(axml.parse(A.make_axml(A.SNAGDESK_MANIFEST, **options)), want)

    def test_long_strings_use_two_length_units(self):
        for utf8, size in ((True, 200), (True, 10000), (False, 70000)):
            text = "é" * size
            got = axml.parse(A.make_axml([(0, "manifest", {"a": text})], utf8=utf8))
            self.assertEqual(got[0][2], {"a": text})

    def test_an_empty_attribute_name_is_found_by_its_id(self):
        table = {"name": 0x01010003, "label": 0x01010001, "permission": 0x01010006, "exported": 0x01010010,
                 "scheme": 0x01010027, "host": 0x01010028, "path": 0x0101002A, "pathPrefix": 0x0101002B,
                 "pathPattern": 0x0101002C, "minSdkVersion": 0x0101020C, "versionCode": 0x0101021B,
                 "versionName": 0x0101021C, "targetSdkVersion": 0x01010270}  # the 13 rows of contract 6.7
        self.assertEqual(axml.ATTRIBUTE_IDS, {number: name for name, number in table.items()})
        for name, number in table.items():
            got = axml.parse(A.make_axml([(0, "manifest", {f"android:@0x{number:08x}": "x"})]))
            self.assertEqual(got[0][2], {"android:" + name: "x"})
            self.assertEqual(A.RES_IDS[name], number)
        got = axml.parse(A.make_axml([(0, "manifest", {"android:@0x01017777": "x"})]))
        self.assertEqual(got[0][2], {"android:@0x01017777": "x"})

    def test_value_types(self):
        n = axml._NONE
        values = [((n, 1, 1, 8, 0, 0x10, 5), "v"), ((n, 1, n, 8, 0, 3, 0), "manifest"),
                  ((n, 1, n, 8, 0, 0x10, 5), 5), ((n, 1, n, 8, 0, 0x10, 0xFFFFFFFF), -1),
                  ((n, 1, n, 8, 0, 0x11, 0xFFFFFFFF), 0xFFFFFFFF), ((n, 1, n, 8, 0, 0x12, 0xFFFFFFFF), True),
                  ((n, 1, n, 8, 0, 0x12, 0), False), ((n, 1, n, 8, 0, 1, 0x7F0A0001), "@0x7f0a0001"),
                  ((n, 1, n, 8, 0, 2, 0x7F0A0001), "?0x7f0a0001"), ((n, 1, n, 8, 0, 4, 0x3FC00000), "1.5"),
                  ((n, 1, n, 8, 0, 5, 0x10), "0x00000010")]
        for attribute, want in values:
            got = axml.parse(document(pool(), element(attrs=[attribute]), END))[0][2]["v"]
            self.assertEqual((got, type(got)), (want, type(want)))

    def test_damage_is_a_value_error(self):
        good = element()
        self.assertEqual(axml.parse(document(pool(), good, END)), [(0, "manifest", {})])
        whole = document(pool(), good, END)
        bad = {
            "empty": b"", "cut": whole[:-1], "another type": chunk(4, pool() + good + END),
            "no element": document(pool()), "no pool": document(good, END), "not closed": document(pool(), good),
            "closed twice": document(pool(), good, END, END), "closed before it opens": document(pool(), END, good),
            "a short element at the end": document(pool(), chunk(0x0102, b"\0" * 8, 16)), "name out of range": document(pool(), element(9), END),
            "a chunk of size 0": document(pool(), struct.pack("<HHI", 0x7777, 0, 0), good, END),
            "a chunk past the end": document(pool(), good, END, struct.pack("<HHI", 0x7777, 8, 99)),
            "a cut chunk header": document(pool(), good, END, b"\0" * 4),
            "header larger than chunk": document(pool(), struct.pack("<HHI", 0x7777, 99, 8), good, END),
            "attributes past the element": document(pool(), element(count=2), END),
            "narrow attributes": document(pool(), element(attrs=[(0, 1, 1, 8, 0, 3, 1)], width=8), END),
            "a short element": document(pool(), chunk(0x0102, b"\0" * 8, 16), END),
            "one string id more than the chunk holds": document(chunk(1, struct.pack("<6I", 2, 0, 0x100, 28, 0, 0), 28),
                                                                good, END),
            "string past the pool": document(pool(offsets=[0, 5000]), element(1), END),
            "string ids past the pool": document(chunk(1, struct.pack("<5I", 9999, 0, 0x100, 28, 0), 28), good, END),
            "the string after the last": document(pool(offsets=[4, 4], body=b"\0\0\0\0\1\1m\0"), element(2), END),
            "a string that runs into the next chunk": document(pool(body=b"\x20\x20mani"), good, END),
            "string ids into the next chunk": document(chunk(1, struct.pack("<6I", 90, 0, 0x100, 32, 0, 0)
                                                             + b"\1\1m\0", 28), good, END),
            "styles past the pool": document(chunk(1, struct.pack("<6I", 1, 1, 0x100, 32, 9999, 0) + b"\1\1m\0", 28),
                                             good, END),
            "a short pool header": document(chunk(1, struct.pack("<5I", 1, 0, 0x100, 28, 0) + b"\1\1m\0", 24), good,
                                            END),
            "strings start past the pool": document(chunk(1, struct.pack("<6I", 1, 0, 0x100, 9999, 0, 0), 28), good,
                                                    END),
        }
        for name, data in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                axml.parse(data)

    def test_layouts_at_the_edge_are_sound(self):
        for data in (document(pool(), element(), END, chunk(0x7777, b"")), document(pool(), element(width=0), END),
                     document(pool(offsets=[0], body=b"\x08\x08manifest"), element(), END)):
            self.assertEqual(axml.read(data), ([(0, "manifest", {})], []))

    def test_a_pool_that_ends_with_its_table(self):
        table = chunk(1, struct.pack("<6I", 2, 0, 0x100, 28, 0, 4) + b"\1\1m\0", 28)  # its second entry is the text
        self.assertEqual(axml.parse(document(table, element(), END))[0][1], "m")

    def test_a_chunk_before_the_pool_is_passed_over(self):
        self.assertEqual(axml.parse(document(chunk(0x7777, b"\0" * 40), pool(), element(), END))[0][1], "manifest")
        got = document(chunk(1, struct.pack("<6I", 1, 0, 0x100, 28 + 4, 0, 0) + b"\1\1m\0", 28), element(), END)
        self.assertEqual(axml.parse(got)[0][1], "m")

    def test_a_damaged_attribute_is_left_out_and_said(self):
        n = axml._NONE
        rows = [(n, 99, 1, 8, 0, 3, 1), (n, 1, 99, 8, 0, 3, 1), (n, 1, 1, 8, 0, 3, 1), (n, 2, 1, 8, 0, 3, 1)]
        got, limitations = axml.read(document(pool(("manifest", "v", "")), element(attrs=rows), END))
        self.assertEqual(got[0][2], {"v": "v"})
        self.assertEqual(limitations, ["3 damaged attributes were left out"])

    def test_names_by_id_keep_their_namespace_and_stay_in_the_map(self):
        n, strings = axml._NONE, pool(("", "manifest", "urn:x", ""))
        ids = chunk(0x0180, struct.pack("<I", 0x01010003))
        rows = [(n, 0, 1, 8, 0, 3, 1), (2, 0, 1, 8, 0, 3, 1), (n, 1, 1, 8, 0, 3, 1)]
        got, limitations = axml.read(document(strings, ids, element(1, rows), END))
        self.assertEqual((got[0][2], limitations), ({"android:name": "manifest", "{urn:x}name": "manifest",
                                                     "manifest": "manifest"}, []))
        two = chunk(0x0180, struct.pack("<II", 0x01010003, 0x01010028))
        got = axml.read(document(pool(("manifest", "")), two, element(0, [(n, 1, 0, 8, 0, 3, 0)]), END))[0]
        self.assertEqual(got[0][2], {"android:host": "manifest"})
        strings = pool(("manifest", ""))
        got, limitations = axml.read(document(strings, ids, element(0, [(n, 1, 0, 8, 0, 3, 0)]), END))
        self.assertEqual((got[0][2], len(limitations)), ({}, 1))

    def test_undecodable_text_is_said(self):
        got, limitations = axml.read(document(pool(offsets=[0], body=b"\x03\x03a\xffb\0"), element(), END))
        self.assertEqual((got[0][1], limitations), ("a\ufffdb", ["undecodable characters replaced"]))

    def test_strings_that_overlap_are_not_decoded_again_and_again(self):
        body = b"".join(bytes((100, 100)) for _ in range(60)) + b"x" * 200
        rows = [(axml._NONE, i, i, 8, 0, 3, 0) for i in range(60)]
        got, limitations = axml.read(document(pool(offsets=[2 * i for i in range(60)], body=body), element(attrs=rows),
                                              END))
        self.assertLess(sum(len(v) for v in got[0][2].values()), len(body) + 400)
        self.assertRegex(limitations[0], r"^5\d damaged attributes were left out$")

    def test_the_first_pool_counts_and_foreign_namespaces_are_kept_apart(self):
        got = axml.parse(document(pool(), pool(("other", "x")), element(), END))
        self.assertEqual(got[0][1], "manifest")
        got = axml.parse(document(pool(("manifest", "name", "urn:x")), element(attrs=[(2, 1, 1, 8, 0, 3, 1)]), END))
        self.assertEqual(got[0][2], {"{urn:x}name": "name"})

    def test_a_long_shared_name_is_never_copied(self):
        n = axml._NONE
        for uri, count in ((100_000, 4_000), (700_000, 12_000)):  # one namespace, on every attribute
            names = [f"a{i:05d}" for i in range(count)]
            data = document(wide_pool(["manifest", "u" * uri] + names),
                            element(attrs=[(1, i + 2, 0, 8, 0, 3, 0) for i in range(count)]), END)
            (got, limitations), mib = peak(lambda: axml.read(data))
            self.assertEqual((got, limitations), ([(0, "manifest", {})], [axml.LONG_NOTE.format(count)]))
            self.assertLess(mib, 20)
        for k in (0, 1):  # one name, on many elements: as an attribute of android, as the element
            data = document(wide_pool(["manifest", axml.ANDROID, "n" * 200_000]), element(), *[
                element(0 if k else 2, [(1, 2, 0, 8, 0, 3, 0)] if k else []), END] * 5_000, END)
            (got, limitations), mib = peak(lambda: axml.read(data))
            self.assertEqual((len(got), limitations), (5001 if k else 1, [axml.LONG_NOTE.format(5000)]))
            self.assertLess(mib, 20)
        rows = [(1, i + 2, 0, 8, 0, 3, 0) for i in range(3000)] * 10  # short enough each, long together
        data = document(wide_pool(["manifest", "u" * axml.NAME_MAX] + [f"a{i}" for i in range(3000)]), element(), *[
            element(attrs=rows), END] * 10, END)
        with mock.patch.object(axml, "KEY_TEXT_MAX", 10 ** 6):
            (got, limitations), mib = peak(lambda: axml.read(data))
        self.assertLess(mib, 20)
        self.assertLess(sum(len(k) - 2 for _, _, attrs in got for k in attrs), 10 ** 6)
        self.assertEqual(len(limitations), 1)

    def test_an_element_with_a_long_name_goes_with_all_it_holds(self):
        long = "n" * (axml.NAME_MAX + 1)
        strings = wide_pool(("manifest", "a", long, long[1:]))
        got = axml.read(document(strings, element(), element(2), element(1), element(1), END, END, END, element(1), END,
                                 END))
        self.assertEqual(got, ([(0, "manifest", {}), (1, "a", {})], [axml.LONG_NOTE.format(1)]))
        got = axml.read(document(strings, element(attrs=[(axml._NONE, 3, 1, 8, 0, 3, 1), (3, 1, 1, 8, 0, 3, 1)]), element(3),
                                 END, END))
        self.assertEqual((sorted(map(len, got[0][0][2])), got[0][1][1], got[1]), (
            [axml.NAME_MAX, axml.NAME_MAX + 3], long[1:], []))
        with self.assertRaises(ValueError):
            axml.read(document(strings, element(2), element(), END, END))
        got = axml.read(document(strings, element(), element(2), element(2), END, element(1), END, END, END))
        self.assertEqual(got, ([(0, "manifest", {})], [axml.LONG_NOTE.format(1)]))

    def test_only_the_names_asked_for(self):
        elements = [(0, "manifest", {"package": "a", "other": "b", "android:name": "c", "tools:name": "d"})]
        for read, make in ((axml.read, A.make_axml), (aabproto.read, A.make_proto_manifest)):
            got, limitations = read(make(elements), None, frozenset(("package", "name")))
            self.assertEqual((got, limitations), ([(0, "manifest", {"package": "a", "android:name": "c"})], []))

    def test_caps(self):
        many = document(pool(), element(), *([element(), END] * 5), END)
        self.assertEqual(axml.read(many)[1], [])
        with mock.patch.object(axml, "ELEMENTS_MAX", 3):
            got, limitations = axml.read(many)
            self.assertEqual((len(got), len(limitations)), (3, 1))
        rows = [(axml._NONE, 1, 1, 8, 0, 3, 1)] * 4
        with mock.patch.object(axml, "ATTRIBUTES_MAX", 6):
            got, limitations = axml.read(document(pool(), element(attrs=rows), element(attrs=rows), END, END))
            self.assertEqual((len(got), len(limitations)), (1, 1))


def varint(n):
    out = b""
    while n > 127:
        out += bytes((n & 127 | 128,))
        n >>= 7
    return out + bytes((n,))


def field(number, data):
    return varint(number << 3 | 2) + varint(len(data)) + data


class ProtoTest(unittest.TestCase):
    def test_the_aapt2_golden_agrees_with_the_axml_one(self):
        proto = aabproto.parse_xml((GOLDEN / "manifest.proto").read_bytes())
        binary = axml.parse((GOLDEN / "manifest.axml").read_bytes())
        self.assertEqual([x[:2] for x in proto], [x[:2] for x in binary])
        for (_, _, got), (_, _, want) in zip(proto, binary):
            want = {k: ("true" if v else "false") if isinstance(v, bool) else str(v) for k, v in want.items()}
            if "android:theme" in want:
                want["android:theme"] = "@android:style/Theme.Material"
            self.assertEqual(got, want)

    def test_fields(self):
        data = b"\x08\x96\x01" + b"\x12\x02hi" + b"\x1d\x01\x00\x00\x00" + b"\x21\x02" + b"\0" * 7
        self.assertEqual(aabproto.fields(data), [(1, 0, 150), (2, 2, b"hi"), (3, 5, 1), (4, 1, 2)])
        self.assertEqual(aabproto.fields(b""), [])
        with mock.patch.object(aabproto, "FIELDS_MAX", 3), self.assertRaises(ValueError):
            aabproto.fields(data)

    def test_damage_is_a_value_error(self):
        for name, data in {"group": b"\x0b\x0c", "end group": b"\x0c", "type 6": b"\x0e", "field 0": b"\x02\x00",
                           "cut varint": b"\x08\x80", "endless varint": b"\x08" + b"\x80" * 11 + b"\x01",
                           "cut field": b"\x0a\x05ab", "cut fixed": b"\x0d\x00", "cut length": b"\x0a\x80",
                           "field number": varint(1 << 32) + b"\x00"}.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    aabproto.fields(data)
                with self.assertRaises(ValueError):
                    aabproto.parse_xml(field(1, field(3, b"manifest")) + data)
        for data in (b"", field(2, b"text"), b"\x08\x01"):
            with self.assertRaises(ValueError):
                aabproto.parse_xml(data)

    def test_order_ids_and_first_attribute(self):
        def node(name, *rest):
            return field(1, field(3, name) + b"".join(rest))
        inner = field(5, node(b"b", field(5, node(b"c")))) + field(5, field(2, b"text")) + field(5, node(b"d"))
        attrs = field(4, field(3, b"1") + b"\x28" + varint(0x01010003)) + field(4, field(2, b"x") + field(3, b"1")) \
            + field(4, field(2, b"x") + field(3, b"2")) + field(4, field(1, b"urn:y") + field(2, b"x"))
        self.assertEqual(aabproto.parse_xml(node(b"a", inner, attrs)),
                         [(0, "a", {"@0x01010003": "1", "x": "1", "{urn:y}x": ""}), (1, "b", {}), (2, "c", {}),
                          (1, "d", {})])

    def test_long_names_are_left_out(self):
        long = "n" * (aabproto.NAME_MAX + 1)
        proto = [(0, "manifest", {long: "x", "android:" + long: "x", "android:name": "y"}), (1, long, {}), (2, "a", {}),
                 (1, "a", {})]
        self.assertEqual(aabproto.read(A.make_proto_manifest(proto)), (
            [(0, "manifest", {"android:name": "y"}), (1, "a", {})], [aabproto.LONG_NOTE.format(3)]))
        for n, uri in ((0, b"u"), (1, long.encode())):
            attribute = field(4, field(1, uri) + field(2, b"n") + field(3, b"v"))
            got, limitations = aabproto.read(field(1, field(3, b"a") + attribute))
            self.assertEqual((len(got[0][2]), limitations), (1 - n, [aabproto.LONG_NOTE.format(1)] * n))
        just = long[1:]
        self.assertEqual(aabproto.read(A.make_proto_manifest([(0, just, {just: "x"})])), ([(0, just, {just: "x"})], []))
        got = aabproto.read(field(1, field(3, b"a") + field(4, field(1, just.encode()) + field(2, b"n"))))
        self.assertEqual((len(got[0][0][2]), got[1]), (1, []))

    def test_fields_of_another_type_are_passed_over(self):
        def number(n, value=2):
            return varint(n << 3) + varint(value)
        noise = number(1) + number(2) + number(3)
        attribute = field(4, noise + b"\x28" + varint(0x01010003) + number(7) + field(5, b"\x01") + noise)
        named = field(4, field(1, b"u") + field(2, b"n") + field(3, b"v") + noise)
        data = number(1) + field(1, field(3, b"a") + number(3) + number(4) + number(5) + attribute + named)
        self.assertEqual(aabproto.parse_xml(data), [(0, "a", {"@0x01010003": "", "{u}n": "v"})])
        self.assertEqual(aabproto.fields(b"\x08" + b"\xff" * 9 + b"\x01"), [(1, 0, (1 << 64) - 1)])

    def test_depth_and_caps_are_said(self):
        data = b""
        for _ in range(3000):
            data = field(1, field(3, b"manifest") + field(5, data))
        got, limitations = aabproto.read(data)
        self.assertEqual((len(got), limitations), (64, [safety.deeper_note(64)]))
        flat = field(1, field(3, b"manifest") + field(5, field(1, field(3, b"x"))) * 9)
        with mock.patch.object(aabproto, "ELEMENTS_MAX", 4):
            got, limitations = aabproto.read(flat)
            self.assertEqual((len(got), len(limitations)), (4, 1))
        with mock.patch.object(aabproto, "FIELDS_MAX", 12):
            got, limitations = aabproto.read(flat)
            self.assertEqual(len(limitations), 1)
            self.assertLess(len(got), 9)
        self.assertEqual(aabproto.read(field(1, field(3, b"\xff")))[1], [safety.UTF8_NOTE])


def raw_dex(texts, type_ids=(), offsets=None):
    """A dex whose string ids can point anywhere; texts are the string_data_items as bytes."""
    at = 0x70 + 4 * len(offsets or texts) + 4 * len(type_ids)
    if offsets is None:
        offsets, pos = [], at
        for t in texts:
            offsets.append(pos)
            pos += len(t)
    else:
        offsets = [at + o for o in offsets]
    b = bytearray(0x70)
    b[:8] = b"dex\n035\0"
    b += struct.pack(f"<{len(offsets)}I", *offsets) + struct.pack(f"<{len(type_ids)}I", *type_ids) + b"".join(texts)
    struct.pack_into("<III", b, 0x20, len(b), 0x70, 0x12345678)
    struct.pack_into("<IIII", b, 0x38, len(offsets), 0x70 if offsets else 0, len(type_ids), 0x70 + 4 * len(offsets))
    return bytes(b)


class DexTest(unittest.TestCase):
    def test_strings_and_types(self):
        data = A.make_dex(A.SNAGDESK_STRINGS, A.SNAGDESK_TYPES)
        self.assertEqual(sorted(dex.strings(data)), sorted(A.SNAGDESK_STRINGS + A.SNAGDESK_TYPES))
        self.assertEqual(sorted(dex.types(data)), sorted(A.SNAGDESK_TYPES))
        self.assertEqual(dex.strings(raw_dex([])), [])
        self.assertEqual(dex.types(raw_dex([b"\1a\0"])), [])
        self.assertEqual(dex.strings(raw_dex([b"\x80\x80\x01a\0"])), ["a"])

    def test_text_that_is_not_plain_utf8_is_said(self):
        reader = dex.Reader(A.make_dex(["smile \U0001f600"], []))
        self.assertIn("\ufffd", list(reader.strings())[0])
        self.assertEqual(reader.limitations, [dex.TEXT_NOTE])
        reader = dex.Reader(A.make_dex(["é"], []))
        self.assertEqual((list(reader.strings()), reader.limitations), (["é"], []))

    def test_damage_is_a_value_error(self):
        good = bytearray(raw_dex([b"\1a\0"], [0]))
        self.assertEqual(dex.types(bytes(good)), ["a"])

        def changed(at, value, form="<I"):
            b = bytearray(good)
            struct.pack_into(form, b, at, value)
            return bytes(b)
        past = bytearray(raw_dex([b"\1a\0"]))
        struct.pack_into("<I", past, 0x70, len(past))  # the string starts where the dex ends
        bad = {"empty": b"", "only a magic": b"dex\n035\0", "in the data after it": bytes(past) + b"\1z\0",
               "magic": b"dey" + bytes(good[3:]), "version": changed(4, 0x41, "<B"),
               "no NUL": changed(7, 1, "<B"), "file size": changed(0x20, len(good) + 1), "tiny": changed(0x20, 8),
               "endian": changed(0x28, 0x78563412), "string ids": changed(0x38, 1 << 30),
               "string ids start": changed(0x3C, 8), "type ids": changed(0x40, 1 << 30),
               "offset past the end": changed(0x70, 1 << 30), "offset in the header": changed(0x70, 4)}
        for name, data in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                dex.strings(data)
        for name, data in {"type index": changed(0x74, 7), "the index after the last": raw_dex(
                [b"\1a\0"], [1, 0x7C]), "types in the header": changed(0x44, 0x2C), "no end": raw_dex([b"\1a"], [0]),
                           "endless length": raw_dex([b"\x80" * 6 + b"\0"], [0])}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                dex.types(data)

    def test_a_table_at_the_end_of_the_file(self):
        b = bytearray(raw_dex([b"\1a\0"]) + struct.pack("<I", 0))
        struct.pack_into("<I", b, 0x20, len(b))
        struct.pack_into("<II", b, 0x40, 1, len(b) - 4)
        self.assertEqual(dex.types(bytes(b)), ["a"])

    def test_a_type_that_names_the_string_after_the_last(self):
        for index in (0, 1):  # the four bytes after the only string id are the offset of a sound string
            b = bytearray(raw_dex([struct.pack("<I", 0x78), b"\1a\0"], offsets=[4]) + struct.pack("<I", index))
            struct.pack_into("<I", b, 0x20, len(b))
            struct.pack_into("<II", b, 0x40, 1, len(b) - 4)
            if index:
                with self.assertRaises(ValueError):
                    dex.types(bytes(b))
            else:
                self.assertEqual(dex.types(bytes(b)), ["a"])

    def test_strings_that_share_bytes(self):
        same = raw_dex([b"\1abc\0"], offsets=[0] * 50)
        self.assertEqual(list(dex.Reader(same).strings((b"a",), 9)), ["abc"])
        self.assertEqual(dex.strings(same), ["abc"] * 50)
        with self.assertRaises(ValueError):
            dex.strings(raw_dex([b"\1" * 500 + b"\0"], offsets=range(400)))

    def test_strings_together_are_no_longer_than_the_file(self):
        body = b"\1" * 200 + b"\0"                        # two strings that end together: 201 bytes, and
        size = 0x70 + 2 * 4 + len(body)
        rest = size - 201
        self.assertEqual(len(dex.strings(raw_dex([body], offsets=[0, 201 - rest]))), 2)     # all the file has
        with self.assertRaises(ValueError):
            dex.strings(raw_dex([body], offsets=[0, 200 - rest]))                           # one byte more

    def test_only_wanted_strings_are_decoded(self):
        texts = [b"\1https://a.test/x\0", b"\1other\0", b"\1https://" + b"a" * 99 + b"\0", b"\1Lio/sentry/A;\0",
                 b"\1[[Lio/sentry/B;\0", b"\1Lio/sentryx/C;\0"]
        reader = dex.Reader(raw_dex(texts, [3, 4, 5, 3]))
        self.assertEqual(list(reader.strings((b"https://",), 50)), ["https://a.test/x"])
        self.assertEqual(reader.longer, 1)
        self.assertEqual(list(reader.types((b"Lio/sentry/",), 50)), ["Lio/sentry/A;", "Lio/sentry/B;"])
        reader = dex.Reader(raw_dex([b"\1https://" + b"a" * 42 + b"\0"]))
        self.assertEqual(len(list(reader.strings((b"https://",), 50))), 1)  # exactly the limit

    def test_caps_are_said(self):
        with mock.patch.object(dex, "IDS_MAX", 2):
            reader = dex.Reader(raw_dex([b"\1a\0", b"\1b\0", b"\1c\0"], [0, 1, 2]))
            self.assertEqual((list(reader.strings()), list(reader.types())), (["a", "b"], ["a", "b"]))
            self.assertEqual(len(reader.limitations), 2)
            self.assertEqual(dex.types(raw_dex([b"\1a\0", b"\1b\0", b"\1c\0"], [2])), ["c"])
        reader = dex.Reader(raw_dex([b"\1a\0"]) + b"more")
        self.assertEqual(len(reader.limitations), 1)


# ------------------------------------------------------------------------------------------------ the facts

class FactsTest(Project):
    def assertFacts(self, records, want):
        self.assertEqual(facts(records), want)
        self.assertLessEqual({r["kind"] for r in records}, set(mobile.KINDS))

    def test_apk(self):
        path = A.make_apk(self.tmp / "a.apk", A.SNAGDESK_MANIFEST, A.SNAGDESK_STRINGS, A.SNAGDESK_TYPES)
        study, records = self.study(path)
        self.assertFacts(records, ANDROID_FACTS)
        self.assertEqual((study["coverage"]["skipped"], study["coverage"]["notes"]), ({}, []))
        digests = {AXML: evidence.sha256_bytes(A.make_axml(A.SNAGDESK_MANIFEST)),
                   DEX: evidence.sha256_bytes(A.make_dex(A.SNAGDESK_STRINGS, A.SNAGDESK_TYPES)), None: None}
        for r in records:
            self.assertEqual(r["source"]["path"], None if r["kind"] == "mobile.sdk" else
                             DEX if r["kind"] == "mobile.endpoint" else AXML)
            self.assertEqual(r["source"]["digest"], digests[r["source"]["path"]])
            self.assertEqual((r["basis"], r["coverage"], r["limitations"], r["by"].split("@")[0]),
                             ("observed", "complete", [], "tool:mobile"))
        for r in by_key(records, "mobile.sdk").values():
            self.assertNotRegex(r["claim"], r"\b1\b")

    def test_aab_and_its_feature_modules(self):
        feature = A.make_proto_manifest([(0, "manifest", {"package": PKG}),
                                         (1, "application", {}), (2, "activity", {"android:name": ".Extra"})])
        path = A.make_aab(self.tmp / "a.aab", A.SNAGDESK_MANIFEST, A.SNAGDESK_STRINGS, A.SNAGDESK_TYPES,
                          {"more/manifest/AndroidManifest.xml": feature, "base/lib/x86/libflutter.so": b"",
                           "base/assets/index.android.bundle": A.SAMPLE_BUNDLE})
        _, records = self.study(path)
        got = facts(records)
        self.assertIn(f"{PKG}.Extra", got["mobile.screen"])
        del got["mobile.screen"][f"{PKG}.Extra"]
        for kind in ("mobile.screen", "mobile.service", "mobile.deeplink", "mobile.permission", "mobile.setting",
                     "mobile.sdk"):
            self.assertEqual(got[kind], ANDROID_FACTS[kind])
        self.assertEqual(sorted(got["mobile.framework"]), ["flutter", "react-native"])
        self.assertIn("base/manifest/AndroidManifest.xml", {r["source"]["path"] for r in records})
        self.assertIn(ANDROID_FACTS["mobile.package"][PKG],
                      [r["data"] for r in records if r["kind"] == "mobile.package"])

    def test_the_goldens_give_the_same_facts(self):
        a, _ = self.lane(stored_zip({AXML: (GOLDEN / "manifest.axml").read_bytes()}))
        b, _ = self.lane(stored_zip({"base/manifest/AndroidManifest.xml": (GOLDEN / "manifest.proto").read_bytes()}))
        want = {k: v for k, v in ANDROID_FACTS.items() if k not in ("mobile.endpoint", "mobile.sdk")}
        self.assertEqual((facts(a), facts(b)), (want, want))

    def test_ipa(self):
        path = A.make_ipa(self.tmp / "a.ipa", A.IPA_INFO)
        study, records = self.study(path)
        self.assertFacts(records, IOS_FACTS)
        self.assertEqual((study["coverage"]["skipped"], study["coverage"]["missing"]), ({}, []))
        for r in records:
            self.assertIsNotNone(r["source"]["digest"])
        profile = evidence.sha256_bytes(A._mobileprovision())
        self.assertEqual(by_key(records, "mobile.setting")["aps-environment"]["source"]["digest"], profile)
        for text in ("Scan a tag", "Find nearby", "Example Team", "ABCDE12345", "keychain"):
            self.assertNotIn(text, self.stored())

    def test_only_the_named_keys_are_read(self):
        info = dict(A.IPA_INFO, XCameraUsageDescription="x", NSOther="x")
        info["NS" + "a" * mobile.VALUE_MAX + "UsageDescription"] = "x"
        profile = b"-" + plistlib.dumps({"Entitlements": {"com.apple.developer.associated-domains": [
            "webcredentials:no.test", "applinks:*.ok.test"]}})
        records, _ = self.ios(info, {"embedded.mobileprovision": profile})
        self.assertEqual(facts(records)["mobile.permission"], IOS_FACTS["mobile.permission"])
        self.assertEqual(sorted(facts(records)["mobile.deeplink"]), ["https://*.ok.test", "snagdesk://"])

    def test_an_xml_info_plist_gives_the_same_facts(self):
        info = plistlib.dumps(A.IPA_INFO)
        records, _ = self.ios(files={"Info.plist": info})
        self.assertFacts(records, IOS_FACTS)
        records, _ = self.ios(files={"Info.plist": b"\xef\xbb\xbf" + info.replace(b"UTF-8", b"ISO-8859-1")})
        self.assertFacts(records, IOS_FACTS)

    def test_xapk_and_folder(self):
        one = apk(strings=A.SNAGDESK_STRINGS, types=A.SNAGDESK_TYPES)
        two = apk([(0, "manifest", {"package": PKG, "split": "x"})], [], ["Lio/sentry/Sentry;", "Lio/sentry/Other;"])
        path = A.make_xapk(self.tmp / "a.xapk", {"base.apk": one, "split.apk": two}, {"manifest.json": "{}"})
        records, _, _ = run_lane(path)
        got = facts(records)
        self.assertEqual(got["mobile.sdk"]["io/sentry"], {"classes": 2})  # one list, each class once
        self.assertEqual({r["source"]["path"] for r in records},
                         {f"base.apk!/{AXML}", f"base.apk!/{DEX}", f"split.apk!/{AXML}", None})
        folder = self.put("apps/x.apk", one).parent.parent
        self.put("apps/y.XAPK", path.read_bytes())
        self.put("notes.txt", b"x")
        study, records = self.study(folder)
        paths = {r["source"]["path"] for r in records}
        self.assertIn(f"apps/x.apk!/{AXML}", paths)
        self.assertIn(f"apps/y.XAPK!/base.apk!/{DEX}", paths)
        self.assertEqual(study["coverage"]["skipped"], {})
        states = {evidence._digest_of(r) is None for r in records if r["kind"] != "mobile.sdk"}
        self.assertEqual(states, {False})

    def test_nesting(self):
        for depth, screens, skipped in ((1, 2, {}), (2, 2, {}), (3, 0, {"depth": 1})):
            path = A.make_nested_zip(self.tmp / "n.xapk", depth=depth)
            records, coverage, _ = run_lane(path)
            self.assertEqual((len(by_key(records, "mobile.screen")), coverage["skipped"]), (screens, skipped))

    def test_android_frameworks_by_name(self):
        cases = {"flutter": ["lib/x86/libflutter.so", "assets/flutter_assets/a/b"], "unity": ["lib/x86/libunity.so"],
                 "react-native": ["lib/x86/libreactnativejni.so"], "xamarin": ["assemblies/Mono.dll"],
                 "capacitor": ["assets/public/index.html", "assets/capacitor.config.json"],
                 "cordova": ["assets/www/index.html"]}
        for key, names in cases.items():
            for name in names:
                with self.subTest(name):
                    records, _ = self.lane(apk(files={name: b"x", name + "2": b"x"}))
                    self.assertEqual(facts(records)["mobile.framework"], {key: {}})
                    r = by_key(records, "mobile.framework")[key]
                    self.assertEqual((r["source"]["path"], r["source"]["digest"], r["limitations"], r["coverage"]),
                                     (name, None, [NAME_ONLY], "complete"))
        files = dict.fromkeys(("lib/libflutter.so", "x/y/libflutter.so", "x/libflutter.so/y", "assets/flutter_assets", "assets/publicx/y",
                               "other/Mono.dll", "assemblies/a.txt", "libunity.so.txt", "a/assets/www/x"), b"x")
        self.assertNotIn("mobile.framework", facts(self.lane(apk(files=files))[0]))

    def test_react_native_carries_the_digest_of_a_bundle_that_was_read(self):
        files = {BUNDLE: A.SAMPLE_BUNDLE, "lib/x86/libreactnativejni.so": b"x"}
        records, _ = self.lane(apk(files=files))
        r = by_key(records, "mobile.framework")["react-native"]
        self.assertEqual((r["source"]["path"], r["limitations"], len(records)), (BUNDLE, [], len({
            (x["kind"], x["key"]) for x in records})))
        self.assertEqual(r["source"]["digest"], evidence.sha256_bytes(A.SAMPLE_BUNDLE.encode()))
        records, coverage = self.lane(apk(files={BUNDLE: b"\0binary"}))  # there, but not read: by name
        r = by_key(records, "mobile.framework")["react-native"]
        self.assertEqual((r["source"]["digest"], r["limitations"], coverage["skipped"]),
                         (None, [NAME_ONLY], {"binary": 1}))
        records, coverage = self.ios(files={"main.jsbundle": b"\0binary"})
        self.assertIsNone(by_key(records, "mobile.framework")["react-native"]["source"]["digest"])
        records, _ = self.lane(stored_zip({APP + "Info.plist": plistlib.dumps(A.IPA_INFO),
                                           APP + "other.jsbundle": b"\0binary"}))
        self.assertNotIn("mobile.framework", facts(records))
        records, _ = self.lane(stored_zip({AXML: A.make_axml(A.SNAGDESK_MANIFEST),
                                           "assets/x.jsbundle": b'a="/api/x"'}))
        self.assertIn("/api/x", facts(records)["mobile.endpoint"])
        self.assertNotIn("mobile.framework", facts(records))

    def test_a_bundle_over_the_limit_and_a_file_named_payload(self):
        files = {AXML: A.make_axml(A.SNAGDESK_MANIFEST), BUNDLE: b"x" * 9000}
        records, coverage = self.lane(stored_zip(files), memberBytes=8000)
        self.assertEqual((by_key(records, "mobile.framework")["react-native"]["limitations"], coverage["skipped"]),
                         ([NAME_ONLY], {"too-large": 1}))
        records, _ = self.lane(stored_zip({"Payload": b"", APP + "Info.plist": plistlib.dumps(A.IPA_INFO)}))
        self.assertIn("mobile.package", facts(records))

    def test_hermes_is_reported_not_decoded(self):
        for records, _ in (self.lane(apk(files={BUNDLE: A.HERMES_BUNDLE})), self.ios(files={
                "main.jsbundle": A.HERMES_BUNDLE})):
            got = by_key(records, "mobile.framework")
            self.assertEqual(sorted(got), ["hermes", "react-native"])
            self.assertEqual((got["hermes"]["limitations"], got["hermes"]["coverage"]),
                             ([jsscan.HERMES_NOTE], "complete"))
            self.assertEqual(got["hermes"]["source"]["digest"], evidence.sha256_bytes(A.HERMES_BUNDLE))
            self.assertNotIn("web.framework", facts(records))
        records, _ = self.ios(files={"other.jsbundle": A.HERMES_BUNDLE, "main.jsbundle": b""})
        self.assertIn("hermes", facts(records)["mobile.framework"])

    def test_ios_names(self):
        files = dict.fromkeys(("Frameworks/Flutter.framework/Flutter", "Frameworks/UnityFramework.framework/x",
                               "Frameworks/Sentry.framework/Info.plist", "Frameworks/libswift.dylib",
                               "Frameworks/.framework/x", "Base.lproj/Main.storyboardc/Info.plist",
                               "Base.lproj/Main.storyboardc/abc-view.nib", "Card.nib", "Old.nib/runtime.nib",
                               "Frameworks/Sentry.framework/SentryView.nib", "Frameworks/Sentry.framework/S.storyboardc/x",
                               "Other.framework/x", "embedded.mobileprovision/x"), b"x")
        files = {**{APP + k: v for k, v in files.items()}, APP + "Info.plist": plistlib.dumps(A.IPA_INFO),
                 APP + "main.jsbundle": b"", "Other/Snag.app/No.nib": b"", "Payload/Snag/No2.nib": b"", "Payload/x": b""}
        records, coverage = self.lane(stored_zip(files), "a.ipa")
        got = facts(records)
        self.assertEqual((coverage["skipped"], coverage["notes"]), ({}, []))
        self.assertEqual(sorted(got["mobile.framework"]), ["flutter", "react-native", "unity"])
        self.assertEqual(got["mobile.sdk"], dict.fromkeys(("Flutter", "UnityFramework", "Sentry"), {"classes": None}))
        self.assertEqual(got["mobile.screen"], dict.fromkeys(("Main", "Card", "Old"),
                                                             {"exported": None, "launcher": False}))
        for kind in ("mobile.sdk", "mobile.screen"):
            for r in by_key(records, kind).values():
                self.assertEqual((r["source"]["digest"], r["limitations"]), (None, [NAME_ONLY]))
        self.assertIsNone(by_key(records, "mobile.sdk")["Sentry"]["source"]["path"])
        self.assertEqual(by_key(records, "mobile.screen")["Main"]["source"]["path"],
                         APP + "Base.lproj/Main.storyboardc/Info.plist")

    def test_only_the_apps_own_plist_is_read(self):
        other = plistlib.dumps({"CFBundleIdentifier": "com.example.wrong"})
        records, _ = self.ios(files={"PlugIns/A.appex/Info.plist": other, "Frameworks/A.framework/Info.plist": other})
        self.assertEqual(sorted(facts(records)["mobile.package"]), ["com.example.snag"])

    def test_resource_references_are_kept_and_said(self):
        manifest = [(0, "manifest", {"package": "a.b"}), (1, "application", {
            "android:networkSecurityConfig": A.Ref(0x7F0A0001)}), (2, "activity", {"android:name": ".A"}),
            (3, "intent-filter", {}), (4, "action", {"android:name": "android.intent.action.VIEW"}),
            (4, "category", {"android:name": "android.intent.category.BROWSABLE"}),
            (4, "data", {"android:scheme": "https", "android:host": A.Ref(0x7F0B0002)})]
        records, coverage = self.lane(apk(manifest))
        self.assertEqual(facts(records)["mobile.setting"], {"networkSecurityConfig": {"value": "@0x7f0a0001"}})
        self.assertEqual(list(facts(records)["mobile.deeplink"]), ["https://@0x7f0b0002"])
        self.assertEqual(coverage["notes"], [mobile.ARSC])
        _, coverage = self.lane(apk(manifest[:2] + [(2, "activity", {"android:name": ".A"})]))  # plain values after it
        self.assertEqual(coverage["notes"], [mobile.ARSC])

    def test_endpoints_of_a_dex(self):
        strings = ["https://planted@a.test/x?key=planted#planted", "http://b.test:8080/a;sid=planted/b", "/api/x?q=planted",  # scan-private: allow
                   "/v9/y", "/vx/z", "/apix/z", "ftp://c.test/", "https://%s/x", "see https://d.test/x", "https://",
                   "https://e.test/a sentence", 'https://f.test/"quoted"', "/api/who@mail.example.test/z", "HTTPS://g.test/"]  # scan-private: allow
        records, coverage = self.lane(apk(strings=strings, types=[]))
        got = by_key(records, "mobile.endpoint")
        self.assertEqual(sorted(got), ["/api/x", "/api/{id}/z", "/v9/y", "http://b.test:8080/a/b", "https://a.test/x"])
        self.assertNotIn("planted", json.dumps(records))
        self.assertEqual(coverage["notes"], ["3 URLs could not be read safely and were left out"])
        self.assertEqual(got["https://a.test/x"]["source"]["excerpt"], "https://a.test/x")

    def test_at_most_300_endpoints_per_dex(self):
        for n, note in ((300, 0), (301, 1)):
            strings = [f"/api/e{i:04d}" for i in range(n)] + [f"/api/e{0:04d}?again"]
            records, coverage = self.lane(apk(strings=strings, types=[]))
            got = by_key(records, "mobile.endpoint")
            self.assertEqual((len(got), len(coverage["notes"])), (300, note))
            self.assertEqual({(r["coverage"], len(r["limitations"])) for r in got.values()},
                             {("partial", 1) if note else ("complete", 0)})
            self.assertNotIn("/api/e0300", got)

    def test_sdk_list(self):
        types = [f"Lcom/facebook/p{i:02d}/C{j};" for i in range(40) for j in range(1 + (i == 39))] + [
            "Lcom/facebookx/A;", "Lokhttp3x/A;", "[[Lokhttp3/B;", "Lokhttp3/B;", "Lokhttp3/C;", "Lokhttp3/D;",
            "Lcom/other/A;", "I"]
        records, _ = self.lane(apk(strings=[], types=types))
        got = facts(records)["mobile.sdk"]
        self.assertEqual(len(got), 30)
        self.assertEqual((got["okhttp3"], got["com/facebook/p39"]), ({"classes": 3}, {"classes": 2}))
        self.assertIn("com/facebook/p27", got)
        self.assertNotIn("com/facebook/p28", got)
        with mock.patch.object(mobile, "PACKAGES_MAX", 5):
            records, coverage = self.lane(apk(strings=[], types=types))
            self.assertEqual(len(by_key(records, "mobile.sdk")), 5)
            self.assertEqual({r["coverage"] for r in by_key(records, "mobile.sdk").values()}, {"partial"})
            self.assertEqual(len(coverage["notes"]), 1)
            files = {AXML: A.make_axml(A.SNAGDESK_MANIFEST), DEX: A.make_dex([], types[:5]),
                     "classes2.dex": A.make_dex([], ["Lcom/facebook/p00/New;", "Lcom/facebook/p01/C0;"])}
            records, coverage = self.lane(stored_zip(files))
            got = facts(records)["mobile.sdk"]
            self.assertEqual((got["com/facebook/p00"], got["com/facebook/p01"], coverage["notes"]),
                             ({"classes": 2}, {"classes": 1}, []))

    def test_an_sdk_list_that_misses_a_dex_says_so(self):
        good = A.make_dex([], ["Lio/sentry/A;"])
        for other, limits in ((good + b"x", {}), (good + b"\0" * 5000, {"memberBytes": 5000}), (b"dex", {})):
            records, _ = self.lane(stored_zip({AXML: A.make_axml(A.SNAGDESK_MANIFEST), DEX: good, "x.dex": other}),
                                   **limits)
            r = by_key(records, "mobile.sdk")["io/sentry"]
            self.assertEqual((r["data"], r["coverage"], r["limitations"]),
                             ({"classes": 1}, "partial", [mobile.SDK_PARTIAL]))

    def test_an_sdk_list_is_partial_when_a_dex_or_an_apk_was_skipped(self):
        manifest = A.ZipEntry(AXML, A.make_axml(A.SNAGDESK_MANIFEST), method=0)
        one = A.ZipEntry(DEX, A.make_dex([], ["Lokhttp3/A;"]), method=0)
        two = A.make_dex([], ["Lokhttp3/B;", "Lcom/stripe/C;"])
        good = A.zip_bytes([manifest, one])
        encrypted = A.zip_bytes([manifest, one, A.ZipEntry("classes2.dex", b"", method=0, flags=1, compressed=two,
                                                           usize=len(two), crc=1)])
        self.put("link/a.apk", good)
        self.put("link/b.apk", good[:-30])
        cases = {"encrypted": (encrypted, {}), "ratio": (A.zip_bytes([manifest, one, A.ZipEntry(
            "classes2.dex", b"", compressed=two, usize=10 ** 6, crc=1)]), {"ratioBytes": 10 ** 5}),
                 "limit": (A.zip_bytes([manifest, one, A.ZipEntry("z", b"", method=0)]), {"archiveEntries": 2}),
                 "malformed": (A.xapk_bytes({"base.apk": good, "split.apk": good[:-30]}), {}),
                 "xapk encrypted": (A.zip_bytes([A.ZipEntry("base.apk", good, method=0), A.ZipEntry(
                     "split.apk", b"", method=0, flags=1, compressed=good, usize=len(good), crc=1)]), {})}
        for name, (data, limits) in cases.items():
            with self.subTest(name):
                records, coverage = self.lane(data, **limits)
                self.assertEqual(coverage["skipped"], {name.split()[-1]: 1})
                r = by_key(records, "mobile.sdk")["okhttp3"]
                self.assertEqual((r["data"], r["coverage"], r["limitations"]),
                                 ({"classes": 1}, "partial", [mobile.SDK_PARTIAL]))
        records, _, _ = run_lane(self.tmp / "in" / "link")
        self.assertEqual(by_key(records, "mobile.sdk")["okhttp3"]["coverage"], "partial")
        for rel, coverage in (("b.APK", "partial"), ("b.txt", "complete")):  # the walk itself skips it, as it does a link
            def files(target):
                target.on_skip(rel, "symlink", None)
                target.on_skip("c.txt", "error", None)
                yield "a.apk"
            with mock.patch.object(engine.Target, "files", files):
                records, study, _ = run_lane(self.tmp / "in" / "link")
            self.assertEqual(by_key(records, "mobile.sdk")["okhttp3"]["coverage"], coverage)
            self.assertEqual(study["skipped"], {"symlink": 1, "error": 1})
        records, _ = self.lane(A.zip_bytes([manifest, one, A.ZipEntry("assets/x.apk", b"", method=0, flags=1,
                                                                      compressed=b"x", usize=1, crc=1)]))
        self.assertEqual(by_key(records, "mobile.sdk")["okhttp3"]["coverage"], "complete")  # never read, as item 7 says

    def test_endpoints_of_a_bundle(self):
        text = ('var a="https://planted@a.test/x?key=planted";var secretish="planted-neighbour";\n\n'  # scan-private: allow
                'b=`/api/${user.id}/z`;c=`/api/${f("planted")}/y`;d="/v1/x";e="/v1/x";g=\'/v2/q;s=planted\';\n'
                'h=`https://h.test/${a+"planted"}`;i="/v1/x";j="/v3/${k}";')
        records, coverage = self.lane(apk(files={BUNDLE: text}))
        got = by_key(records, "mobile.endpoint")
        self.assertEqual({k: r["source"]["line"] for k, r in got.items()},
                         {"https://a.test/x": 1, "/api/{id}/z": 3, "/api/{param}/y": 3, "/v1/x": 3, "/v2/q": 3,
                          "https://h.test/{param}": 4, "/v3/${k}": 4})
        self.assertNotIn("planted", json.dumps(records))
        self.assertTrue(got["/v1/x"]["source"]["excerpt"].startswith('"/v1/x"'))
        self.assertEqual(coverage["notes"], [])
        records, coverage = self.lane(apk(files={BUNDLE: 'a=`/api/${b+`${c}`}/x`;d="/api/d"'}))
        self.assertEqual(list(facts(records)["mobile.endpoint"]), ["/api/d"])  # a template inside a template
        self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["url"].format(1)])

    def test_a_url_with_a_password_is_kept_without_its_user(self):
        url, aws = "https://u:" + "planted-url-pw@h.test/q?x=1", SECRETS["aws-key"]  # scan-private: allow
        records, coverage = self.lane(apk(strings=[url, f"https://{aws}:x@g.test/", f"https://u:x@h.test/{aws}"], types=[]))  # scan-private: allow
        self.assertEqual(facts(records)["mobile.endpoint"], {"https://h.test/q": {"from": "dex"}})
        self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["secret"].format(2)])
        text = f'a="{url}";b=`https://u:planted-url-pw@h.test/${{i}}`;c="https://{aws}:x@g.test/";'  # scan-private: allow
        records, coverage = self.lane(apk(files={BUNDLE: text}))
        got = by_key(records, "mobile.endpoint")
        self.assertEqual(sorted(got), ["https://h.test/q", "https://h.test/{i}"])
        self.assertRegex(got["https://h.test/q"]["source"]["excerpt"], r"^.https://[^ ]*/q")
        self.assertNotIn("planted", json.dumps([records, coverage]))
        self.assertIn(mobile.LEFT_OUT["secret"].format(1), coverage["notes"])
        want = {"aws-key"} | {"url-password"} & set(safety.SECRET_PATTERNS)
        self.assertEqual({k.split("@")[0] for k in facts(records)["secret.embedded"]}, want)

    def test_what_is_kept_of_a_url_is_looked_at_again(self):
        aws = SECRETS["aws-key"]
        url = f"https://h.test/{aws}/x"
        with mock.patch.object(mobile, "_secret_url", return_value=False):
            records, coverage = self.lane(apk(HEAD + filters({"scheme": "https"}, {"host": aws + ".h.test"}), [url, "/api/a"], [],
                                              {BUNDLE: f'x="{url}";y="/api/ok"'}))
        self.assertEqual(facts(records)["mobile.endpoint"], {"/api/a": {"from": "dex"}, "/api/ok": {"from": "bundle"}})
        self.assertEqual({r["coverage"] for r in records if r["kind"] == "mobile.endpoint"}, {"partial"})
        self.assertNotIn("mobile.deeplink", facts(records))
        self.assertIn(mobile.LEFT_OUT["secret"].format(3), coverage["notes"])
        self.assertNotIn(aws, json.dumps([records, coverage]))

    WEB = 'fetch("/api/x");k="' + FT.SECRETS["aws-key"] + '"'

    def test_web_assets_of_android_apps(self):
        files = {"assets/public/a.js": self.WEB, "assets/www/b/c.MJS": 'x="/api/y"', "assets/public/a.js.map": self.WEB,
                 "assets/public/index.html": "<script>x=1</script>", "assets/www/b.HTM": "", "assets/public/x.css": self.WEB,
                 "assets/other/d.js": self.WEB, "assets/capacitor.config.json": '{"k":"' + FT.SECRETS["aws-key"] + '","u":"/api/z"}'}
        for make, base in ((lambda f: apk(files=f), ""), (lambda f: A.aab_bytes(A.SNAGDESK_MANIFEST, None, None, f), "more/")):
            records, coverage = self.lane(make({base + k: v for k, v in files.items()}))
            got = facts(records)
            self.assertEqual(sorted(got["mobile.endpoint"]), ["/api/x", "/api/y"])
            self.assertEqual(sorted(got["secret.embedded"]), [f"aws-key@{base}assets/capacitor.config.json",
                                                              f"aws-key@{base}assets/public/a.js"])
            self.assertIn("ANY /api/x", got["web.api-call"])
            self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["html"].format(2)])
            for key in ("capacitor", "cordova"):
                r = by_key(records, "mobile.framework")[key]
                self.assertEqual((r["source"]["digest"], r["limitations"]), (None, [NAME_ONLY]))

    def test_web_assets_of_ios_apps(self):
        plain = {APP + "Info.plist": plistlib.dumps(A.IPA_INFO), APP + "public/a.js": self.WEB, APP + "www/b.js": 'x="/api/y"',
                 APP + "x/public/c.js": self.WEB, APP + "public/i.html": "", "Payload/Other.app/public/d.js": self.WEB}
        for marks, frameworks in (((), []), (("capacitor.config.json",), ["capacitor"]), (("config.xml",), ["cordova"]),
                                  (("capacitor.config.json", "config.xml"), ["capacitor", "cordova"]),
                                  (("x/config.xml",), [])):
            records, coverage = self.lane(stored_zip({**plain, **{APP + m: self.WEB for m in marks}}))
            got = facts(records)
            self.assertEqual(sorted(got.get("mobile.framework", {})), frameworks)
            self.assertEqual(sorted(got.get("mobile.endpoint", {}))[:-1], ["/api/x", "/api/y"] if frameworks else [])
            self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["html"].format(1)] if frameworks else [])
            want = [f"aws-key@{APP}capacitor.config.json"] * ("capacitor" in frameworks) + [
                f"aws-key@{APP}public/a.js"] * bool(frameworks)
            self.assertEqual(sorted(got.get("secret.embedded", {})), want)
        no_www = {k: v for k, v in plain.items() if "/www/" not in k}
        no_www[APP + "www"] = ""   # a file, not the folder
        records, _ = self.lane(stored_zip({**no_www, APP + "config.xml": ""}))
        self.assertNotIn("mobile.framework", facts(records))
        self.assertIn("/api/x", facts(records)["mobile.endpoint"])

    def test_web_assets_have_the_limits_of_a_bundle(self):
        name = "assets/www/a.js"
        _, coverage = self.lane(apk(files={name: "x" * 5001}), textBytes=5000)
        self.assertEqual(coverage["skipped"], {"too-large": 1})
        self.assertEqual(coverage["notes"], [mobile.UNREAD.format("a JavaScript bundle", "it is larger than 5,000 bytes",
                                                                  mobile.JS_LOSS)])
        self.assertEqual(self.lane(apk(files={name: "x" * 5000}), textBytes=5000)[1]["skipped"], {})
        with mock.patch.object(mobile, "HINTS_MAX", 3):
            for path in (name, "assets/capacitor.config.json"):
                _, coverage = self.lane(apk(files={path: "AKIA" * 4}))
                self.assertEqual(coverage["skipped"], {"limit": 1})
        key = SECRETS["private-key"].split("\n")
        records, _ = self.lane(apk(files={name: "\n".join([key[0], '"/api/no"'] + key[1:]) + '\nx="/api/ok"'}))
        self.assertEqual(list(facts(records)["mobile.endpoint"]), ["/api/ok"])
        files = {f"assets/www/{i}.js": f'fetch("/api/p{i}")' for i in range(4)}
        for most, notes in ((4, 0), (3, 1)):
            with mock.patch.object(mobile, "WEB_FILES_MAX", most):
                records, coverage = self.lane(apk(files=files))
            self.assertEqual(sorted(facts(records)["mobile.endpoint"]), [f"/api/p{i}" for i in range(most)])
            self.assertEqual(len(coverage["notes"]), notes)
            web = [r for r in records if r["source"]["digest"] and r["source"]["path"].endswith(".js")]
            self.assertEqual(len(web), 2 * most)
            self.assertEqual({(r["coverage"], tuple(r["limitations"])) for r in web},
                             {("partial", (mobile.WEB_CUT,)) if notes else ("complete", ())})

    def test_coverage_of_what_was_not_read_completely(self):
        good = A.make_dex(A.SNAGDESK_STRINGS, A.SNAGDESK_TYPES)
        records, coverage = self.lane(stored_zip({AXML: A.make_axml(A.SNAGDESK_MANIFEST), DEX: good + b"x",
                                                  "classes2.dex": b"dex\n"}))
        for kind in ("mobile.endpoint", "mobile.sdk"):
            for r in by_key(records, kind).values():
                self.assertEqual((r["coverage"], len(r["limitations"])), ("partial", 1))
        self.assertEqual(coverage["skipped"], {"malformed": 1})
        self.assertEqual(len(coverage["notes"]), 2)
        with mock.patch.object(axml, "ELEMENTS_MAX", 9):
            records, coverage = self.lane(apk())
        self.assertTrue(records)
        self.assertEqual({(r["coverage"], len(r["limitations"])) for r in records}, {("partial", 1)})
        self.assertEqual(len(coverage["notes"]), 1)
        records, _ = self.lane(apk(files={BUNDLE: b'x="/api/a";\xff'}))
        self.assertEqual({(r["coverage"], tuple(r["limitations"])) for r in records if r["source"]["path"] == BUNDLE},
                         {("partial", (safety.UTF8_NOTE,))})

    def test_what_was_left_out_makes_the_member_partial(self):
        def coverages(records):
            return {(r["coverage"], tuple(r["limitations"])) for r in records if r["source"]["path"] != None}  # noqa: E711
        long, aws, lost = "a" * (mobile.VALUE_MAX + 1), SECRETS["aws-key"], {("partial", (mobile.LOST,))}
        for strings in (["https://h.test/" + long], ["/api/" + aws], ["https://%s/x"]):
            records, _ = self.lane(stored_zip({AXML: A.make_axml(A.SNAGDESK_MANIFEST), DEX: A.make_dex(
                strings + ["/api/ok"], ["Lokhttp3/A;"])}))
            self.assertEqual(coverages(r for r in records if r["kind"] == "mobile.endpoint"), lost)
            self.assertEqual(by_key(records, "mobile.sdk")["okhttp3"]["coverage"], "complete")
        for bad in ("Lokhttp3/" + long + ";", f"Lokhttp3/{aws}/A;"):
            records, _ = self.lane(apk(strings=["/api/ok"], types=["Lokhttp3/A;", bad]))
            self.assertEqual(by_key(records, "mobile.sdk")["okhttp3"]["coverage"], "partial")
        ok = {"scheme": "ok"}
        for bad in (filters({"scheme": aws}), filters({"scheme": "a b"}), filters({"scheme": "a", "host": long}),
                    [(2, "activity", {"android:name": aws})]):
            records, _ = self.lane(apk(HEAD + filters(ok) + bad))
            self.assertEqual((coverages(records), len(records)), (lost, 3))
        self.assertEqual(coverages(self.lane(apk(HEAD + filters(ok)))[0]), {("complete", ())})
        for info in ({"CFBundleVersion": long}, {"UIBackgroundModes": ["ok", aws]}, {"NSAppTransportSecurity": {
                "NSExceptionDomains": {"a b": {}}}}, {"CFBundleURLTypes": [{"CFBundleURLSchemes": [aws]}]}):
            for fmt in (plistlib.FMT_XML, plistlib.FMT_BINARY):
                records, _ = self.ios(files={"Info.plist": plistlib.dumps(dict(A.IPA_INFO, **info), fmt=fmt)})
                got = [r for r in records if r["source"]["path"] == APP + "Info.plist" and r["kind"] != "secret.embedded"]
                self.assertEqual((coverages(got), len(got) > 4), (lost, True))
        profile = plistlib.dumps({"Entitlements": {"aps-environment": "x", "com.apple.developer.associated-domains": [
            "applinks:a.test", "applinks:a b"]}})
        records, _ = self.ios(files={"embedded.mobileprovision": profile})
        self.assertEqual(coverages(r for r in records if "provision" in r["source"]["path"]), lost)

    def test_long_values_and_too_many_links(self):
        long = "a" * (mobile.VALUE_MAX + 1)
        manifest = [(0, "manifest", {"package": "a.b", "android:versionName": long}),
                    (1, "uses-permission", {"android:name": long}),
                    (1, "uses-permission", {"android:name": "a" * mobile.VALUE_MAX}),
                    (1, "application", {"android:label": long}), (2, "activity", {"android:name": ".A"})]

        def links(*datas):
            return [(3, "intent-filter", {}), (4, "action", {"android:name": "android.intent.action.VIEW"}),
                    (4, "category", {"android:name": "android.intent.category.BROWSABLE"})] + [
                        (4, "data", {f"android:{k}": v for k, v in d.items()}) for d in datas]
        manifest += links({"scheme": "ok"}) + links({"scheme": "bad", "host": long}, {"scheme": "bad"})
        manifest += links(*[{"scheme": f"s{i}", "host": f"h{i}", "path": f"/p{i}"} for i in range(22)])
        records, coverage = self.lane(apk(manifest))
        got = facts(records)
        self.assertEqual(list(got["mobile.deeplink"]), ["ok://"])  # never "bad://": the app does not open that
        self.assertEqual(got["mobile.package"]["a.b"]["versionName"], None)
        self.assertEqual([len(k) for k in got["mobile.permission"]], [200])
        self.assertEqual({r["coverage"] for r in records}, {"partial"})
        self.assertEqual(sorted(coverage["notes"]), sorted([mobile.LEFT_OUT["long"].format(3),
                                                            mobile.LEFT_OUT["links"].format(1)]))
        many = manifest[:1] + manifest[3:5]
        for i in range(4):
            many += links(*[{"scheme": f"s{i}{j}", "host": f"h{j}", "path": f"/p{j}"} for j in range(20)])
        with mock.patch.object(mobile, "LINKS_MAX", 16_000):
            _, coverage = self.lane(apk(many))
        self.assertIn(mobile.LEFT_OUT["links"].format(2), coverage["notes"])

    def test_links_lose_what_the_web_lane_drops(self):
        def links(**d):
            return apk([(0, "manifest", {"package": "a.b"}), (1, "application", {}),
                        (2, "activity", {"android:name": ".A"}), (3, "intent-filter", {}),
                        (4, "data", {f"android:{k}": v for k, v in d.items()}),
                        (4, "action", {"android:name": "android.intent.action.VIEW"}),
                        (4, "category", {"android:name": "android.intent.category.BROWSABLE"})])
        cases = [(dict(scheme="https", host="u:planted@h.test", path="/x?k=planted"), "https://h.test/x"),  # scan-private: allow
                 (dict(scheme="https", host="*.h.test", pathPattern="/a/.*;s=planted"), "https://*.h.test/a/.*"),
                 (dict(scheme="https", host="h.test/planted", pathPrefix="/me@mail.example.test/z"), "https://h.test/{id}/z"),  # scan-private: allow
                 (dict(scheme="https", host="h.test?planted@x.test"), None), (dict(scheme="a", host="b c"), None),  # scan-private: allow
                 (dict(scheme="https", host="h.test", path="#planted"), None)]
        for given, want in cases:
            with self.subTest(given):
                records, coverage = self.lane(links(**given))
                self.assertEqual(list(facts(records).get("mobile.deeplink", {})), [want] if want else [])
                self.assertEqual(len(coverage["notes"]), 0 if want else 1)
                self.assertNotIn("planted", json.dumps([records, coverage]))

    def test_a_scheme_is_a_scheme_or_there_is_no_link(self):
        google = "com.googleusercontent.apps.123456789012-" + "abcdefgh" * 4  # what Google Sign-In needs: 72 characters
        self.assertEqual(len(google), 72)
        good = ("https", "a", "x-y.z+1", google, "my_app", "S" + "a" * 189, "@string/scheme", "${scheme}", "{scheme}")
        bad = ("https://admin:planted@h.test/x?token=planted", "planted@example.test", "", " ", "1a", "a b", "a/b", "a:",  # scan-private: allow
               "S" + "a" * 255, "_a", "a~b", "é", "https://", "x${a}")
        for scheme in good + bad:
            with self.subTest(scheme):
                records, coverage = self.lane(apk(HEAD + filters({"scheme": scheme}) + filters({"scheme": "ok"}, name=".B")
                                                  + filters({"scheme": scheme, "host": "h.test"}, {"scheme": "other"},
                                                            name=".C")))
                want = {f"{scheme}://", f"{scheme}://h.test"} if scheme in good else set()  # a bad one costs only itself
                self.assertEqual(set(facts(records)["mobile.deeplink"]), {"ok://", "other://h.test"} | want)
                if scheme in bad:
                    self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["url"].format(2)])
                    self.assertEqual({r["coverage"] for r in records}, {"partial"})
                    self.assertNotIn("planted", json.dumps([records, coverage]))
                info = dict(A.IPA_INFO, CFBundleURLTypes=[{"CFBundleURLSchemes": [scheme, "other"]},
                                                          {"CFBundleURLSchemes": ["ok"]}])
                records, coverage = self.ios(info)
                got = set(facts(records)["mobile.deeplink"]) - {"https://snagdesk.example.test"}
                self.assertEqual(got, {"ok://", "other://"} | ({f"{scheme}://"} if scheme in good else set()))
                self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["url"].format(1)] if scheme in bad else [])
        for scheme in (5, True, 1.5, ["a"], {"a": 1}, b"a"):
            records, coverage = self.ios(dict(A.IPA_INFO, CFBundleURLTypes=[{"CFBundleURLSchemes": [scheme]}]))
            self.assertEqual(list(facts(records)["mobile.deeplink"]), ["https://snagdesk.example.test"])
            self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["url"].format(1)])

    def test_a_scheme_of_255_characters(self):
        for n, want in ((255, 1), (256, 0)):
            scheme = "a" * n
            for records, coverage in (self.lane(apk(HEAD + filters({"scheme": scheme}))),
                                      self.ios({"CFBundleIdentifier": "a.b", "CFBundleURLTypes": [
                                          {"CFBundleURLSchemes": [scheme]}]})):
                links = [k for k in facts(records).get("mobile.deeplink", {}) if k.startswith("a")]
                self.assertEqual(len(links), want)
                self.assertEqual(coverage["notes"], [] if want else [mobile.LEFT_OUT["url"].format(1)])

    def test_a_dropped_scheme_costs_only_itself(self):
        aws = SECRETS["aws-key"]
        for bad, why in (("a b", "url"), (aws, "secret"), ("a" * (mobile.VALUE_MAX + 1), "long")):
            datas = ({"scheme": bad, "host": "h.test"}, {"scheme": bad, "path": "/p"}, {"scheme": "ok"})
            records, coverage = self.lane(apk(HEAD + filters(*datas)))
            self.assertEqual(list(facts(records)["mobile.deeplink"]), ["ok://h.test/p"])  # the filter's own link
            self.assertEqual(coverage["notes"], [mobile.LEFT_OUT[why].format(2)])
            self.assertEqual({(r["coverage"], tuple(r["limitations"])) for r in records}, {("partial", (mobile.LOST,))})
            records, coverage = self.lane(apk(HEAD + filters({"scheme": bad}, {"host": "h.test"})))
            self.assertNotIn("mobile.deeplink", facts(records))  # no scheme is left
            records, _ = self.lane(apk(HEAD + filters({"scheme": bad}, {"scheme": "ok", "host": "a b"})))
            self.assertNotIn("mobile.deeplink", facts(records))  # an unsound host still costs the filter
            for name in ("scheme", "name"):  # Android reads only its own attribute: the other does not take its place
                both = [(0, "manifest", {"package": "a.b"}), (1, "application", {}), (2, "activity", {
                    "android:name": ".A"})] + filters({"scheme": "ok"})[1:]
                if name == "scheme":
                    both[-1] = (4, "data", {"scheme": "fake", "android:scheme": bad})
                else:
                    both.append((1, "uses-permission", {"name": "fake", "android:name": "a" * (mobile.VALUE_MAX + 1)}))
                self.assertNotIn("fake", json.dumps(self.lane(apk(both))[0]))
            records, coverage = self.ios(dict(A.IPA_INFO, CFBundleURLTypes=[{"CFBundleURLSchemes": [bad, "ok", bad + "b"]}]))
            self.assertIn("ok://", facts(records)["mobile.deeplink"])
            self.assertEqual(coverage["notes"], [mobile.LEFT_OUT[why].format(2)])
            self.assertNotIn(aws, json.dumps(records))

    def test_the_clock_is_read_between_the_literals_and_the_excerpts(self):
        now, find = [0], jsscan.endpoint_literals

        def literals(text):
            yield from find(text)
            now[0] = 100
        with mock.patch.object(jsscan, "endpoint_literals", literals), mock.patch.object(
                jsscan, "analyze", return_value=0), mock.patch.object(jsscan, "excerpt_copy") as copy:
            _, _, stopped = run_lane(self.put("a.apk", apk(files={BUNDLE: 'x="/api/a"'})), clock=lambda: now[0], timeLimit=9)
        self.assertEqual((stopped, copy.call_count), ("time-limit", 0))

    def test_only_a_port_follows_a_host_and_a_path_has_no_user(self):
        hosts = {"h.test:8443": True, "[::1]": True, "[::1]:80": True, "*.h.test:1": True, "${host}:${port}": True,
                 "admin:planted": False, "h.test:0": False, "h.test:65536": False, "h.test:65535": True, "h.test:": False,
                 "a:b:1": False, "h.test:123456": False, "[::1]x": False}
        paths = {"/a/@name": True, "/a": True, "a/b": True, "//admin:planted@localhost/x": False, "//h/x": False,  # scan-private: allow
                 "/x/admin:planted@localhost": False, "planted@localhost": False,  # scan-private: allow
                 "/r/https://admin:planted@h.test/x": False, "/r/https://h.test/@x": True}  # scan-private: allow
        for part, cases in (("host", hosts), ("path", paths)):
            for value, sound in cases.items():
                with self.subTest(value):
                    data = {"scheme": "https", "host": "h.test", part: value}
                    records, coverage = self.lane(apk(HEAD + filters(data)))
                    links = list(facts(records).get("mobile.deeplink", {}))
                    want = f"https://{value}" if part == "host" else "https://h.test/" + value.removeprefix("/")
                    self.assertEqual(links, [want] if sound else [])
                    self.assertEqual(coverage["notes"], [] if sound else [mobile.LEFT_OUT["url"].format(1)])
                    self.assertNotIn("planted", json.dumps([records, coverage]))

    def test_a_link_part_that_is_not_text(self):
        for value in (5, True):
            records, coverage = self.lane(apk(HEAD + filters({"scheme": "https"}, {"host": value})))
            self.assertNotIn("mobile.deeplink", facts(records))
            self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["url"].format(1)])

    def test_prefixed_elements_are_the_elements_the_engine_sees(self):
        aws = SECRETS["aws-key"]
        for data, inner in (("data", "intent-filter"), ("x:data", "x:intent-filter"), ("{u}data", "{u}intent-filter"),
                            ("a:b:data", "a:b:intent-filter")):
            with self.subTest(data):
                records, coverage = self.lane(apk(HEAD + filters({"scheme": "https"}, {"host": aws + ".h.test"}, data=data,
                                                                 filter=inner)))
                self.assertEqual((sorted(facts(records)), coverage["notes"]), (
                    ["mobile.package", "mobile.screen"], [mobile.LEFT_OUT["secret"].format(1)]))
                records, coverage = self.lane(apk(HEAD + filters({"scheme": "https"}, {"host": "h.test"}, data=data,
                                                                 filter=inner)))
                self.assertEqual(list(facts(records)["mobile.deeplink"]), ["https://h.test"])
                wide = [{"scheme": f"s{i}", "host": f"h{i}"} for i in range(120)]  # 14,400 links
                records, coverage = self.lane(apk(HEAD + filters(*wide, data=data, filter=inner)))
                self.assertNotIn("mobile.deeplink", facts(records))
                self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["links"].format(1)])
        plain = [(0, "manifest", {"package": "a.b"}), (1, "uses-permission", {"android:name": "p"})] + HEAD[1:] + filters(
            {"scheme": "ok"})
        want, _ = self.lane(apk(plain))
        got, _ = self.lane(apk([(d, "x:" + n, a) for d, n, a in plain]))
        self.assertEqual(facts(got), facts(want))
        self.assertEqual(len(want), 4)

    def test_data_elements_out_of_place(self):
        data = {"android:scheme": "no"}
        manifest = [(0, "manifest", {"package": "a.b"}), (1, "application", {}), (2, "data", data),
                    (2, "activity", {"android:name": ".A"}), (3, "intent-filter", {}),
                    (4, "action", {"android:name": "android.intent.action.VIEW"}), (5, "data", data),
                    (4, "category", {"android:name": "android.intent.category.BROWSABLE"}),
                    (4, "data", {"android:scheme": "yes", "android:host": ""}), (3, "meta-data", {}),
                    (4, "data", {"android:host": "b c"}), (4, "intent-filter", {})]
        records, _ = self.lane(apk(manifest))
        self.assertEqual(list(facts(records)["mobile.deeplink"]), ["yes://"])

    def test_the_words_beside_a_token(self):
        lane = mobile._Lane(mock.Mock(), mock.Mock())
        with mock.patch.object(mobile, "TOKENS_MAX", 100):
            self.assertTrue(lane.crowded("a" * 200 + ".eyJ"))
            self.assertTrue(lane.crowded(".eyJ" + "a" * 200))
            self.assertFalse(lane.crowded("a" * 200 + " b.eyJ"))
            self.assertFalse(lane.crowded(("a" * 40 + ".eyJ ") * 9))

    def test_foreign_attributes_do_not_replace_androids(self):
        manifest = [(0, "manifest", {"package": "a.b"}),
                    (1, "uses-permission", {"android:name": "right", "tools:name": "wrong"}),
                    (1, "uses-permission", {"name": "plain", "android:name": "better"})]
        records, _ = self.lane(apk(manifest))
        self.assertEqual(sorted(facts(records)["mobile.permission"]), ["better", "right"])


class OutcomeTest(Project):
    def test_the_target_itself(self):
        good = A.apk_bytes(A.SNAGDESK_MANIFEST, None, None)
        for name, data in {"empty": b"", "no zip": b"hello world", "another zip": stored_zip({"a.txt": b"x"}),
                           "empty zip": A.zip_bytes([])}.items():
            with self.subTest(name), self.assertRaises(BlueprintError) as e:
                self.study(self.put("x.apk", data))
            self.assertEqual(e.exception.error, "target-unsupported")
            self.assertIn("mobile lane does not recognise", str(e.exception))
        study, records = self.study(self.put("cut.apk", good[:-30]))
        self.assertEqual((records, study["coverage"]["skipped"]), ([], {"malformed": 1}))
        self.assertEqual(len(study["coverage"]["notes"]), 1)  # not also that the reading stopped

    def test_archives_in_a_folder(self):
        good = A.apk_bytes(A.SNAGDESK_MANIFEST, None, None)
        for name, data in {"empty.apk": b"", "text.ipa": b"hello", "other.aab": stored_zip({"a.txt": b"x"}),
                           "cut.apks": good[:-30], "good.apk": good, "ignored.zip": good}.items():
            self.put("f/" + name, data)
        study, records = self.study(self.tmp / "in" / "f")
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 1, "unsupported": 3})
        self.assertEqual({r["source"]["path"] for r in records}, {f"good.apk!/{AXML}"})

    def test_apks_inside_an_archive(self):
        path = A.make_xapk(self.tmp / "a.xapk", {"empty.apk": b"", "text.apk": b"hello",
                                                 "other.apk": stored_zip({"a.txt": b"x"}), "good.apk": apk()})
        records, coverage, _ = run_lane(path)
        self.assertEqual(coverage["skipped"], {"unsupported": 3})
        self.assertTrue(records)
        _, coverage, _ = run_lane(path, memberBytes=100)
        self.assertEqual(coverage["skipped"]["too-large"], 2)
        self.assertTrue(any("not read (too-large)" in n for n in coverage["notes"]))

    def test_every_unreadable_member_is_reported(self):
        makers = {A.make_zip_slip: {"unsafe-path": 4}, A.make_absolute_path_zip: {"unsafe-path": 4},
                  A.make_nul_name_zip: {"unsafe-path": 1}, A.make_symlink_zip: {"symlink": 2},
                  A.make_encrypted_member_zip: {"encrypted": 1}, A.make_duplicate_names_zip: {"malformed": 1},
                  A.make_zip_bomb: {"ratio": 1}}
        layout = A.zip_bytes([A.ZipEntry(AXML, A.make_axml(A.SNAGDESK_MANIFEST))])
        for make, want in makers.items():
            with self.subTest(make.__name__):
                path = make(self.tmp / "h.apk")
                with mock.patch.object(mobile, "_layout", return_value="apk"):
                    records, coverage, _ = run_lane(path)
                self.assertEqual((records, coverage["skipped"]), ([], want))
                nested = A.make_xapk(self.tmp / "h.xapk", {"h.apk": path, "ok.apk": layout})
                with mock.patch.object(mobile, "_layout", side_effect=["bundle", "apk", "apk"]):
                    records, coverage, _ = run_lane(nested)
                self.assertEqual(coverage["skipped"], want)
                self.assertTrue(records)

    def test_a_manifest_that_cannot_be_read(self):
        junk = bytes(range(28))
        encrypted = A.zip_bytes([A.ZipEntry(AXML, b"", method=0, flags=1, compressed=junk, usize=16, crc=1)])
        self.assertTrue(mobile.detect(self.put("e.apk", encrypted)))
        self.assertEqual(self.lane(encrypted)[1]["skipped"], {"encrypted": 1})
        good = A.make_axml(A.SNAGDESK_MANIFEST)
        for data in (b"", b"<manifest/>", good[:-9], A.make_axml([(0, "other", {})])):
            records, coverage = self.lane(stored_zip({AXML: data, DEX: A.make_dex(["/api/x"], [])}))
            self.assertEqual((list(facts(records)), coverage["skipped"]), (["mobile.endpoint"], {"malformed": 1}))
            self.assertEqual(len(coverage["notes"]), 1)

    def test_detect(self):
        self.assertTrue(mobile.detect(self.tmp))
        for name, data in {"a": apk(), "b": A.ipa_bytes(A.IPA_INFO), "c": A.xapk_bytes({"x.APK": apk()}),
                           "d": A.aab_bytes(A.SNAGDESK_MANIFEST, None, None)}.items():
            self.assertTrue(mobile.detect(self.put(name, data)))
        for name in ("Payload/Info.plist", "Payload/a.app/x/Info.plist", "x/a.app/Info.plist", "Payload/a/Info.plist",
                     "Payload/a.app/Info.plist/x",
                     "x/AndroidManifest.xml"):
            self.assertFalse(mobile.detect(self.put("z", stored_zip({name: b"x"}))), name)

    def test_damaged_property_lists(self):
        binary = plistlib.dumps(A.IPA_INFO, fmt=plistlib.FMT_BINARY)
        head, tail = b"<?xml version='1.0'?><plist><dict><key>a</key>", b"</dict></plist>"
        cases = {"empty": (b"", "malformed"), "cut": (binary[:-5], "malformed"), "array": (plistlib.dumps([]), "malformed"),
                 "cut xml": (plistlib.dumps(A.IPA_INFO)[:-20], "malformed"), "short": (b"bplist00", "malformed"),
                 "entity": (b'<!DOCTYPE p [<!ENTITY a "b">]>' + plistlib.dumps({"x": 1}), "malformed"),
                 "integer": (head + b"<integer>" + b"9" * 2000 + b"</integer>" + tail, "malformed"),
                 "split integer": (head + b"<integer>" + b"9<!-- -->" * 200 + b"</integer>" + tail, "malformed"),
                 "open integer": (head + b"<integer>" + b"9" * 2000, "malformed"),
                 "binary": (b"\0\1\2" * 30, "binary"), "utf-16": ("<plist/>".encode("utf-16"), "binary")}
        for name, (data, reason) in cases.items():
            with self.subTest(name):
                records, coverage = self.ios(files={"Info.plist": data})
                self.assertEqual(coverage["skipped"], {reason: 1})
                self.assertIn("mobile.framework", facts(records))
        for data in (b"", b"no plist", b"<?xml version='1.0'?><plist>", b"</plist><?xml ", b"<?xml ?><p></plist>"):
            records, coverage = self.ios(files={"embedded.mobileprovision": data})
            self.assertEqual(coverage["skipped"], {"malformed": 1})
        _, coverage = self.ios(files={"embedded.mobileprovision": b"<?xml \0</plist>"})
        self.assertEqual(coverage["skipped"], {"binary": 1})

    def test_a_plist_over_the_text_limit(self):
        records, coverage = self.ios(files={"Info.plist": plistlib.dumps({"a": "x" * 3000})}, textBytes=2500)
        self.assertEqual(coverage["skipped"], {"too-large": 1})

    def test_binary_plists_whose_objects_overlap_or_repeat(self):
        budget = safety.Budget({"timeLimit": 20})
        self.assertEqual(mobile._binary_plist(bplist([b"\xd1\1\2", b"\x51a", b"\x51b"]), budget), {"a": "b"})
        long = b"\x5f\x11\x01\x00" + b"x" * 256
        self.assertEqual(mobile._binary_plist(bplist([long]), budget), "x" * 256)
        self.assertEqual(mobile._binary_plist(bplist([b"\xa1\1", b"\x61\0a"]), budget), ["a"])
        for n in (1, 8):
            data = bplist([b"\xa1" + (1).to_bytes(n, "big"), b"\x51a"], offset_size=n, ref_size=n)
            self.assertEqual(mobile._binary_plist(data, budget), ["a"])
        bad = {"offsets that repeat": bplist([long], offsets=[8] * 40), "past the table": bplist([b"\x5f\x11\xff\xff"]),
               "count": bplist([b"\x08"], count=9), "top": bplist([b"\x08"], top=1), "none": bplist([b"\x08"], count=0),
               "offset size": bplist([b"\x08"], offset_size=9), "ref size": bplist([b"\x08"], ref_size=0),
               "past the file": bplist([b"\x08"], offsets=[9999]),
               "a count without end": bplist([b"\x08"], count=1 << 40), "in the table": bplist([b"\x08"], offsets=[9]),
               "a huge int": bplist([b"\x1f" + b"a" * 9]), "refs past the table": bplist([b"\xa9\0"]),
               "a size past the table": bplist([b"\x5f"]),
               "a wide string over another object": bplist([b"\x64\0a\0a\x51a\0a"], offsets=[8, 13]),
               "a long string over another object": bplist([b"\x5f\x10\x10" + b"Q" * 16], offsets=[8, 20])}
        for name, data in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                mobile._binary_plist(data, budget)
        loop = bplist([b"\xd1\1\0", b"\x51a"])  # a dictionary that holds itself
        domains = {"ok.test": {}, "a b": {}}
        _, coverage = self.ios({"NSAppTransportSecurity": {"NSExceptionDomains": domains}})
        self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["url"].format(1)])
        self.assertEqual(self.ios(files={"Info.plist": loop})[1]["skipped"], {})
        chain = [b"\xa1" + (i + 1).to_bytes(4, "big") for i in range(100000)] + [b"\x08"]
        _, coverage = self.ios(files={"Info.plist": bplist(chain, offset_size=4, ref_size=4)})
        self.assertEqual(coverage["skipped"], {"depth": 1})

    def test_missing_bundle_id(self):
        _, coverage = self.ios({"CFBundleVersion": "1"})
        self.assertEqual(coverage["missing"], ["CFBundleIdentifier in the Info.plist"])


# ------------------------------------------------------------------------------------------------ secrets and paths

SECRETS = dict(FT.SECRETS)
if "url-password" in safety.SECRET_PATTERNS:
    SECRETS["url-password"] = "https://user:" + "planted-url-pw@h.test"  # scan-private: allow
ONE_LINE = {k: v.replace("\n", " ") for k, v in SECRETS.items()}
PIECES = [FT.TOKEN, "FIXTURE-NOT-A-KEY", "FIXTURE0000000AB", "FixtureNotARealKey", "fixturesignature0000",
          "live_FIXTURE", "planted-url-pw", "0000000000-FIXTURE", "p_FIXTURE0"] + SECRETS["jwt"].split(".")


class LeakTest(Project):
    def assertClean(self, text):
        for piece in PIECES:
            self.assertNotIn(piece, text)

    def test_the_search_finds_a_leak(self):
        self.assertEqual(set(SECRETS), set(safety.SECRET_PATTERNS))
        for value in SECRETS.values():
            self.assertTrue(any(p in value for p in PIECES))
            self.assertTrue(safety.scrub(value)[1])

    def test_every_pattern_in_every_name_of_a_manifest(self):
        for pattern, secret in ONE_LINE.items():
            for form in ("{}", "x-{}", "x.{}", "{} x", ".{}"):
                s = form.format(secret)
                with self.subTest(pattern=pattern, form=form):
                    view = [(4, "action", {"android:name": "android.intent.action.VIEW"}),
                            (4, "category", {"android:name": "android.intent.category.BROWSABLE"})]
                    manifest = [(0, "manifest", {"package": "ok.app", "android:versionName": s}),
                                (1, "uses-sdk", {"android:minSdkVersion": s}),
                                (1, "uses-permission", {"android:name": s}), (1, "uses-permission", {"android:name": "ok"}),
                                (1, "application", {"android:networkSecurityConfig": s}),
                                (2, "activity", {"android:name": s}), (3, "intent-filter", {})] + view + [
                                    (4, "data", {"android:scheme": "ok"}), (2, "service", {"android:name": s}),
                                    (2, "activity", {"android:name": ".Ok"})]
                    for part in ({"scheme": s}, {"scheme": "https", "host": s}, {"scheme": "https", "host": "h.test", "path": "/" + s},
                                 {"scheme": "https", "host": "h.test", "pathPrefix": s},
                                 {"scheme": "https", "host": "h.test", "pathPattern": "/a/" + s}):
                        manifest += [(3, "intent-filter", {})] + view + [
                            (4, "data", {"android:" + k: v}) for k, v in part.items()]
                    for data in (A.apk_bytes(manifest, None, None), A.aab_bytes(manifest, None, None)):
                        records, coverage = self.lane(data)
                        self.assertClean(json.dumps([records, coverage]))
                        got = facts(records)
                        self.assertEqual((list(got["mobile.permission"]), sorted(got["mobile.screen"]),
                                          list(got["mobile.deeplink"])), (["ok"], ["ok.app.Ok"], ["ok://"]))
                        self.assertIn(mobile.LEFT_OUT["secret"].format(3 if pattern == "url-password" else 8),
                                      coverage["notes"])  # its links are unsound for their user part

    def test_a_secret_split_over_package_and_name(self):
        head, body, sign = SECRETS["jwt"].split(".")
        records, coverage = self.lane(apk([(0, "manifest", {"package": f"{head}.{body}"}), (1, "application", {}),
                                           (2, "activity", {"android:name": "." + sign})]))
        self.assertNotIn(sign, json.dumps(records))
        self.assertNotIn("mobile.screen", facts(records))
        self.assertIn(mobile.LEFT_OUT["secret"].format(1), coverage["notes"])

    def test_dex_names(self):
        for pattern, secret in ONE_LINE.items():
            with self.subTest(pattern):
                strings = [f"https://h.test/{secret}", f"https://{secret}.h.test/", f"/api/{secret}", f"/v1/x?k={secret}",
                           "/api/ok"]
                types = [f"Lio/sentry/{secret}/A;", f"Lio/sentry/{secret};", "Lio/sentry/Ok;"]
                records, coverage = self.lane(apk(strings=strings, types=types))
                self.assertClean(json.dumps([records, coverage]))
                kept = {"/api/ok"}
                if pattern == "url-password":  # these are kept, without the user part
                    kept |= {"https://h.test/https://{id}", "/api/https://h.test", "/v1/x?k=https://h.test"}
                self.assertEqual(facts(records)["mobile.endpoint"], {k: {"from": "dex"} for k in kept})
                self.assertEqual(facts(records)["mobile.sdk"], {"io/sentry": {"classes": 1}})
                self.assertIn(mobile.LEFT_OUT["secret"].format(6 if len(kept) == 1 else 2), coverage["notes"])

    def test_plist_names(self):
        for pattern, secret in ONE_LINE.items():
            with self.subTest(pattern):
                info = {"CFBundleIdentifier": secret, "CFBundleVersion": secret, "UIBackgroundModes": [secret, "ok"],
                        f"NS{secret}UsageDescription": "x", "NSCameraUsageDescription": secret,
                        "CFBundleURLTypes": [{"CFBundleURLSchemes": ["no", secret]}, {"CFBundleURLSchemes": ["ok"]}],
                        "NSAppTransportSecurity": {"NSAllowsArbitraryLoads": secret, "NSExceptionDomains": {
                            secret: {}, "h.test?" + secret: {}, "ok.test": {}}}}
                profile = b"xx" + plistlib.dumps({"Entitlements": {
                    "aps-environment": secret, "com.apple.developer.associated-domains": [
                        "applinks:" + secret, "applinks:ok.test?" + secret, "applinks:ok.test"]}}) + b"yy"
                for info in (plistlib.dumps(info), plistlib.dumps(info, fmt=plistlib.FMT_BINARY)):
                    records, coverage = self.ios(files={"Info.plist": info, "embedded.mobileprovision": profile,
                                                        "main.jsbundle": ""})
                    self.assertClean(json.dumps([records, coverage]))
                    got = facts(records)
                    self.assertEqual(sorted(got["mobile.permission"]), ["NSCameraUsageDescription", "ok"])
                    self.assertEqual(sorted(got["mobile.deeplink"]), ["https://ok.test", "no://", "ok://"])
                    self.assertEqual(list(got["mobile.endpoint"]), ["ok.test"])
                    self.assertIn(mobile.LEFT_OUT["secret"].format(7 if pattern == "url-password" else 8), coverage["notes"])
                    self.assertIn(f"{pattern}@{APP}embedded.mobileprovision", got["secret.embedded"])
                    self.assertEqual(f"{pattern}@{APP}Info.plist" in got["secret.embedded"], info[:1] == b"<")

    def test_member_names(self):
        for pattern, secret in ONE_LINE.items():
            with self.subTest(pattern):
                records, coverage = self.ios(files={
                    f"Frameworks/{secret}.framework/x": b"", f"{secret}.nib": b"", "Frameworks/Ok.framework/x": b"",
                    "main.jsbundle": ""})
                self.assertClean(json.dumps([records, coverage]))
                self.assertEqual(list(facts(records)["mobile.sdk"]), ["Ok"])
                left = 1 if "/" in secret else 2  # a "/" ends the framework's name before it is one
                self.assertIn(mobile.LEFT_OUT["secret"].format(left), coverage["notes"])
        aws = SECRETS["aws-key"]
        records, _ = self.lane(apk(files={f"assets/flutter_assets/{aws}": b"", f"assets/{aws}.jsbundle": 'x="/api/a"'}))
        self.assertClean(json.dumps(records))

    def test_bundles(self):
        for pattern, secret in SECRETS.items():
            with self.subTest(pattern):
                text = (f'a="{secret.splitlines()[0]}/x";b="/api/ok";c="/api/{ONE_LINE[pattern]}/z";\n'
                        f'd="https://{ONE_LINE[pattern]}@h.test/x";\n/*{secret}*/ e="/api/ok2";')
                records, coverage = self.lane(apk(files={BUNDLE: text}))
                self.assertClean(json.dumps([records, coverage]))
                want = {"/api/ok": {"from": "bundle"}, "/api/ok2": {"from": "bundle"}}
                if pattern == "private-key":
                    del want["/api/ok"]  # it stands between a BEGIN and an END line
                if pattern == "url-password":  # these are kept, without the user part
                    want.update({v: {"from": "bundle"} for v in ("https://h.test/x", "/api/https://h.test/z")})
                self.assertEqual(facts(records).get("mobile.endpoint", {}), want)
                if pattern not in ("bearer", "url-password"):  # a space ends the literal: no URL is found there
                    self.assertRegex(" ".join(coverage["notes"]), r"\b[1-4] names that hold a credential-like string")
                self.assertIn(f"{pattern}@{BUNDLE}", facts(records)["secret.embedded"])

    def test_secrets_are_reported_however_the_member_ends(self):
        aws = SECRETS["aws-key"]
        records, coverage = self.ios(files={"Info.plist": f"<plist><{aws}".encode()})
        self.assertEqual(coverage["skipped"], {"malformed": 1})
        self.assertIn(f"aws-key@{APP}Info.plist", facts(records)["secret.embedded"])
        for end, want in ((b"", ("complete", [])), (b"\xff", ("partial", [safety.UTF8_NOTE]))):
            records, _ = self.lane(apk(files={BUNDLE: f'x="{aws}";'.encode() + end}))
            r = by_key(records, "secret.embedded")[f"aws-key@{BUNDLE}"]
            self.assertEqual((r["coverage"], r["limitations"]), want)
        path = self.put("s.apk", apk(files={BUNDLE: f'x="{aws} {aws}";fetch("/api/x")'}))
        with mock.patch.object(jsscan, "analyze", side_effect=safety.Stop("time-limit")):
            records, coverage, stopped = run_lane(path)
        self.assertEqual((stopped, facts(records)["secret.embedded"]), ("time-limit", {f"aws-key@{BUNDLE}": {"count": 2}}))
        self.assertIn(mobile.STOPPED[:60], " ".join(coverage["notes"]))
        self.assertNotIn("mobile.sdk", facts(records))

    def test_no_machine_path_is_stored(self):
        A.make_apk(self.tmp / "a.apk", A.SNAGDESK_MANIFEST, A.SNAGDESK_STRINGS, A.SNAGDESK_TYPES, {
            BUNDLE: A.SAMPLE_BUNDLE + 'r=[{path:"C:/Users/planted/x"},{path:"/Users/planted/dir/x"},{path:"/home"}]'})  # scan-private: allow
        _, records = self.study(self.tmp / "a.apk")
        self.study(A.make_ipa(self.put("f/a.ipa", b""), A.IPA_INFO).parent)
        text = self.stored()
        self.assertEqual(leaks(text, machine_strings(self.tmp, self.root)), [])
        self.assertNotIn("planted", text)
        self.assertIn("/home", facts(records)["web.route"])
        self.assertIn("2 path literals that name a file on a computer", text)
        self.assertTrue(leaks(text + str(self.tmp), machine_strings(self.tmp)))

    def known(self):
        """The folder of this test becomes the temp folder, and one in it the home folder: known folders everywhere,
        whatever this machine's own are (/tmp and /root have one segment and are not used)."""
        home = str(self.tmp / "home folder")
        for patch in (mock.patch.object(tempfile, "tempdir", str(self.tmp)),
                      mock.patch.dict(os.environ, HOME=home, USERPROFILE=home)):
            patch.start()
            self.addCleanup(patch.stop)
        return home

    def test_the_folders_of_this_machine_are_not_stored(self):
        for folder in (self.known(), str(self.tmp), str(self.root), str(self.tmp / "a.apk")):
            for f in (folder, folder.replace("\\", "/")):
                with self.subTest(form=f == folder):
                    manifest = [(0, "manifest", {"package": "ok.app", "android:versionName": f}), (1, "uses-permission", {
                        "android:name": f}), (1, "application", {"android:networkSecurityConfig": f}), (2, "activity", {
                            "android:name": f}), (2, "activity", {"android:name": ".Ok"})] + filters(
                                {"scheme": "ok", "host": "h.test", "path": f}) + filters({"scheme": "fine"})
                    js = json.dumps(f + "/x")
                    A.make_apk(self.tmp / "a.apk", manifest, [f"https://h.test/{f}/x", "/api/ok"], [], {
                        BUNDLE: f"r=[{{path:{js}}}];fetch({js});y='/api/two'", "assets/www/a.js": f"fetch({js});z='/api/three'"})
                    _, records = self.study(self.tmp / "a.apk")
                    self.assertLessEqual({"/api/ok", "/api/two", "/api/three"}, set(facts(records)["mobile.endpoint"]))
                    self.assertIn("ok.app.Ok", facts(records)["mobile.screen"])
                    self.assertIn("fine://", facts(records)["mobile.deeplink"])
                    info = dict(A.IPA_INFO, CFBundleVersion=f, UIBackgroundModes=[f, "ok"], NSAppTransportSecurity={
                        "NSAllowsArbitraryLoads": f, "NSExceptionDomains": {f: {}, "ok.test": {}}})
                    path = self.put("p/a.ipa", stored_zip({APP + "Info.plist": plistlib.dumps(info)}))
                    _, records = self.study(path)
                    self.assertIn("ok", facts(records)["mobile.permission"])
                    text = self.stored()
                    self.assertEqual(leaks(text, machine_strings(self.tmp, self.root)), [])
                    self.assertTrue(leaks(text + f, machine_strings(self.tmp, self.root)))

    def test_a_folder_of_this_machine_is_left_out_and_counted(self):
        self.known()
        folder = str(self.tmp)
        head = [(0, "manifest", {"package": "ok.app", "android:versionName": "1"}), (1, "application", {})]
        for manifest, n in ((head + [(2, "activity", {"android:name": folder})], 0), (head + filters(
                {"scheme": "ok"}, {"host": "h.test"}, {"path": folder}), 1), ([(0, "manifest", {
                    "package": "ok.app", "android:versionName": folder}), head[1]], 0)):
            records, coverage = self.lane(apk(manifest))
            self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["folder"].format(1)])
            want = {("mobile.package", "partial")} | ({("mobile.screen", "partial")} if n else set())
            self.assertEqual({(r["kind"], r["coverage"]) for r in records}, want)
        js = json.dumps(folder)
        for data in (apk(strings=["/api/ok", "https://h.test/planted"], types=[]),
                     apk(files={BUNDLE: 'x="/api/ok";y="https://h.test/planted"'})):
            with mock.patch.object(mobile._Lane, "folder", lambda lane, text: "planted" in text):
                records, coverage = self.lane(data)
            r = by_key(records, "mobile.endpoint")
            self.assertEqual((sorted(r), r["/api/ok"]["limitations"]), (["/api/ok"], [mobile.LOST]))
            self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["folder"].format(1)])
        records, coverage = self.ios({"CFBundleIdentifier": "a.b", "CFBundleVersion": folder, "UIBackgroundModes": [folder]})
        self.assertEqual(facts(records)["mobile.package"]["a.b"]["build"], None)
        self.assertIn(mobile.LEFT_OUT["folder"].format(2), coverage["notes"])
        self.assertEqual(json.dumps(records).count(js[1:-1]), 0)


# ------------------------------------------------------------------------------------------------ hostile input

INTERESTING = [b"\0", b"\xff", b"\xff\xff\xff\xff", b"\0\0\0\0", b"\x7f\xff\xff\xff", b"\x80" * 6, b"\x01\0\0\0", b"\x0a",
               b"<dict>", b"</dict>", b"<integer>", b"\xaf", b"\xd1\0\0", b"\x5f\x13"]


def mutate(rng, data):
    data = bytearray(data)
    for _ in range(rng.randint(1, 5)):
        i = rng.randrange(len(data) + 1)
        j = min(len(data), i + rng.randint(1, 24))
        how = rng.randrange(5)
        if how == 0:
            del data[i:j]
        elif how == 1:
            data[i:i] = rng.choice(INTERESTING)
        elif how == 2:
            piece = rng.choice(INTERESTING)
            data[i:i + len(piece)] = piece
        elif how == 3:
            data[i:i] = data[i:j]
        elif data:
            data[min(i, len(data) - 1)] = rng.randrange(256)
        if rng.random() < 0.02:
            del data[i:]
    return bytes(data)


class FuzzTest(Project):
    def members(self):
        return {
            "axml": (AXML, (GOLDEN / "manifest.axml").read_bytes(), axml.parse),
            "axml8": (AXML, A.make_axml(A.SNAGDESK_MANIFEST, utf8=True), axml.parse),
            "proto": ("base/manifest/AndroidManifest.xml", (GOLDEN / "manifest.proto").read_bytes(), aabproto.parse_xml),
            "dex": (DEX, A.make_dex(A.SNAGDESK_STRINGS, A.SNAGDESK_TYPES), lambda b: (dex.strings(b), dex.types(b))),
            "bplist": (APP + "Info.plist", plistlib.dumps(A.IPA_INFO, fmt=plistlib.FMT_BINARY), None),
            "xml": (APP + "Info.plist", plistlib.dumps(A.IPA_INFO), None),
            "profile": (APP + "embedded.mobileprovision", A._mobileprovision(), None),
        }

    def test_1000_mutations_of_each_format(self):
        base = {AXML: A.make_axml(A.SNAGDESK_MANIFEST)}
        info = {APP + "Info.plist": plistlib.dumps(A.IPA_INFO)}
        for name, (member, good, parse) in self.members().items():
            rng = random.Random("w2-m" + name)
            refused = 0
            for n in range(1000):
                data = mutate(rng, good)
                with self.subTest(format=name, n=n):
                    if parse is not None:
                        try:
                            parse(data)
                        except safety.PARSE_ERRORS:
                            refused += 1
                        if n % 4:
                            continue
                    around = info if member.startswith("Payload") else base if member == DEX else {}
                    run_lane(self.put("m.apk", stored_zip({**around, member: data})))
            if parse is not None:
                self.assertTrue(50 < refused < 1000, f"{name}: {refused}")

    def test_mutated_archives_are_written(self):
        archives = [apk(strings=A.SNAGDESK_STRINGS, types=A.SNAGDESK_TYPES, files={BUNDLE: A.SAMPLE_BUNDLE}),
                    A.ipa_bytes(A.IPA_INFO), A.xapk_bytes({"a.apk": apk()})]
        for k, good in enumerate(archives):
            rng = random.Random(k)
            for n in range(150):
                path = self.put("m.apk", mutate(rng, good))
                run_lane(path)
                if n < 10 and mobile.detect(path):
                    study, _ = self.study(path)
                    self.assertEqual(evidence.load_info(self.root, study["id"])[1], 0)


WRONG = [None, True, 0, -1, 1 << 70, 1.5, float("nan"), "", "x", "://", [], [1], [[{}]], {}, {"a": {"b": [1]}}, b"x",
         plistlib.UID(3), "a" * 3000]


def every_place(doc, path=()):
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


class WrongTypeSweepTest(Project):
    def test_every_field_of_the_plists_with_every_type(self):
        profile = {"Entitlements": {"aps-environment": "x", "com.apple.developer.associated-domains": ["applinks:a.test"]}}
        info = dict(A.IPA_INFO)
        seen, count = set(), 0
        for name, doc in (("Info.plist", info), ("embedded.mobileprovision", profile)):
            for place in every_place(doc):
                seen.update(k for k in place if isinstance(k, str))
                for wrong in WRONG:
                    if wrong is None:  # a property list has no null: the field is absent
                        if not place or not isinstance(place[-1], str):
                            continue
                        parent = doc
                        for k in place[:-1]:
                            parent = parent[k]
                        changed = with_value(doc, place[:-1], {k: v for k, v in parent.items() if k != place[-1]})
                    else:
                        changed = with_value(doc, place, wrong)
                    if name != "Info.plist" and ("UID" in repr(changed) or repr(1 << 70) in repr(changed)):
                        continue  # not expressible in XML
                    fmt = plistlib.FMT_BINARY if name == "Info.plist" else plistlib.FMT_XML
                    try:
                        data = plistlib.dumps(changed, fmt=fmt)
                    except OverflowError:
                        continue
                    with self.subTest(file=name, place=place, wrong=str(wrong)[:10]):
                        _, coverage, _ = run_lane(self.put("w.ipa", stored_zip({
                            APP + "Info.plist": plistlib.dumps(info), APP + name: data})))
                        self.assertNotIn("a value the record rules refuse", " ".join(coverage["notes"]))
                    count += 1
        source = OWN_SOURCES[0].read_text(encoding="utf-8")
        read = set(re.findall(r'\.get\("([A-Za-z.-]+)"', source))
        self.assertGreater(len(read), 10)
        self.assertEqual(read - seen, {"public", "www", "capacitor.config.json"})  # these are names of members
        self.assertGreater(count, 300)

    def test_a_bundle_id_is_text(self):
        for value in (True, 5, 1.5, ["a"], {"a": 1}):
            records, coverage = self.ios(dict(A.IPA_INFO, CFBundleIdentifier=value))
            self.assertNotIn("mobile.package", facts(records))
            self.assertEqual((coverage["notes"], coverage["missing"]), (
                [mobile.LEFT_OUT["type"].format(1)], ["CFBundleIdentifier in the Info.plist"]))
            self.assertEqual({r["coverage"] for r in records if r["source"]["path"] == APP + "Info.plist"}, {"partial"})

    def test_ios_values_are_text_or_null(self):
        for given, want in ((7, "7"), (1.5, "1.5"), (True, "true"), ("", None), ([1], None), (1 << 63, str(1 << 63))):
            records, _ = self.ios(dict(A.IPA_INFO, CFBundleVersion=given))
            self.assertEqual(facts(records)["mobile.package"]["com.example.snag"]["build"], want)

    def test_older_commands_are_as_on_a_clean_project(self):
        launcher = isolated_launcher(LANE_FILES)
        rng = random.Random(5)
        for i in range(8):
            self.put(f"h/{i}.apk", mutate(rng, apk(strings=A.SNAGDESK_STRINGS, types=A.SNAGDESK_TYPES)))
        hostile = self.put("h/a.ipa", A.ipa_bytes(A.IPA_INFO)).parent
        results = []
        for name, studied in (("clean", False), ("dirty", True)):
            root = self.project(name)
            run = lambda *args, root=root: S.run_script(launcher, list(args) + ["--root", str(root)], root,
                                                        env=S.tool_env())
            run("render")
            if studied:
                done = run("study", "mobile", str(hostile), "--authorization", "I wrote this app myself")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue((root / ".blueprint/studies/S-h/study.json").is_file())
                self.assertNotIn(str(self.tmp), self.stored(root))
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

    def test_cli_needs_a_statement_and_a_mobile_target(self):
        launcher = isolated_launcher(LANE_FILES)

        def run(*args):
            return S.run_script(launcher, list(args) + ["--json", "--root", str(self.root)], self.root,
                                env=S.tool_env())
        good = self.put("a.apk", apk())
        done = run("study", "mobile", str(good))
        self.assertEqual((done.returncode, json.loads(done.stdout)["error"]["code"]), (3, "not-authorized"))
        done = run("study", "mobile", str(self.put("a.txt", b"x")), "--own")
        self.assertEqual((done.returncode, json.loads(done.stdout)["error"]["code"]), (1, "target-unsupported"))
        self.assertIn(mobile.FORMATS, json.loads(done.stdout)["error"]["message"])
        done = run("study", "mobile", str(good), "--own")
        self.assertEqual(done.returncode, 0, done.stdout)


class LimitsTest(Project):
    LIMIT, SLACK = 2, 8  # seconds: the time limit, and what a loaded machine may add

    def bounded(self, data):
        started = time.monotonic()
        result = run_lane(self.put("t.apk", data), timeLimit=self.LIMIT)
        self.assertLess(time.monotonic() - started, self.LIMIT + self.SLACK)
        return result

    def big(self, member, data):
        return stored_zip({AXML: A.make_axml(A.SNAGDESK_MANIFEST), member: data})

    def test_texts_that_are_slow_to_scrub(self):
        n = 16 * safety.MIB
        for piece in (".eyJ", "AKIA", "-----BEGIN PRIVATE KEY-----\n", "eyJ" + "a" * 26 + ".eyJ" + "b" * 40 + " "):  # scan-private: allow
            _, coverage, stopped = self.bounded(self.big(BUNDLE, (piece * (n // len(piece))).encode()))
            self.assertEqual((coverage["skipped"], stopped), ({"limit": 1}, None))
            self.assertEqual(coverage["notes"], ["a JavaScript bundle was not read: it holds too many beginnings of "
                                                 "credentials; secrets, endpoints and routes in it are not reported"])
        _, coverage, _ = self.bounded(self.big(BUNDLE, b"a" * (n // 2) + b".eyJ" + b"a" * 9))
        self.assertEqual(coverage["skipped"], {"limit": 1})
        _, coverage, _ = self.bounded(self.big(BUNDLE, b"a.eyJ" + b"a" * (n // 2)))
        self.assertEqual(coverage["skipped"], {"limit": 1})
        records, coverage, _ = self.bounded(self.big(BUNDLE, b'x="' + FT.SECRETS["jwt"].encode() * 3 + b'"'))
        self.assertEqual(coverage["skipped"], {})
        self.assertIn("secret.embedded", facts(records))

    def test_a_bundle_that_is_too_large_has_too_many_lines_or_endpoints(self):
        def note(why):
            return mobile.UNREAD.format("a JavaScript bundle", why, mobile.JS_LOSS)
        text = b'x="/api/a";' + b"a" * (mobile.BUNDLE_MAX - 11)
        records, coverage, _ = run_lane(self.put("a.apk", self.big(BUNDLE, text)))
        self.assertIn("/api/a", facts(records)["mobile.endpoint"])
        self.assertEqual(coverage["skipped"], {})
        records, coverage, _ = run_lane(self.put("a.apk", self.big(BUNDLE, text + b"a")))
        self.assertEqual((coverage["skipped"], coverage["notes"]),
                         ({"too-large": 1}, [note("it is larger than 16,777,216 bytes")]))
        for lines, skipped in ((mobile.LINES_MAX, {}), (mobile.LINES_MAX + 1, {"limit": 1})):
            _, coverage, _ = run_lane(self.put("a.apk", self.big(BUNDLE, b"\n" * (lines - 1))))
            self.assertEqual(coverage["skipped"], skipped)
        self.assertEqual(coverage["notes"], [note("it has more than 1,000,000 lines")])
        with mock.patch.object(mobile, "BUNDLE_ENDPOINTS_MAX", 5):
            for n, notes in ((5, 0), (6, 1)):
                text = ";".join(f'"/api/{i}";"/api/{i}"' for i in range(n)) + ';"/api/0"'
                records, coverage, _ = run_lane(self.put("a.apk", self.big(BUNDLE, text.encode())))
                got = by_key(records, "mobile.endpoint")
                self.assertEqual((sorted(got), len(coverage["notes"])), ([f"/api/{i}" for i in range(5)], notes))
                self.assertEqual({r["coverage"] for r in got.values()}, {"partial" if notes else "complete"})

    def test_bundles_full_of_matches(self):
        n = 10 * safety.MIB
        for piece in ('path:"/a%d",', '"/api/a%d",', '"/api/a",', "`https://${a"):
            text = "".join(piece % i for i in range(n // 13)) if "%" in piece else piece * (n // len(piece))
            self.assertEqual(self.bounded(self.big(BUNDLE, text.encode()))[2], "time-limit")

    def test_a_dex_whose_ids_share_one_string(self):
        long = b"\1https://" + b"a" * (20 * safety.MIB) + b"\0"
        _, coverage, stopped = self.bounded(self.big(DEX, raw_dex([long], [0] * 300_000, offsets=[0] * 300_000)))
        self.assertEqual((coverage["notes"], stopped), ([mobile.LEFT_OUT["long"].format(1)], None))

    def test_the_clock_is_looked_at_inside_every_member(self):
        els = [(0, "manifest", {"package": "a.b"})] + [(1, "x", {})] * 3000
        info = {"NSExceptionDomains": {f"h{i}.test": {} for i in range(3000)}}
        big = plistlib.dumps({f"k{i}": f"v{i}" for i in range(3000)}, fmt=plistlib.FMT_BINARY)
        ticks = [0]

        class Clock:
            def check_time(self):
                ticks[0] += 1
        readers = {"axml": lambda c: axml.read(A.make_axml(els), c), "attributes": lambda c: axml.read(document(
            pool(), element(attrs=[(axml._NONE, 1, 1, 8, 0, 3, 1)] * 3000), END), c),
            "proto": lambda c: aabproto.read(A.make_proto_manifest(els), c),
            "strings": lambda c: list(dex.Reader(raw_dex([b"\1a\0"], offsets=[0] * 3000), c).strings()),
            "types": lambda c: list(dex.Reader(raw_dex([b"\1a\0"], [0] * 3000), c).types()),
            "bplist": lambda c: mobile._binary_plist(big, c)}
        for name, read in readers.items():
            ticks[0] = 0
            self.assertEqual(repr(read(Clock())), repr(read(None)) if name != "bplist" else repr(read(Clock())))
            self.assertGreater(ticks[0], 1, name)
        for data in (apk(els), self.ipa_with(info)):
            path = self.put("c.apk", data)
            now = [0.0]

            def clock():
                now[0] += 1
                return now[0]
            self.assertIsNone(run_lane(path, clock=clock, timeLimit=10 ** 6)[2])
            self.assertEqual(run_lane(path, clock=clock, timeLimit=9)[2], "time-limit")

    def test_long_loops_stop(self):
        em = mock.Mock()
        em.budget.check_time.side_effect = safety.Stop("time-limit")
        lane = mobile._Lane(mock.Mock(), em)
        for call in (lambda: mobile._Member(lane, "a", None).emit("mobile.screen", "a", "a"),
                     lambda: lane.clean([(0, "manifest", {})]), lambda: lane.crowded("a.eyJa"),
                     lambda: lane.ios(None, ["x"], ""),
                     lambda: lane.bundle_endpoints('"/api/x"', mobile._Member(lane, "a", None))):
            with self.assertRaises(safety.Stop):
                call()

    def test_lists_of_one_shared_object(self):
        def shared(n, scheme, types=1):
            refs = b"\xaf\x12" + n.to_bytes(4, "big")
            url_types, kinds = refs + b"\3" * n, b"\xd1\4\5"
            return bplist([b"\xd1\1\2", b"\x5f\x10\x10CFBundleURLTypes", url_types, kinds,
                           b"\x5f\x10\x12CFBundleURLSchemes", refs + b"\6" * n, scheme], offset_size=4)
        for scheme, want in ((b"\x50", {}), (b"\x52ok", {"ok://"}), (b"\x09", {}), (b"\x5f\x11\x0f\xff" + b"a" * 4095, {})):
            started = time.monotonic()
            records, coverage, stopped = run_lane(self.put("p.ipa", stored_zip({APP + "Info.plist": shared(20_000, scheme)})),
                                                  timeLimit=5)
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsNone(stopped)
            self.assertEqual(set(facts(records).get("mobile.deeplink", {})), set(want))
            self.assertEqual(len(coverage["notes"]), 0 if want else 1)

    def test_a_manifest_of_one_long_shared_name(self):
        rows = [(1, i + 2, 0, 8, 0, 3, 0) for i in range(12_000)]
        for uri, notes in ((700_000, 1), (axml.NAME_MAX, 0)):  # the second is short enough, and never read
            data = document(wide_pool(["manifest", "u" * uri] + [f"a{i:05d}" for i in range(12_000)]),
                            element(attrs=rows), END)
            path = self.put("m.apk", stored_zip({AXML: data}))
            (_, coverage, _), mib = peak(lambda: run_lane(path))
            self.assertLess(mib, 40)
            self.assertEqual(len(coverage["notes"]), notes)

    def test_a_raised_member_limit_counts(self):
        with mock.patch.dict(safety.LIMITS, memberBytes=100):  # the default; this study was given more
            data = stored_zip({AXML: A.make_axml(A.SNAGDESK_MANIFEST), BUNDLE: "x" * 200, "assets/b.jsbundle": "x" * 9001})
            _, coverage, _ = run_lane(self.put("a.apk", data), memberBytes=9000)
        self.assertEqual(coverage["skipped"], {"too-large": 1})

    def test_only_a_large_bundle_gets_its_note(self):
        dexes = A.make_dex(["/api/x" + "a" * 3000], [])
        for entry, limits, reason in ((A.ZipEntry(DEX, dexes, method=0), {"memberBytes": 2500}, "too-large"),
                                      (A.ZipEntry(BUNDLE, b"", method=0, compressed=b"x", usize=1, crc=1), {},
                                       "malformed")):
            _, coverage = self.lane(A.zip_bytes([A.ZipEntry(AXML, A.make_axml([(0, "manifest", {"package": "a.b"})]),
                                                            method=0), entry]), **limits)
            self.assertEqual(coverage["skipped"], {reason: 1})
            self.assertNotIn(mobile.JS_LOSS, " ".join(coverage["notes"]))

    def test_the_caps_at_their_boundary(self):
        lane = mobile._Lane(mock.Mock(), mock.Mock())
        with mock.patch.object(mobile, "HINTS_MAX", 3), mock.patch.object(mobile, "TOKENS_MAX", 100):
            self.assertEqual([lane.crowded("AKIA" * n) for n in (3, 4)], [False, True])
            self.assertEqual([lane.crowded("a" * n + ".eyJ") for n in (100, 101)], [False, True])
        for schemes, hosts, want in ((100, 100, 10_000), (73, 137, None)):  # 10,000 and 10,001 links
            datas = [{"scheme": f"s{i}"} for i in range(schemes)] + [{"host": f"h{i}"} for i in range(hosts)]
            records, coverage, _ = run_lane(self.put("a.apk", apk(HEAD + filters(*datas))), evidencePerKind=30_000)
            self.assertEqual(facts(records).get("mobile.deeplink") and len(facts(records)["mobile.deeplink"]), want)
            self.assertEqual(coverage["notes"], [] if want else [mobile.LEFT_OUT["links"].format(1)])
        five = [{"scheme": f"s{i}"} for i in range(5)]
        for most, want in ((10, 10), (9, 5)):
            with mock.patch.object(mobile, "LINKS_MAX", most):
                manifest = HEAD + filters(*five) + filters(*[{"scheme": f"t{i}"} for i in range(5)])
                records, _ = self.lane(apk(manifest))
            self.assertEqual(len(facts(records)["mobile.deeplink"]), want)
        for n, want in ((mobile.VALUE_MAX, []), (mobile.VALUE_MAX + 1, [mobile.LEFT_OUT["long"].format(3)])):
            value = "a" * n
            manifest = [(0, "manifest", {"package": "a.b", "android:versionName": value}), (1, "uses-permission", {
                "android:name": value})] + HEAD[1:] + filters({"scheme": "a", "host": value})
            self.assertEqual(self.lane(apk(manifest))[1]["notes"], want)
            profile = plistlib.dumps({"Entitlements": {"aps-environment": value}})
            info = dict(A.IPA_INFO, CFBundleVersion=value, UIBackgroundModes=[value])
            self.assertEqual(self.ios(info, {"embedded.mobileprovision": profile})[1]["notes"], want)
        for n, fine in ((991, True), (992, False)):  # with its tag, 1,000 and 1,001 characters
            text = "<plist><integer>" + "0" * n + "</integer></plist>"
            if fine:
                self.assertEqual(mobile._xml_plist(text), 0)
            else:
                with self.assertRaises(ValueError):
                    mobile._xml_plist(text)
        rows, two = [(axml._NONE, 1, 1, 8, 0, 3, 1)] * 3, document(pool(), element(), element(), END, END)
        flat = document(pool(), element(attrs=rows), END)
        proto = A.make_proto_manifest([(d, "a", {}) for d in range(3)])
        fields = aabproto._Reader(proto, None, None)
        fields.node(0, len(proto), 0)
        some = raw_dex([b"\1a\0"], offsets=[0] * 3)
        for module, cap, n, read in (
                (axml, "ELEMENTS_MAX", 2, lambda: axml.read(two)[1]), (axml, "ATTRIBUTES_MAX", 3, lambda: axml.read(
                    document(pool(), element(), element(attrs=rows), END, END))[1]),
                (axml, "KEY_TEXT_MAX", 3, lambda: axml.read(flat)[1]),
                (aabproto, "ELEMENTS_MAX", 3, lambda: aabproto.read(proto)[1]),
                (aabproto, "DEPTH_MAX", 3, lambda: aabproto.read(proto)[1]),
                (aabproto, "FIELDS_MAX", fields.visited, lambda: aabproto.read(proto)[1]),
                (dex, "IDS_MAX", 3, lambda: dex.Reader(some, None).limitations)):
            for most, notes in ((n, 0), (n - 1, 1)):
                with self.subTest(module=module.__name__, cap=cap, most=most), mock.patch.object(module, cap, most):
                    self.assertEqual(len(read()), notes)

    def test_every_list_of_a_plist_looks_at_the_clock(self):
        class Clock:
            limits = safety.LIMITS

            def check_time(self):
                raise safety.Stop("time-limit")
        lane = mobile._Lane(mock.Mock(), mock.Mock(budget=Clock()))
        for value in ([1], {"a": 1}):
            with self.assertRaises(safety.Stop):
                list(lane.items(value, set()))
        lane, one, entry = mobile._Lane(mock.Mock(), mock.Mock()), ["a"], "x" * 9
        seen = set()
        self.assertEqual([list(lane.items(one, seen)) for _ in range(3)], [["a"], [], []])
        self.assertEqual(list(lane.items([entry] * 9 + ["b"], set(), 2)), [entry, "b"])
        self.assertEqual((list(lane.items(None, seen)), lane.left["list"]), ([], 0))
        with mock.patch.object(mobile, "LINES_MAX", 3):  # for JavaScript only
            xml = plistlib.dumps(A.IPA_INFO)
            self.assertGreater(xml.count(b"\n"), 3)
            self.assertIn("mobile.package", facts(self.ios(files={"Info.plist": xml})[0]))
        for n, notes in ((mobile.FILTER_LINKS_MAX, []), (mobile.FILTER_LINKS_MAX + 1, [mobile.LEFT_OUT["list"].format(1)])):
            for info in ([{"CFBundleURLSchemes": [f"s{i}" for i in range(n)]}],
                         [{"CFBundleURLSchemes": [f"s{i}"]} for i in range(n)]):
                records, coverage = self.ios({"CFBundleIdentifier": "a.b", "CFBundleURLTypes": info},
                                             evidencePerKind=30_000)
                got = by_key(records, "mobile.deeplink")
                self.assertEqual((len(got) - 1, coverage["notes"]), (mobile.FILTER_LINKS_MAX, notes))
                self.assertEqual(got["s1://"]["coverage"], "partial" if notes else "complete")

    def test_long_plist_values(self):
        long = "a" * (mobile.VALUE_MAX + 1)
        records, coverage = self.ios(dict(A.IPA_INFO, CFBundleVersion=long, UIBackgroundModes=[long, long[1:]]))
        self.assertEqual(coverage["notes"], [mobile.LEFT_OUT["long"].format(2)])
        self.assertIsNone(facts(records)["mobile.package"]["com.example.snag"]["build"])

    def ipa_with(self, ats):
        return A.ipa_bytes(dict(A.IPA_INFO, NSAppTransportSecurity=ats))

    def test_values_that_are_cheap_to_write_and_dear_to_store(self):
        long = "a" * 1_000_000
        manifest = [(0, "manifest", {"package": "a.b"})] + [(1, "uses-permission", {"android:name": long})] * 20000
        records, coverage, stopped = self.bounded(stored_zip({AXML: A.make_axml(manifest)}))
        self.assertEqual((stopped, coverage["notes"]), (None, [mobile.LEFT_OUT["long"].format(20000)]))

    def test_stopping_is_said(self):
        _, coverage, stopped = run_lane(self.put("a.apk", apk()), totalBytes=10)
        self.assertEqual(stopped, "byte-limit")
        self.assertTrue(any(n.startswith("the reading stopped inside an archive") for n in coverage["notes"]))


# every regex of this workstream's files: pattern -> (how the code uses it, prefix, filler, terminator)
REGEX_CASES = {
    r"[\w-]+": ("finditer", "a", "a", "."),
    r"[@?](?:0x[0-9a-f]{8}|[A-Za-z][\w.:+*-]{0,200}/[\w.$-]{1,200})": ("fullmatch", "@", "a", "/"),
    r"[A-Za-z][A-Za-z0-9+._-]{0,254}|\$?\{[\w.-]{1,64}\}": ("fullmatch", "a", "a", "/"),
    r"(?:\[[0-9A-Fa-f:.]{2,64}\]|[^:\[\]]+)(?::(?:([0-9]{1,5})|\$?\{[\w.-]{1,64}\}))?": ("fullmatch", "a", "a", ":"),
    r"[^/]@": ("search", "a", "a", "/"),
    r"//[^/]*@": ("search", "//", "a", "/"),
}


class RegexTest(unittest.TestCase):
    def test_every_regex_is_in_the_table(self):
        found = {v.pattern for m in (mobile, axml, aabproto, dex) for v in vars(m).values() if isinstance(v, re.Pattern)}
        self.assertEqual(found, set(REGEX_CASES))
        for path in OWN_SOURCES:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(len(re.findall(r"\bre\.\w+\(", text)), len(re.findall(r"(?m)^_[A-Z_]+ = re\.compile\(", text)))

    def test_worst_cases(self):
        n = 5 * safety.MIB
        for pattern, (use, prefix, filler, term) in REGEX_CASES.items():
            rx = re.compile(pattern)
            b = (prefix + filler * n)[:n]
            for text in ((prefix * n)[:n], b, b[:-1] + term):
                started = time.monotonic()
                if use == "finditer":
                    for _ in rx.finditer(text):
                        pass
                else:
                    getattr(rx, use)(text)
                self.assertLess(time.monotonic() - started, 10, pattern)


class DeterminismTest(Project):
    def test_two_runs_give_the_same_bytes(self):
        files = {"x.apk": apk(strings=A.SNAGDESK_STRINGS, types=A.SNAGDESK_TYPES, files={BUNDLE: A.SAMPLE_BUNDLE}),
                 "b/y.ipa": A.ipa_bytes(A.IPA_INFO), "c.xapk": A.xapk_bytes({"b.apk": apk(), "a.apk": apk()})}
        out = []
        for name, order in (("one", list(files)), ("two", list(reversed(files)))):
            for rel in order:
                self.put(f"{name}/t/{rel}", files[rel])
            root = self.project("p" + name)
            self.study(self.tmp / "in" / name / "t", root, "S-same")
            out.append((root / ".blueprint/studies/S-same/evidence.jsonl").read_bytes())
        strip = [re.sub(rb'"at":"[^"]*"', b"", x) for x in out]
        self.assertEqual(strip[0], strip[1])
        self.assertGreater(len(strip[0]), 1000)

    def test_member_order_does_not_matter(self):
        files = {AXML: A.make_axml(A.SNAGDESK_MANIFEST), "lib/a/libflutter.so": b"x", "lib/b/libflutter.so": b"x",
                 "lib/c/libreactnativejni.so": b"y", BUNDLE: A.SAMPLE_BUNDLE.encode()}
        one, _ = self.lane(stored_zip(files))
        two, _ = self.lane(stored_zip(dict(reversed(files.items()))))
        self.assertEqual(one, two)


class SourceTest(unittest.TestCase):
    ALLOWED = {"mobile": {"bp": ["evidence"], "bp.study": ["aabproto", "axml", "dex", "engine", "jsscan", "safety"]},
               "aabproto": {"bp.study": ["safety"]}, "axml": {}, "dex": {}}

    def test_the_modules_never_run_load_or_write_anything(self):
        for path in OWN_SOURCES:
            source = path.read_text(encoding="utf-8")
            for bad in ("subprocess", "ctypes", "importlib", "extractall", "write_", "os.path", "import os", "urlopen",
                        "socket", ".target.path", "pickle"):
                self.assertNotIn(bad, source, f"{path.name}: {bad}")
            self.assertIsNone(re.search(r"(?<![\w.])(exec|eval|open|compile|__import__)\(", source), path.name)
            tree = ast.parse(source, feature_version=(3, 10))
            imports = {n.module: sorted(a.name for a in n.names) for n in ast.walk(tree)
                       if isinstance(n, ast.ImportFrom)}
            self.assertEqual(imports, self.ALLOWED[path.stem])

    def test_the_manifest_rows_come_from_the_engine(self):
        source = OWN_SOURCES[0].read_text(encoding="utf-8")
        self.assertEqual(source.count("engine.manifest_facts("), 1)
        self.assertNotIn('emit("mobile.service"', source)


if __name__ == "__main__":
    unittest.main()
