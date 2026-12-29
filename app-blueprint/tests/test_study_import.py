"""W2-T: tier B capture (study/capture.py) and the tier C importers (study/importers.py), contract 5.8 and 6.10.

Positive cases come from fixtures_text (built by another workstream from the same contract); the rest are hostile
inputs built here. Every secret-looking value is built from pieces."""
import argparse
import ast
import base64
import contextlib
import io
import json
import os
import random
import re
import shutil
import string
import sys
import tempfile
import time
import unittest
from urllib.parse import unquote
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import support as S

import fixtures_text as FT
from bp import evidence
from bp.core import BlueprintError
from bp.study import capture, engine, importers, jsscan, safety, web
from test_study_core import leaks, machine_strings, worst_cases

SOURCES = [S.PACKAGE / "study" / "capture.py", S.PACKAGE / "study" / "importers.py"]
NOTE = FT.REA_NOTE
SHA = FT.REA_SHA

# one value of every pattern of safety.SECRET_PATTERNS, built from pieces
PEM_BODY = ["MIIEplantedKeyBodyLine00" + "A" * 24 + "9z", "Zm9vPlantedKeyTail1"]
HIDDEN = {
    "aws-key": "AKIA" + "PLANTEDKEY012345",
    "google-api-key": "AIza" + "SyPlanted-Google_key0123456789abcde",
    "private-key": "-----BEGIN RSA " + "PRIVATE KEY-----\n" + "\n".join(PEM_BODY) + "\n-----END RSA " + "PRIVATE KEY-----",
    "jwt": "eyJ" + "PlantedHeader0123" + ".eyJ" + "PlantedBody01234" + "." + "PlantedSignature0123",
    "stripe-live": "sk_" + "live_PlantedStripe0123456",
    "slack": "xox" + "b-123456789012-PlantedSlackToken",
    "github-token": "ghp" + "_PlantedGithubToken0123456789abcd",
    "bearer": "Bear" + "er planted.bearer-token_0123456789",
}
EMAIL = "planted.person" + "@" + "mail.example.test"
PASSWORD = "Planted-" + "Passw0rd-zq81"
QUERY = "planted" + "queryvalue" + "77"
HOME = "/ho" + "me/planted" + "user/build/Acme.apk"
WINHOME = "C:" + "\\Users\\Planted Person\\out\\x"


def pieces(value):
    """The parts of a secret a splitter could leave: the runs between '-', '.', '_' and white space."""
    return [p for p in re.split(r"[-.\s_]+", value) if len(p) >= 8 and p.lower() not in ("private",)]


def forbidden():
    out = [EMAIL, PASSWORD, QUERY, "planteduser", "Planted Person"] + PEM_BODY
    for name, value in HIDDEN.items():
        if name != "private-key":
            out.append(value)
            out += [p for p in pieces(value) if "lanted" in p or p.isdigit()]
    return out


def found_in(text, values=None):
    """What of the forbidden values is in text, raw, JSON-escaped, lower-cased or with '-' and '.' changed."""
    values = forbidden() if values is None else values
    low = text.lower()
    slugged = re.sub(r"[^a-z0-9]+", "-", low)
    out = []
    for v in values:
        forms = (v, json.dumps(v)[1:-1], v.lower())
        slug = re.sub(r"[^a-z0-9]+", "-", v.lower()).strip("-")
        if any(f in text or f in low for f in forms) or (len(slug) >= 12 and slug in slugged):
            out.append(v)
    return out


class Project(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bp t é "))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "proj"
        (self.root / ".blueprint").mkdir(parents=True)
        (self.root / ".blueprint" / "blueprint.json").write_text(
            json.dumps({"version": 2, "app": {"name": "T"}, "files": []}), encoding="utf-8")
        self.n = 0

    def put(self, rel, data):
        p = self.tmp / "in" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, (dict, list)):
            data = json.dumps(data)
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p

    def study(self, lane, target, sid=None, **kw):
        self.n += 1
        sid = sid or f"S-t{self.n}"
        if isinstance(lane, str):
            kind, lane = "import", importers.LANES[lane]
        else:
            kind, lane = "capture", capture._LANE
        record = engine.run_study(self.root, kind, target, study_id=sid, own=True, lanes=[lane], **kw)
        return record, evidence.load(self.root, record["id"])

    def cap(self, steps, har=None, **top):
        doc = dict({"format": "app-blueprint-capture/1", "steps": steps}, **top)
        opts = {}
        if har is not None:
            opts["har"] = str(self.put(f"{self.n}/x.har", har))
        return self.study(None, self.put(f"{self.n}/c.json", doc), opts=opts)

    def rea(self, records, unknowns=None, fmt=2):
        doc = {"evidence_format": fmt, "records": records}
        if unknowns is not None:
            doc["unknowns"] = unknowns
        return self.study("rea", self.put(f"{self.n}/b.json", doc))

    def tree(self, lane, files):
        root = self.tmp / "in" / f"d{self.n}"
        root.mkdir(parents=True, exist_ok=True)
        for rel, data in files.items():
            self.put(f"d{self.n}/{rel}", data)
        return self.study(lane, root)

    def stored(self):
        return "\n".join(p.read_text(encoding="utf-8") for p in sorted((self.root / ".blueprint" / "studies").rglob("*"))
                         if p.is_file())


def by_kind(records):
    out = {}
    for r in records:
        out.setdefault(r["kind"], {})[r["key"]] = r
    return out


def rec(n, result=None, links=(), **over):
    r = {"evidence_id": f"ev-{n}", "operation": "list_strings", "subject": {"name": "Acme.apk"},
         "confidence": "observed", "normalized_result": result,
         "evidence_links": links if links is None or isinstance(links, str) else list(links),
         "locations": [{"kind": "file-offset", "offset": n}]}
    r.update(over)
    return r


def request(url, method="GET", **over):
    return dict({"method": method, "url": url, "status": 200}, **over)


def step(n, action="click", **over):
    return dict({"n": n, "action": action}, **over)


# ------------------------------------------------------------------------------------------------ fixtures

class CaptureFixtureTest(Project):
    def test_the_capture_fixture_gives_exactly_its_facts(self):
        path, facts = FT.make_capture(self.tmp / "in" / "c.json")
        study, records = self.study(None, path)
        got = by_kind(records)
        self.assertEqual({k: {key: r["data"] for key, r in v.items()} for k, v in got.items()}, facts["kinds"])
        for r in records:
            self.assertEqual((r["source"]["path"], r["source"]["digest"], r["by"].split("@")[0], r["basis"],
                              r["coverage"]), (".", study["target"]["digest"], "tool:capture", "observed", "complete"))
        self.assertEqual((study["kind"], study["lanes"], study["coverage"]["notes"]), ("capture", ["capture"], []))
        claims = " ".join(r["claim"] for r in records)
        for n, marker in facts["replaced"].items():
            claim = [r["claim"] for r in got["flow.step"].values() if r["key"].startswith(n + " ")][0]
            self.assertIn(marker, claim)
        for value in facts["never_stored"]:
            self.assertNotIn(value, self.stored())
        self.assertNotIn("Lands on the dashboard", claims + self.stored())
        self.assertNotIn("Acme web app", self.stored())

    def test_every_variant(self):
        for variant in FT.VARIANTS["capture"]:
            with self.subTest(variant=variant):
                path, facts = FT.make_variant(self.tmp / "in" / variant / "c.json", "capture", variant)
                expect = facts["expect"]
                if "error" in expect:
                    args = argparse.Namespace(template=False, path=str(path), har=None, id=None, authorization=None,
                                              own=True, json=False, cmd="study capture")
                    with self.assertRaises(BlueprintError) as ctx:
                        capture.command("capture", args, self.root)
                    self.assertEqual((ctx.exception.error, ctx.exception.code), ("bad-capture", 1))
                    continue
                study, records = self.study(None, path)
                got = by_kind(records)
                for kind, keys in facts["kinds"].items():
                    for key, data in keys.items():
                        self.assertEqual(got[kind][key]["data"], data, f"{kind} {key}")
                for reason in study["coverage"]["skipped"]:
                    self.assertIn(reason, expect.get("skip", ["malformed"]))
                if facts.get("coverage") == "partial":
                    self.assertTrue(records)
                    for r in records:
                        self.assertEqual((r["coverage"], safety.UTF8_NOTE in r["limitations"]), ("partial", True),
                                         r["kind"])

    def test_bad_capture_shapes(self):
        for body in (b"", b"[1]", b'{"format": "app-blueprint-capture/1"}', b'{"format": "x", "steps": []}',
                     b"\x00" * 100, b"[" * 100000, b'{"a": 1' + b"0" * 6000):
            with self.subTest(body=body[:30]):
                with self.assertRaises(ValueError):
                    capture._document(body)

    def test_malformed_steps_are_skips_and_next_passes_over_them(self):
        study, records = self.cap([step(1, "observe"), "x", step("2"), step(True), step(-1), step(10 ** 13),
                                   step(3, "teleport"), {"n": 4}, step(5, ["click"]), step(6, "wait"),
                                   step(6, "wait", target="again")])
        got = by_kind(records)["flow.step"]
        self.assertEqual({k: r["data"]["next"] for k, r in got.items()},
                         {"1 observe": 6, "6 wait": None, "6#2 wait again": None})
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 8})
        self.assertIn("8 steps were not understood and were skipped", study["coverage"]["notes"])
        self.assertIn("1 steps repeat the number of an earlier step", study["coverage"]["notes"])

    def test_claims_of_each_action(self):
        _, records = self.cap([step(1, "type", value="hello-there", target="a"), step(2, "select", value=12345),
                               step(3, "submit", target="form"), step(4, "wait"), step(5, "observe", target="t"),
                               step(6, "type", value={"a": 1}), step(7, "click", value=""),
                               step(8, "navigate", url="about:blank")])
        claims = {r["key"].split()[0]: r["claim"] for r in records if r["kind"] == "flow.step"}
        self.assertEqual(claims["1"], "Step 1 of the recorded flow types <typed:11 chars> into a.")
        self.assertEqual(claims["2"], "Step 2 of the recorded flow selects <typed:5 chars>.")
        self.assertEqual(claims["3"], "Step 3 of the recorded flow submits form.")
        self.assertEqual(claims["4"], "Step 4 of the recorded flow waits.")
        self.assertEqual(claims["5"], "Step 5 of the recorded flow observes t.")
        self.assertEqual(claims["6"], "Step 6 of the recorded flow types <typed>.")
        self.assertEqual(claims["7"], "Step 7 of the recorded flow clicks with <typed:0 chars>.")
        last = [r for r in records if r["key"] == "8 navigate"][0]
        self.assertEqual((last["coverage"], last["limitations"]), ("partial", ["url not understood; not stored"]))

    def test_typed_values_are_taken_out_of_every_other_text(self):
        steps = [step(1, "type", target="field 'Name'", value="Zed-Quillfeather"),
                 step(2, "type", target="pin", value=904817),
                 step(3, "click", target="row ZED-QUILLFEATHER", screen="Hi Zed-Quillfeather 904817",
                      requests=[request("https://a.test/u/zed-quillfeather/x/Zed%2DQuillfeather?zed-quillfeather=1&q=1",
                                        requestShape={"Zed-Quillfeather": "string"})])]
        study, records = self.cap(steps)
        self.assertEqual(found_in(self.stored(), ["Zed-Quillfeather", "zed%2dquill", "904817"]), [])
        got = by_kind(records)
        # the two values as they were typed one after the other are found without the space between them, as one
        self.assertEqual(list(got["flow.screen"]), ["Hi <typed:23 chars>"])
        self.assertIn("3 click row <typed:16 chars>", got["flow.step"])
        self.assertEqual(list(got["web.endpoint"]), ["GET a.test/u/{id}/x/{id}"])
        self.assertEqual(got["web.endpoint"]["GET a.test/u/{id}/x/{id}"]["data"]["queryParams"], ["q"])
        self.assertEqual(got["web.payload-shape"]["GET a.test/u/{id}/x/{id} request"]["data"]["shape"],
                         {"{id}": "string"})
        self.assertTrue(any("typed in the flow" in n for n in study["coverage"]["notes"]))

    def test_short_typed_values_are_left_and_too_many_drop_the_labels(self):
        _, records = self.cap([step(1, "type", value="ab"), step(2, "click", target="tab")])
        self.assertIn("2 click tab", by_kind(records)["flow.step"])
        steps = [step(i, "type", value=f"value-{i:05d}") for i in range(501)] + [step(999, "click", target="Save",
                                                                                       screen="Home")]
        study, records = self.cap(steps)
        self.assertIn("999 click", by_kind(records)["flow.step"])
        self.assertNotIn("flow.screen", by_kind(records))
        self.assertIn(capture._COUNTED["many"], study["coverage"]["notes"])

    def test_labels_that_are_too_long_or_encoded_are_not_stored(self):
        blob = "QWxhZGRpbjpvcGVuIHNlc2FtZQ9" * 3
        study, records = self.cap([step(1, "click", target="x" * 1001), step(2, "click", target=blob),
                                   step(3, "click", target="x" * 900, screen=7)])
        got = by_kind(records)["flow.step"]
        self.assertEqual(sorted(k for k in got if len(k) < 20), ["1 click", "2 click"])
        self.assertEqual(sum(len(k) == 200 for k in got), 1)
        self.assertNotIn(blob[:30], self.stored())
        notes = " | ".join(study["coverage"]["notes"])
        self.assertIn("too long to be labels", notes)
        self.assertIn("encoded data", notes)

    def test_urls(self):
        urls = ["https://user:" + PASSWORD + "@a.test:443/x", "HTTP://a.test:80/y;sid=" + QUERY,
                "wss://a.test:443/socket?token=" + QUERY, "https://a.test:8443/items/123/" + "f" * 20,
                "https://a.test/u/" + EMAIL, "https://[::1]:8080/z", "http://a.test/@fs/home/x/app.js",
                "http://a.test/c:/secret/y"]
        _, records = self.cap([step(1, requests=[request(u) for u in urls])])
        self.assertEqual(sorted(by_kind(records)["web.endpoint"]), sorted([
            "GET a.test/x", "GET a.test/y", "GET a.test/socket", "GET a.test:8443/items/{id}/{id}",
            "GET a.test/u/{id}", "GET [::1]:8080/z", "GET a.test/@fs/{rest*}", "GET a.test/c:/{rest*}"]))
        self.assertEqual(found_in(self.stored()), [])

    def test_requests_not_understood(self):
        bad = [1, {}, {"method": "GET"}, {"method": "G T", "url": "https://a.test/"}, request("ftp://a.test/x"),
               request("/relative"), request("https://a.test:bad/x"), request("https://us er/x"),
               request("https://a.test/" + "p" * 9000), request("https://a^b.test/")]
        for item in bad:
            with self.subTest(item=str(item)[:40]):
                study, records = self.cap([step(1, requests=[item, request("https://ok.test/")])])
                got = by_kind(records)
                flow = got["flow.step"]["1 click"]
                self.assertEqual((flow["limitations"], flow["coverage"]), ([capture.NOT_REQUEST], "partial"))
                self.assertEqual(list(got["web.endpoint"]), ["GET ok.test/"])
                self.assertIn("1 requests of the capture were not understood and were skipped",
                              study["coverage"]["notes"])
        _, records = self.cap([step(1, requests={"a": 1})])
        self.assertEqual(by_kind(records)["flow.step"]["1 click"]["limitations"], [capture.NOT_REQUEST])
        study, _ = self.cap([step(1, requests={"a": 1})])
        self.assertEqual(study["coverage"]["notes"],
                         ["1 requests of the capture were not understood and were skipped"])

    def test_shapes(self):
        deep = {"a": {"b": {"c": {"d": 1}}}}
        many = {f"k{i:02d}": "string" for i in range(60)}
        ids = {"12345": {"x": 1}, "99999": {"y": 1}, EMAIL: {"z": 1}, "n": [{"3fa85f64-5717-4562": 1}],
               "abcdefabcdefabcd": 1, "shippingAddressLineOne": 1, "a/1": 1, HIDDEN["aws-key"]: 1}
        study, records = self.cap([step(1, requests=[
            request("https://a.test/s1", requestShape=deep, responseShape=many),
            request("https://a.test/s2", requestShape=ids, responseShape="string"),
            request("https://a.test/s3", responseShape={"old": "string"}, status=500),
            request("https://a.test/s3", responseShape={"new": "string"}),
            request("https://a.test/s3", responseShape={"later": "string"}),
            request("https://a.test/s4", responseShape=[deep, {"z": 1}])])])
        shapes = {k: r for k, r in by_kind(records)["web.payload-shape"].items()}
        first = shapes["GET a.test/s1 request"]
        self.assertEqual((first["data"]["shape"], first["coverage"]),
                         ({"a": {"b": {"c": {"d": "..."}}}}, "partial"))
        self.assertIn(safety.deeper_note(4), first["limitations"])
        self.assertIn(capture.MANY_KEYS, shapes["GET a.test/s1 response"]["limitations"])
        self.assertEqual(shapes["GET a.test/s2 request"]["data"]["shape"],
                         {"{id}": {"x": "number", "y": "number", "z": "number"}, "n": [{"3fa85f64-5717-4562": "number"}],
                          "shippingAddressLineOne": "number", "a/1": "number"})
        self.assertEqual(shapes["GET a.test/s3 response"]["data"]["shape"], {"new": "string"})
        self.assertNotIn("GET a.test/s2 response", shapes)  # a shape that is a word is not a shape
        self.assertIn("GET a.test/s4 response", shapes)
        flow = by_kind(records)["flow.step"]["1 click"]
        self.assertEqual(flow["limitations"], [capture.NOT_SHAPE])
        self.assertIn("1 request or response shapes were not understood", study["coverage"]["notes"])
        self.assertEqual(found_in(self.stored()), [])

    def test_the_key_rule_is_the_web_lanes(self):
        for key in ["1", "12345", "a1b2c3d4", "abcdefabcdefabcd", "0123456789abcdef", "abcdefghijklmnopqrstuvwx",
                    "abcdefghijklmnopqrstuv1x", "shippingAddressLine1", "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                    "name", "é1", EMAIL, "a.b", "-" * 20]:
            self.assertEqual(capture._is_id(key), web._is_id_key(key), key)

    def test_query_names_follow_the_web_lane(self):
        names = ["q", "page.1", "page.123456", "a=", "x%3D", "12345", "a1b2c3d4e5f6a7b8", EMAIL, "n" * 101, "v.12345"]
        em = mock.Mock()
        em.holds = lambda value: False
        flow = capture._Flow(em)
        for name in names:
            expected = not (len(name) > 100 or web._is_value(name))
            self.assertEqual(flow.query_name(name) is not None, expected, name)
        self.assertEqual(flow.query_names("a&&b=1&=2&c%20d=3&" + HIDDEN["bearer"].replace(" ", "+") + "=1"),
                         {"b", "c d"})

    def test_har(self):
        har = {"log": {"entries": [
            {"request": {"method": "POST", "url": "https://h.test/api/one?q=" + QUERY + "&bare",
                         "queryString": [{"name": "q", "value": QUERY}, {"name": "bare", "value": ""},
                                         {"name": "tok"}, {"name": EMAIL, "value": "1"}, 5],
                         "headers": [{"name": "Authorization", "value": HIDDEN["bearer"]}],
                         "postData": {"mimeType": "application/json; x=y", "text": json.dumps({"user": EMAIL})}},
             "response": {"status": 201, "content": {"mimeType": "application/vnd+json", "encoding": "base64",
                                                     "text": base64.b64encode(json.dumps(
                                                         {"k": HIDDEN["aws-key"]}).encode()).decode()}}},
            {"request": {"method": "GET", "url": "https://h.test/bad"},
             "response": {"status": 200, "content": {"mimeType": "application/json", "text": "{nope"}}},
            {"request": {"method": "GET", "url": "https://h.test/b64"},
             "response": {"status": 200, "content": {"mimeType": "application/json", "text": "!!", "encoding": "base64"}}},
            {"request": {"method": "GET", "url": "https://h.test/deep"},
             "response": {"status": 200, "content": {"mimeType": "application/json", "text": "[" * 100000}}},
            {"request": {"method": "GET", "url": "https://h.test/html"},
             "response": {"status": 200, "content": {"mimeType": "text/html", "text": "{}"}}},
            {"request": {"method": "GET", "url": "data:text/plain,x"}, "response": {}},
            {"request": {"method": "GET", "url": "https://bad host/"}, "response": {}},
            7, {"request": {}, "response": {}}]}}
        study, records = self.cap([step(1, requests=[request("https://h.test/api/one", "POST")])], har=har)
        got = by_kind(records)
        mine = [r for r in records if r["kind"] == "web.endpoint" and r["key"] == "POST h.test/api/one"]
        self.assertEqual(sorted((r["source"]["digest"] is None, r["data"]["count"]) for r in mine),
                         [(False, 1), (True, 1)])
        from_har = [r for r in mine if r["source"]["digest"] is None][0]
        self.assertEqual(from_har["data"], {"statuses": [201], "requestTypes": ["application/json"],
                                            "responseTypes": ["application/vnd+json"], "count": 1,
                                            "queryParams": ["q"]})
        self.assertEqual((from_har["source"]["path"], from_har["coverage"], from_har["limitations"]),
                         (".", "partial", [capture.NO_QUERY, capture.SOME_LEFT]))
        ends = {r["key"]: r for r in records if r["kind"] == "web.endpoint"}
        for name, text in (("bad", capture.NOT_JSON), ("b64", capture.NOT_BASE64), ("deep", capture.TOO_DEEP)):
            self.assertEqual((ends[f"GET h.test/{name}"]["limitations"], ends[f"GET h.test/{name}"]["coverage"]),
                             ([text, capture.SOME_LEFT], "partial"))
        self.assertEqual(ends["GET h.test/html"]["limitations"], [capture.SOME_LEFT])
        self.assertEqual({k: r["data"]["shape"] for k, r in got["web.payload-shape"].items()},
                         {"POST h.test/api/one request": {"user": "string"},
                          "POST h.test/api/one response": {"k": "string"}})
        self.assertEqual(got["secret.embedded"]["aws-key@."]["data"], {"count": 1})
        self.assertIn("bearer@.", got["secret.embedded"])
        self.assertEqual(got["secret.embedded"]["aws-key@."]["source"]["digest"], None)
        notes = " | ".join(study["coverage"]["notes"])
        for text in ("1 HAR entries without", "1 URLs could not be read", "3 bodies of the HAR",
                     "HAR entries that are not a request"):
            self.assertIn(text, notes)
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 2})
        self.assertEqual(found_in(self.stored()), [])
        self.assertNotIn("x.har", self.stored())

    def test_a_har_that_cannot_be_read(self):
        for body, reason, word in ((b"\x00\x01", "binary", "not read"), (b"{", "malformed", "log.entries"),
                                   (b"[" * 100000, "depth", "nested too deep"),
                                   (b" " * (safety.LIMITS["textBytes"] + 1), "too-large", "not read")):
            with self.subTest(reason=reason):
                study, records = self.cap([step(1, "observe")], har=body)
                self.assertEqual(study["coverage"]["skipped"], {reason: 1})
                self.assertTrue(any(word in n for n in study["coverage"]["notes"]), study["coverage"]["notes"])
                self.assertEqual([r["kind"] for r in records], ["flow.step"])

    def test_secrets_of_the_capture_file_are_reported_even_when_escaped(self):
        raw = json.dumps({"format": "app-blueprint-capture/1", "steps": [{"n": 1, "action": "wait",
                                                                          "note": "@@"}]})
        escaped = "".join("\\u%04x" % ord(c) for c in HIDDEN["github-token"])
        _, records = self.study(None, self.put("c.json", raw.replace("@@", escaped)))
        self.assertIn("github-token@.", by_kind(records)["secret.embedded"])

    def test_a_stop_keeps_what_was_read_and_marks_it(self):
        real, calls = capture._step_requests, []

        def stopping(*args):
            calls.append(1)
            if len(calls) > 5:
                raise safety.Stop("time-limit")
            return real(*args)

        steps = [step(i, "observe", requests=[request(f"https://a.test/{i}x")]) for i in range(20)]
        with mock.patch.object(capture, "_step_requests", stopping):
            study, records = self.cap(steps)
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        ends = [r for r in records if r["kind"] == "web.endpoint"]
        self.assertEqual(len(ends), 5)
        for r in ends:
            self.assertEqual((r["coverage"], r["limitations"]), ("partial", [capture.STOPPED]))

    def test_secrets_found_before_a_stop_are_stored(self):
        ticks = iter(range(10 ** 6))
        steps = [step(i, "wait", note="x") for i in range(100)]
        steps[0]["note"] = HIDDEN["aws-key"]
        study, records = self.study(None, self.put("c.json", {"format": "app-blueprint-capture/1", "steps": steps}),
                                    time_limit=50, clock=lambda: next(ticks))
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        self.assertIn("aws-key@.", by_kind(records)["secret.embedded"])


class ReaFixtureTest(Project):
    def check(self, variant):
        path, facts = FT.make_rea_bundle(self.tmp / "in" / variant / "b.json", variant)
        study, records = self.study("rea", path)
        got = {f"{r['kind']}:{r['key']}": r for r in records}
        ids = {r["id"]: f"{r['kind']}:{r['key']}" for r in records}
        for kind, keys in facts["kinds"].items():
            for key, data in keys.items():
                r = got[f"{kind}:{key}"]
                if data:
                    self.assertEqual(r["data"], data)
        self.assertEqual(len(records), sum(len(v) for v in facts["kinds"].values()))
        for want in facts.get("records", []):
            r = got[f"{want['kind']}:{want['key']}"]
            self.assertEqual(r["basis"], want["basis"])
            for k, v in want.get("source", {}).items():
                self.assertEqual(r["source"][k], v, f"{want['key']} {k}")
            self.assertEqual((r["coverage"], r["by"]), ("unknown", "import:rea"))
            if "limitations" in want:
                # the fixture still names the dropped link; a dropped link is now only counted
                self.assertEqual(r["limitations"],
                                 [importers.DROPPED.format(1) if x == FT.REA_DROPPED else x for x in want["limitations"]])
            for x in want.get("limitations_include", []):
                self.assertIn(x, r["limitations"])
            if "links" in want:
                self.assertEqual([ids[x] for x in r["links"]], want["links"])
            if "data_address" in want:
                self.assertEqual(r["data"]["address"], want["data_address"])
            if "data_max_bytes" in want:
                self.assertLessEqual(len(json.dumps(r["data"], separators=(",", ":"))), want["data_max_bytes"])
                self.assertIn("result", r["data"])
            if "claim_max_chars" in want:
                self.assertLessEqual(len(r["claim"]), want["claim_max_chars"])
        for value in facts.get("never_stored", []):
            self.assertNotIn(value, self.stored())
        return study, got, facts

    def test_normal(self):
        study, got, _ = self.check("normal")
        r = got["rea.inspect-artifact:inspect_artifact:AndroidManifest.xml"]
        self.assertEqual(r["data"], {"rea": {"id": "ev-0001", "operation": "inspect_artifact", "authority": "static",
                                             "provider": "rea-fixture 0.0.0"},
                                     "result": {"format": "apk", "entries": 42}})
        self.assertEqual(r["claim"], 'rea inspect_artifact on Acme.apk: {"entries":42,"format":"apk"}')
        unknown = got["rea.unknown:u-1"]
        self.assertEqual((unknown["claim"], unknown["basis"], unknown["source"]["digest"]),
                         ("What does the native library do?", "inferred", study["target"]["digest"]))
        self.assertEqual((study["kind"], study["lanes"], study["coverage"]["notes"]), ("import", ["rea"], []))
        for r in got.values():
            self.assertEqual(evidence.freshness(self.root, study, r, target=self.tmp / "in/normal/b.json"), "fresh")

    def test_tolerant(self):
        study, _, facts = self.check("tolerant")
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 3})
        self.assertIn(facts["note"], study["coverage"]["notes"])
        self.assertIn("3 records of the bundle were not understood and were skipped", study["coverage"]["notes"])

    def test_empty_and_variants(self):
        for variant in FT.VARIANTS["rea_bundle"]:
            if variant == "too_large":
                continue  # covered by test_a_bundle_over_the_cap
            with self.subTest(variant=variant):
                path, facts = FT.make_variant(self.tmp / "in" / variant / "b.json", "rea_bundle", variant)
                if "error" in facts.get("expect", {}):
                    with self.assertRaises(BlueprintError) as ctx:
                        self.study("rea", path)
                    self.assertEqual(ctx.exception.error, "target-unsupported")
                    self.assertIn("evidence_format", ctx.exception.message)
                    continue
                study, records = self.study("rea", path)
                got = by_kind(records)
                for kind, keys in facts.get("kinds", {}).items():
                    for key in keys:
                        self.assertIn(key, got[kind])
                if facts.get("coverage") == "partial":
                    for r in records:
                        self.assertIn(safety.UTF8_NOTE, r["limitations"])

    def test_a_bundle_over_the_cap(self):
        path = self.put("b.json", {"evidence_format": 2, "records": []})
        with mock.patch.dict(safety.LIMITS, {"reaBundleBytes": 10}):
            self.assertFalse(importers.LANES["rea"].detect(path))
        self.assertTrue(importers.LANES["rea"].detect(path))
        for body in ('{"evidence_format": "2", "records": []}', '{"evidence_format": 2, "records": {}}',
                     '{"evidence_format": true, "records": []}', "[]", '{"records": []}'):
            self.assertFalse(importers.LANES["rea"].detect(self.put("b.json", body)), body)


class ReaBehaviourTest(Project):
    def test_links(self):
        records = [rec(1, links=["ev-2"]), rec(2, links=["ev-1", "ev-2", "ev-404", {"evidence_id": "ev-1"},
                                                         {"x": 1}, 3, "ev-bad"]),
                   rec(3, operation=None, evidence_id="ev-bad"),
                   rec(4, links="ev-1"), rec(5, links=None), rec(6, evidence_id="ev-1"),
                   rec(7, links=[f"ev-{i}" for i in range(1000, 1200)])]
        study, got = self.rea(records)
        got = {r["key"]: r for r in got}
        ids = {r["id"]: k for k, r in got.items()}
        self.assertEqual([ids[x] for x in got["list_strings:1"]["links"]], ["list_strings:2"])
        two = got["list_strings:2"]
        self.assertEqual([ids[x] for x in two["links"]], ["list_strings:1", "list_strings:2"])
        self.assertEqual(two["limitations"], [NOTE, "link not understood; dropped",
                                              importers.DROPPED.format(2)])
        self.assertEqual(got["list_strings:4"]["limitations"], [NOTE, "link not understood; dropped"])
        self.assertEqual(got["list_strings:5"]["limitations"], [NOTE])
        self.assertEqual(got["list_strings:7"]["limitations"], [NOTE, importers.DROPPED.format(200)])

    def test_links_past_the_cap(self):
        records = [rec(i) for i in range(1, 110)] + [rec(500, links=[f"ev-{i}" for i in range(1, 110)])]
        study, got = self.rea(records)
        got = {r["key"]: r for r in got}
        self.assertEqual(len(got["list_strings:500"]["links"]), 100)
        self.assertIn("more than 100 links; the rest dropped", got["list_strings:500"]["limitations"])
        self.assertIn("1 records had more links than are kept", study["coverage"]["notes"])

    def test_link_ids_match_for_every_kind_of_source(self):
        records = [rec(1, locations=[{"kind": "artifact-path", "path": "a/b.txt"}]),
                   rec(2, locations=[], subject={"name": HIDDEN["aws-key"]}),
                   rec(3, locations=[{"kind": "artifact-path", "path": f"k/{HIDDEN['aws-key']}"}]),
                   rec(4, links=["ev-1", "ev-2", "ev-3"])]
        _, got = self.rea(records)
        four = [r for r in got if r["key"] == "list_strings:4"][0]
        self.assertEqual(sorted(four["links"]), sorted(r["id"] for r in got if r is not four
                                                       and r["kind"] == "rea.list-strings"))
        self.assertEqual(found_in(self.stored()), [])

    def test_locations(self):
        sha = {"name": "Acme.apk", "identity": {"sha256": SHA.upper()}}
        records = [rec(1, subject=sha, locations=["x", {"kind": "symbol"}, {"kind": "artifact-path", "path": "a\\b.c"},
                                                  {"kind": "file-offset", "offset": 7},
                                                  {"kind": "address", "address": 4660}]),
                   rec(2, 2, locations=[{"kind": "artifact-path", "path": HOME}]),
                   rec(3, 3, locations=[{"kind": "artifact-path", "path": WINHOME}]),
                   rec(4, 4, locations=[{"kind": "artifact-path", "path": "../up"}]),
                   rec(5, 5, locations=[{"kind": "file-offset", "offset": -1}, {"kind": "file-offset", "offset": True}]),
                   rec(6, 6, locations="x", subject={"name": "Acme.apk", "identity": {"sha256": "zz"}})]
        _, got = self.rea(records)
        self.assertEqual(len(got), 6)
        first = [r for r in got if r["data"].get("address") == "4660"][0]
        self.assertEqual((first["source"]["path"], first["source"]["offset"], first["source"]["digest"]),
                         ("a/b.c", 7, "sha256:" + SHA))
        for r in got:
            if r is not first:
                self.assertEqual((r["source"]["path"], r["source"]["offset"], r["source"]["digest"]),
                                 (None, None, None))
        refused = [r for r in got
                   if "a location path was not a path inside the artifact; not stored" in r["limitations"]]
        self.assertEqual(len(refused), 3)
        self.assertEqual(found_in(self.stored().replace(SHA, "")), [])

    def test_records_that_are_refused(self):
        bad = [rec(1, subject={"name": HOME}), rec(2, subject={"name": "a\\b"}), rec(3, subject={}),
               rec(4, operation="  "), rec(5, subject={"name": ".."}), rec(6, subject={"name": "C:x"}),
               rec(7, operation="x" * 81), rec(8, operation="run " + HIDDEN["aws-key"]),
               rec(9, operation="open/" + "planteduser"), rec(10, operation=EMAIL)]
        study, got = self.rea(bad)
        self.assertEqual([r for r in got if r["kind"] != "secret.embedded"], [])
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 10})
        notes = " | ".join(study["coverage"]["notes"])
        self.assertIn("6 records of the bundle", notes)
        self.assertIn("4 records were skipped: their operation", notes)
        self.assertEqual(found_in(self.stored()), [])

    def test_unknowns(self):
        items = [{"unknown_id": "u-1", "question": "Why " + HIDDEN["slack"] + " " + EMAIL + "?", "severity": 3},
                 {"unknown_id": "u-2"}, {"question": "x"}, "x"]
        study, got = self.rea([], items)
        kinds = by_kind(got)
        self.assertEqual(list(kinds["rea.unknown"]), ["u-1"])
        self.assertEqual(kinds["rea.unknown"]["u-1"]["data"], {"severity": None, "status": None})
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 3})
        self.assertEqual(found_in(self.stored()), [])
        study, _ = self.rea([], {"a": 1})
        self.assertIn("1 unknowns of the bundle were not understood and were skipped", study["coverage"]["notes"])

    def test_the_result_is_cleaned_and_cut(self):
        result = {"url": "https://bob:" + PASSWORD + "@h.test/u/123456/x?key=" + QUERY, "home": HOME,
                  "win": "opened " + WINHOME + "\nnext", "mail": EMAIL, "password": PASSWORD, "apiToken": 12345,
                  "tokens": ["a"], HIDDEN["jwt"]: 1, "n" * 201: 1, "ws": "ws://h.test:80/s;sid=" + QUERY,
                  "bad": "https://ho st/", "worse": "https://a^b/x", "route": "see /api/v1/x",
                  "pem": ["-----BEGIN RSA " + "PRIVATE KEY-----"] + PEM_BODY + ["-----END RSA " + "PRIVATE KEY-----",
                                                                               "after"],
                  "blob": "QWxhZGRpbjpvcGVuIHNlc2FtZQ9" * 3, "f": 1.5, "t": True, "z": None, "session": True}
        _, got = self.rea([rec(1, result)])
        data = [r for r in got if r["kind"] == "rea.list-strings"][0]["data"]["result"]
        self.assertEqual(data["url"], "https://h.test/u/{id}/x")
        self.assertEqual(data["home"], f"<text:{len(HOME)} chars>")
        self.assertEqual(data["win"], f"<text:{len('opened ' + WINHOME) + 5} chars>")
        self.assertEqual((data["password"], data["apiToken"], data["session"]), ("<redacted>",) * 3)
        self.assertEqual((data["ws"], data["bad"], data["worse"]),
                         ("ws://h.test/s", "<text:14 chars>", "<url not stored>"))
        self.assertEqual(data["route"], "<text:13 chars>")
        self.assertEqual(data["pem"], [safety.PLACEHOLDER] * 4 + ["after"])
        self.assertEqual(data["blob"], "<encoded text not stored>")
        self.assertEqual((data["f"], data["t"], data["z"]), (1.5, True, None))
        self.assertEqual(found_in(self.stored()), [])

    def test_key_material_over_keys_and_limitations(self):
        head = "-----BEGIN RSA " + "PRIVATE KEY-----"
        lines = [head] + PEM_BODY
        _, got = self.rea([rec(1, {"a": head, "b": {k: 1 for k in PEM_BODY}}),
                           rec(2, {head: 1, "z" + PEM_BODY[1]: PEM_BODY[1]}), rec(3, None, limitations=lines + [4, ""])])
        self.assertEqual(found_in(self.stored()), [])
        three = [r for r in got if r["key"] == "list_strings:3"][0]
        self.assertEqual(three["limitations"], [safety.PLACEHOLDER, NOTE])

    def test_huge_and_hostile_results_stay_small(self):
        deep = 1
        for _ in range(200):
            deep = [deep]
        big = {"k%06d" % i: ["x" * 90] * 4 for i in range(3000)}
        records = [rec(1, big), rec(2, deep), rec(3, "y" * 70000), rec(4, ["z" * 3000] * 2000),
                   rec(5, {"a" * 199 + str(i): 1 for i in range(100)}, limitations=["l%d" % i for i in range(30)]),
                   rec(6, "q " * 5000, provider={"name": "n" * 500, "version": 3}, authority="a" * 500,
                       evidence_id="e" * 500)]
        _, got = self.rea(records)
        got = {r["key"]: r for r in got}
        for r in got.values():
            self.assertIn("result", r["data"])
            if r["key"] != "list_strings:6":  # its long sentence is stored as its length
                self.assertIn("data trimmed", r["limitations"])
            self.assertLessEqual(len(json.dumps(r["data"], separators=(",", ":"), ensure_ascii=False)), 4096)
        self.assertEqual(got["list_strings:3"]["data"]["result"], "<long text not stored>")
        self.assertIn("10 more rea limitations not kept", got["list_strings:5"]["limitations"])
        self.assertIsNone(got["list_strings:6"]["data"]["rea"]["authority"])  # too long for a name

    def test_a_million_links_and_cycles_stay_quick(self):
        records = [rec(1, links=["ev-2"] * 200000 + [{"evidence_id": "ev-1"}] * 200000), rec(2, links=["ev-1"])]
        started = time.monotonic()
        _, got = self.rea(records)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(sorted(len(r["links"]) for r in got), [1, 2])

    def test_a_large_text_is_searched_in_pieces(self):
        em = engine.Emitter("S-x", "a", safety.Budget(), "import:rea")
        text = ('"' + HIDDEN["aws-key"] + '",') * 50
        with mock.patch.object(importers, "PIECE", 100):
            self.assertEqual(importers._found(em, text), ["aws-key"] * 50)
        with mock.patch.object(importers, "PIECE", 64):
            self.assertEqual(importers._found(em, "-----BEGIN RSA " + "PRIVATE KEY-----" + "A," * 100),
                             ["private-key"])


# ------------------------------------------------------------------------------------------------ JADX and apktool

class AndroidFixtureTest(Project):
    def check(self, lane, maker, variant):
        root, facts = maker(self.tmp / "in" / variant / "out", variant)
        study, records = self.study(lane, root)
        got = by_kind(records)
        self.assertEqual({k: {key: r["data"] for key, r in v.items()} for k, v in got.items() if k != "secret.embedded"},
                         {k: v for k, v in facts["kinds"].items() if k != "secret.embedded"})
        self.assertEqual(sorted(got.get("secret.embedded", {})), sorted(facts["kinds"].get("secret.embedded", {})))
        for literal, where in facts.get("locations", {}).items():
            source = got["mobile.endpoint"][literal]["source"]
            self.assertEqual((source["path"], source["line"]), (where["path"], where["line"]))
        cov = study["coverage"]
        self.assertEqual(cov["missing"], facts.get("missing", []))
        self.assertEqual(sum(cov["skipped"].values()), len(facts.get("skips", {})))
        for reason in facts.get("skips", {}).values():
            self.assertIn(reason, cov["skipped"])
        for note in facts.get("notes", []):
            self.assertIn(note, cov["notes"])
        for value in facts.get("never_stored", []):
            self.assertNotIn(value, self.stored())
        for r in records:
            self.assertEqual((r["by"], r["basis"]), (f"import:{lane}", "observed"))
            if r["kind"] != "secret.embedded":
                self.assertEqual(r["limitations"], [importers.BY_TOOL[lane]], r["kind"])
        return study, got

    def test_jadx(self):
        for variant in ("normal", "gradle", "empty", "no_manifest", "no_sources", "doctype", "bad_manifest",
                        "binary_manifest", "unsupported_manifest"):
            with self.subTest(variant=variant):
                self.check("jadx", FT.make_jadx_dir, variant)

    def test_apktool(self):
        for variant in ("normal", "empty", "no_manifest", "binary_manifest", "no_smali", "doctype", "bad_yml",
                        "unquoted", "unsupported_manifest"):
            with self.subTest(variant=variant):
                study, _ = self.check("apktool", FT.make_apktool_dir, variant)
                if variant == "normal":
                    self.assertIn("res/values/strings.xml holds 3 strings (counted only; no text stored)",
                                  study["coverage"]["notes"])

    def test_the_wrong_importer_for_a_folder(self):
        jadx, _ = FT.make_jadx_dir(self.tmp / "in" / "j")
        apktool, _ = FT.make_apktool_dir(self.tmp / "in" / "a")
        file = self.put("f.txt", "x")
        for lane, target in (("apktool", jadx), ("jadx", apktool), ("jadx", file), ("apktool", file),
                             ("jadx", self.tmp / "proj")):
            with self.subTest(lane=lane, target=target.name):
                with self.assertRaises(BlueprintError) as ctx:
                    self.study(lane, target)
                self.assertEqual(ctx.exception.error, "target-unsupported")
                self.assertIn("apktool.yml" if lane == "apktool" else "sources/", ctx.exception.message)


MANIFEST = '<?xml version="1.0"?>\n<manifest xmlns:android="http://schemas.android.com/apk/res/android" %s>%s</manifest>'


def manifest(body, attrs='package="com.x"'):
    return MANIFEST % (attrs, body)


def intent(data, extra=""):
    return ('<intent-filter><action android:name="android.intent.action.VIEW"/>'
            '<category android:name="android.intent.category.BROWSABLE"/>%s%s</intent-filter>' % (data, extra))


class AndroidBehaviourTest(Project):
    def jadx(self, files):
        study, records = self.tree("jadx", files)
        return study, by_kind(records)

    def test_endpoint_literals(self):
        code = "\n".join([
            'a = "https://u:' + PASSWORD + '@h.test/a?k=' + QUERY + '#f";', "b = 'https://h.test/single';",
            'c = "/api/x;sid=' + QUERY + '"; d = "/api/x";', 'e = "http://h.test/u/' + EMAIL + '";',
            'f = "https://h.test/' + HIDDEN["aws-key"] + '";', 'g = "not /api/y here";', 'h = "/apiary";'])
        study, got = self.jadx({"sources/A.java": code})
        self.assertEqual(sorted(got["mobile.endpoint"]),
                         ["/api/x", "http://h.test/u/{id}", "https://h.test/a"])
        self.assertIn("1 literals or names held a credential-like string and were not recorded",
                      study["coverage"]["notes"])
        self.assertEqual(found_in(self.stored()), [])

    def test_a_literal_inside_a_key_block_is_dropped(self):
        code = "// -----BEGIN RSA " + "PRIVATE KEY-----\n" + 'x = "/api/' + PEM_BODY[1] + '";\n'
        _, got = self.jadx({"sources/A.java": code})
        self.assertNotIn("mobile.endpoint", got)
        self.assertEqual(found_in(self.stored()), [])

    def test_packages(self):
        files = {"sources/a.java": "/* package com.stripe.x; */\npackage com.stripe.android.net;\npackage io.sentry;\n",
                 "sources/b.kt": "package com.stripe\n", "sources/c.java": "package com.stripeless;\n",
                 "sources/d.java": "package retrofit2;\n", "sources/e.txt": "package okhttp3;",
                 "resources/e.java": "package okhttp3;"}
        _, got = self.jadx(files)
        self.assertEqual({k: r["data"]["classes"] for k, r in got["mobile.sdk"].items()},
                         {"com/stripe": 2, "retrofit2": 1})
        self.assertEqual(got["mobile.sdk"]["com/stripe"]["coverage"], "complete")

    def test_unread_sources_make_partial_records_and_a_note(self):
        files = {"sources/a.java": "package io.sentry;\n", "sources/b.java": b"\x00\x00",
                 "sources/c.java": "x" * (safety.LIMITS["textBytes"] + 1),
                 "sources/d.java": b'package io.sentry;\n// \xff\ny = "/api/z";\n'}
        study, got = self.jadx(files)
        self.assertEqual(study["coverage"]["skipped"], {"binary": 1, "too-large": 1})
        self.assertIn("1 files were not read (binary)", study["coverage"]["notes"])
        self.assertIn("1 files were not read (too-large)", study["coverage"]["notes"])
        self.assertEqual(got["mobile.sdk"]["io/sentry"]["coverage"], "partial")
        z = got["mobile.endpoint"]["/api/z"]
        self.assertEqual((z["coverage"], safety.UTF8_NOTE in z["limitations"]), ("partial", True))

    def test_damaged_manifests(self):
        for body, reason in ((b"", "malformed"), (b"<manifest>", "malformed"), (b"\x00" * 8, "binary"),
                             (b'<?xml version="1.0" encoding="nope"?><manifest/>', "malformed"),
                             (b'<!ENTITY a "b"><manifest/>', "unsupported"),
                             (b'<manifest><!-- <!ENTITY x --></manifest>', "malformed")):
            with self.subTest(body=body):
                study, got = self.jadx({"resources/AndroidManifest.xml": body})
                self.assertEqual(study["coverage"]["skipped"], {reason: 1})
                self.assertEqual(got, {})
                self.assertNotIn("resources/AndroidManifest.xml", study["coverage"]["missing"])
        study, got = self.jadx({"resources/AndroidManifest.xml": "<?xml version='1.0'?><other/>"})
        self.assertEqual(study["coverage"]["skipped"], {"unsupported": 1})
        deep = manifest("<a>" * 5000 + "</a>" * 5000)
        study, got = self.jadx({"resources/AndroidManifest.xml": "\n  " + deep[deep.index("<manifest"):]})
        self.assertEqual(list(got["mobile.package"]), ["com.x"])

    def test_manifest_values_are_cleaned(self):
        body = ('<uses-permission android:name="%s"/><uses-permission android:name="p.%s"/>'
                '<uses-permission android:name="%s"/>' % (EMAIL, HIDDEN["aws-key"], "n" * 600)
                + '<application android:networkSecurityConfig="%s"><activity android:name=".A">%s</activity>'
                  '</application>' % (HOME, intent('<data android:scheme="https" android:host="u:%s" '
                                                   'android:pathPrefix="/ho' 'me/feed?k=%s"/>' % (PASSWORD + "@" + "h.test", QUERY))))
        study, got = self.jadx({"resources/AndroidManifest.xml": manifest(body, 'package="com.x" android:versionName="%s"'
                                                                          % HOME)})
        self.assertNotIn("mobile.permission", got)  # an address, a key and 600 letters are no permission's name
        self.assertEqual(list(got["mobile.deeplink"]), ["https://h.test/ho" "me/feed"])
        self.assertEqual(got["mobile.package"]["com.x"]["data"]["versionName"], "<path>")
        self.assertEqual(got["mobile.setting"]["networkSecurityConfig"]["data"], {"value": "<path>"})
        self.assertEqual(got["mobile.package"]["com.x"]["coverage"], "partial")
        self.assertIn("some values of the manifest were not read", got["mobile.package"]["com.x"]["limitations"])
        self.assertTrue(any("some values of a manifest" in n for n in study["coverage"]["notes"]))
        self.assertEqual(found_in(self.stored()), [])

    def test_link_combinations_are_bounded(self):
        data = "".join('<data android:scheme="s%d" android:host="h%d" android:path="/p%d"/>' % (i, i, i)
                       for i in range(1000))
        many = "".join('<activity android:name=".A%d">%s</activity>' % (i, intent(data[:data.index("/>", 900) + 2]))
                       for i in range(60))
        for body in ('<application><activity android:name=".A">%s</activity></application>' % intent(data),
                     "<application>%s</application>" % many):
            started = time.monotonic()
            study, got = self.jadx({"resources/AndroidManifest.xml": manifest(body)})
            self.assertLess(time.monotonic() - started, 30)
            self.assertLessEqual(len(got["mobile.deeplink"]), importers.LINK_TOTAL)
            self.assertIn("mobile.screen", got)
            self.assertEqual(got["mobile.package"]["com.x"]["coverage"], "partial")
        study, got = self.jadx({"resources/AndroidManifest.xml": manifest(
            '<application><activity android:name=".A">%s</activity></application>'
            % intent('<data android:scheme="s" android:host="h"/><data android:path="/p"/>'))})
        self.assertEqual(list(got["mobile.deeplink"]), ["s://h/p"])

    def test_many_components_are_all_read(self):
        body = ("".join('<uses-permission android:name="p%d"/>' % i for i in range(250))
                + "<application>%s</application>" % "".join('<service android:name=".S%d"/>' % i for i in range(130)))
        _, got = self.jadx({"resources/AndroidManifest.xml": manifest(body)})
        self.assertEqual((len(got["mobile.permission"]), len(got["mobile.service"]), len(got["mobile.package"])),
                         (250, 130, 1))

    def test_yml_fills_only_what_the_manifest_lacks(self):
        text = yml(targetSdkVersion="30") + "other:\n  x: " + HIDDEN["aws-key"] + "\n"
        files = {"apktool.yml": text,
                 "AndroidManifest.xml": manifest('<uses-sdk android:targetSdkVersion="34"/>')}
        _, records = self.tree("apktool", files)
        self.assertEqual(by_kind(records)["mobile.package"]["com.x"]["data"],
                         {"versionName": "2.0", "versionCode": 7, "minSdk": 21, "targetSdk": 34})
        self.assertIn("secret.embedded", by_kind(records))
        self.assertEqual(found_in(self.stored()), [])

    def test_smali(self):
        smali = "\n".join(['.class public final Lio/sentry/android/A;', '# .class Lcom/stripe/B;',
                           '    const-string/jumbo p1, "/api/j"', '    const-string v0,"/api/k"',
                           '    invoke-static {v0}, "/api/no"', '    const-string v0, "a" # "/api/no2"'])
        files = {"apktool.yml": "x", "smali_classes3/A.smali": smali, "other/B.smali": '.class Lokhttp3/C;'}
        _, records = self.tree("apktool", files)
        got = by_kind(records)
        self.assertEqual(sorted(got["mobile.endpoint"]), ["/api/j", "/api/k"])
        self.assertEqual({k: r["data"]["classes"] for k, r in got["mobile.sdk"].items()}, {"io/sentry": 1})

    def test_a_stop_keeps_the_histogram_and_says_so(self):
        files = {f"sources/a{i:03d}.java": "package io.sentry;\n" for i in range(60)}
        root = self.tmp / "in" / "stop"
        for rel, text in files.items():
            self.put("stop/" + rel, text)
        ticks = iter(range(10 ** 6))
        study, records = self.study("jadx", root, time_limit=150, clock=lambda: next(ticks))
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        sdk = by_kind(records)["mobile.sdk"]["io/sentry"]
        self.assertTrue(0 < sdk["data"]["classes"] < 60)
        self.assertEqual(sdk["coverage"], "partial")
        self.assertIn(importers.STOPPED, study["coverage"]["notes"])


# ------------------------------------------------------------------------------------------------ leaks

def hostile_values():
    """Every pattern, alone and between other words and separators, plus the other things never stored."""
    out = []
    for value in HIDDEN.values():
        out += [value, "x " + value + " y", "a-" + value, "p." + value, "/api/" + value, "?" + value + "=1",
                "https://h.test/" + value + "?" + value + "=" + value]
    out += [EMAIL, HOME, WINHOME, "password=" + PASSWORD, "https://u:" + PASSWORD + "@h.test/x?q=" + QUERY,
            "https://h.test/p?mail=" + EMAIL]
    return out


def in_url(v):
    """A value as written into a URL or a deep link's path: a folder of a computer is a route there, so it stays out."""
    return "x" if v in (HOME, WINHOME) else v


class LeakTest(Project):
    def assertClean(self):
        text = self.stored()
        self.assertEqual(found_in(text), [])
        self.assertEqual(leaks(text, machine_strings(self.tmp)), [])

    def test_the_search_finds_what_it_should(self):
        for value in forbidden():
            self.assertTrue(found_in("x " + value + " y"), value)
            self.assertTrue(found_in(json.dumps({"a": value})), value)
        self.assertEqual(found_in("GET a.test/api/items"), [])
        self.assertTrue(leaks(json.dumps(str(self.tmp)), machine_strings(self.tmp)))

    def test_capture(self):
        values = hostile_values()
        steps = []
        for i, v in enumerate(values):
            steps += [step(3 * i, "type", target=v, screen=v, value=PASSWORD, note=v),
                      step(3 * i + 1, "navigate", url=v if "://" in v else "https://h.test/" + in_url(v), screen=v),
                      step(3 * i + 2, "click", target=v, requests=[
                          request("https://h.test/a/" + in_url(v).replace("\n", " "), requestShape={v: v, "a": {v: [v]}},
                                  responseShape=[{v: v}]),
                          request("https://h.test/q?" + v + "=" + v), request(in_url(v)), {"method": v, "url": v}, v])]
        har = {"log": {"entries": [{"request": {"method": "GET", "url": "https://h.test/h/" + in_url(v),
                                                "queryString": [{"name": v, "value": v}],
                                                "headers": [{"name": "Cookie", "value": v}],
                                                "postData": {"mimeType": v, "text": v}},
                                    "response": {"status": 200, "content": {"mimeType": "application/json",
                                                                            "text": json.dumps({v: v})}}}
                                   for v in values]}}
        study, records = self.cap(steps, har=har, target={"label": values[0], "origin": values[1]},
                                  recordedWith=values[2], note=values[3])
        self.assertGreater(len(records), 20)
        self.assertClean()

    def test_rea(self):
        values = hostile_values()
        records = []
        for i, v in enumerate(values):
            records.append(rec(3 * i, {v: v, "deep": [v, {"k": v}]}, links=[v, {"evidence_id": v}],
                               limitations=[v], authority=v, confidence=v, evidence_id=v,
                               provider={"name": v, "version": v},
                               locations=[{"kind": "artifact-path", "path": v}, {"kind": "address", "address": v}]))
            records.append(rec(3 * i + 1, v, operation=v))
            records.append(rec(3 * i + 2, None, subject={"name": v, "identity": {"sha256": v}, "local_path": v},
                               locations=[{"kind": "address", "address": v}]))
        unknowns = [{"unknown_id": v, "question": v, "severity": v, "status": v} for v in values]
        study, got = self.rea(records, unknowns)
        self.assertGreater(len(got), 20)
        self.assertClean()

    def test_jadx_and_apktool(self):
        values = hostile_values()
        attr = lambda v: v.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace("\n", "&#10;")
        for i, v in enumerate(values):
            a = attr(v)
            body = ('<uses-permission android:name="%s"/><application android:debuggable="%s" android:allowBackup="%s">'
                    '<activity android:name="%s" android:exported="%s">%s</activity></application>'
                    % (a, a, a, a, a, intent('<data android:scheme="%s" android:host="%s" android:path="%s"/>'
                                             % (a, a, attr(in_url(v))))))
            xml = manifest(body, 'package="%s" android:versionCode="%s" android:versionName="%s"' % (a, a, a))
            code = ('package com.stripe.%s;\nString a = "/api/%s";\nString b = "https://h.test/%s";\n// %s\n'
                    % (v, in_url(v), in_url(v), v))
            self.n += 1
            self.tree("jadx", {"resources/AndroidManifest.xml": xml, "sources/A.java": code})
            smali = '.class public Lcom/stripe/%s;\n    const-string v0, "/api/%s"\n' % (v, in_url(v))
            yml = "  versionName: %s\n  minSdkVersion: %s\n" % (v.replace("\n", " "), v.replace("\n", " "))
            self.n += 1
            self.tree("apktool", {"apktool.yml": yml, "AndroidManifest.xml": manifest(""),
                                  "smali/A.smali": smali, "res/values/strings.xml": "<resources><string name='a'>"
                                  + attr(v) + "</string></resources>"})
        self.assertClean()


# ------------------------------------------------------------------------------------------------ counts and notes

class NoteTest(Project):
    def test_each_thing_left_out_is_counted_in_its_note(self):
        note = capture._COUNTED
        aws = HIDDEN["aws-key"]
        url = "https://a.test/"
        cases = [
            ([1], {"steps": 1}),
            ([step(1), step(1, "wait")], {"repeat": 1}),
            ([step(1, requests=[1])], {"requests": 1}),
            ([step(1, requests=[request("https://a.test:x/")])], {"urls": 1, "requests": 1}),
            ([step(1, requests=[request(url + "p" * 9000)])], {"urls": 1, "requests": 1}),
            ([step(1, requests=[request(url, requestShape=3)])], {"shapes": 1}),
            ([step(1, "click", target="key " + aws)], {"secrets": 1}),
            ([step(1, requests=[request(url + aws)])], {"secrets": 1}),
            ([step(1, requests=[request(url, requestShape={aws: 1})])], {"secrets": 1}),
            ([step(1, requests=[request(url + "?bare")])], {"values": 1}),
            ([step(1, requests=[request(url + "?123456=1")])], {"values": 1}),
            ([step(1, requests=[request(url + "?" + "n" * 101 + "=1")])], {"values": 1}),
            ([step(1, "type", value="Zebrafish"), step(2, "click", target="Zebrafish")], {"typed": 1}),
            ([step(1, "type", value="Zebrafish", requests=[request(url + "Zebrafish")])], {"typed": 1}),
            ([step(1, "type", value="Zebrafish", requests=[request(url + "?Zebrafish=1")])], {"typed": 1}),
            ([step(1, "type", value="Zebrafish", requests=[request(url, requestShape={"Zebrafish": 1})])],
             {"typed": 1}),
            ([step(1, "navigate")], {"navigate": 1}),
        ]
        for steps, counts in cases:
            with self.subTest(counts=counts, steps=str(steps)[:80]):
                study, _ = self.cap(steps)
                self.assertEqual(sorted(study["coverage"]["notes"]),
                                 sorted(note[k].format(v) for k, v in counts.items()))

    def test_har_counts(self):
        def entry(url, **over):
            return {"request": dict({"method": "GET", "url": url}, **over), "response": {"status": 200}}
        aws = HIDDEN["aws-key"]
        har = {"log": {"entries": [entry("https://a.test/x", queryString=[{"name": aws, "value": "1"}, {"name": "n"}]),
                                   entry("data:x")]}}
        study, records = self.cap([step(1, "wait")], har=har)
        self.assertEqual(sorted(study["coverage"]["notes"]), sorted(
            capture._COUNTED[k].format(1) for k in ("secrets", "values", "other")))
        self.assertEqual(by_kind(records)["web.endpoint"]["GET a.test/x"]["data"]["queryParams"], [])
        self.assertEqual(found_in(self.stored()), [])

    def test_what_is_not_a_credential_or_an_id_is_kept(self):
        _, records = self.cap([step(1, "click", target="sort=name page: 2", requests=[
            request("https://a.test/password=abc1/sort=name", requestShape={"password=abc1": 1, "a": 1,
                                                                           "11111": [{"b": 1}], "22222": [{"c": 1}],
                                                                           HIDDEN["aws-key"]: 1})])])
        got = by_kind(records)
        self.assertIn("1 click sort=name page: 2", got["flow.step"])
        key = "GET a.test/{id}/sort=name"
        self.assertEqual(got["web.payload-shape"][key + " request"]["data"]["shape"],
                         {"a": "number", "{id}": [{"b": "number", "c": "number"}]})
        _, records = self.cap([step(1, requests=[request("https://a.test/", requestShape={"/home/x/y": 1})])])
        self.assertEqual(by_kind(records)["web.payload-shape"]["GET a.test/ request"]["data"]["shape"],
                         {"{id}": "number"})

    def test_typed_values_ignore_case_beyond_ascii(self):
        _, records = self.cap([step(1, "type", value="Ünï-Person"), step(2, "click", target="İİ ÜNÏ-PERSON end")])
        self.assertIn("2 click İİ <typed:10 chars> end", by_kind(records)["flow.step"])

    def test_a_damaged_encoding_marks_requests_and_shapes(self):
        body = json.dumps({"format": "app-blueprint-capture/1", "steps": [step(1, "wait", note="~", requests=[
            request("https://a.test/x", responseShape={"a": 1})])]}).encode().replace(b"~", b"\xff")
        _, records = self.study(None, self.put("c.json", body))
        self.assertEqual({(r["kind"], r["coverage"], tuple(r["limitations"])) for r in records},
                         {(k, "partial", (safety.UTF8_NOTE,))
                          for k in ("flow.step", "web.endpoint", "web.payload-shape")})

    def test_a_file_that_changed_after_the_check(self):
        for lane, key in ((capture._LANE, "capture"), (importers.LANES["rea"], "bundle")):
            path = self.put(key, "{}")
            budget = safety.Budget()
            target = engine.Target(path, budget, root=self.root)
            em = engine.Emitter("S-x", key, budget, "import:rea")
            em.target, em.lane = target, lane.LANE
            lane.run(target, em, {})
            records, coverage = em.finish()
            self.assertEqual((records, coverage["skipped"]), ([], {"malformed": 1}))

    def test_rea_notes_skips_and_escaped_secrets(self):
        aws = HIDDEN["aws-key"]
        study, got = self.rea([rec(1, {aws: 1, "a" + "@x.test": 1, "b" + "@x.test": 2, "page=2": "sort=name"})], {"no": 1})
        self.assertIn("1 keys of results held a credential-like string or repeated another and were not recorded",
                      study["coverage"]["notes"])
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 1})
        result = [r for r in got if r["kind"] == "rea.list-strings"][0]["data"]["result"]
        self.assertEqual(result, {"<text:8 chars>": 1, "<text:8 chars>#2": 2, "<text:6 chars>": "<text:9 chars>"})
        escaped = "".join("\\u%04x" % ord(c) for c in HIDDEN["github-token"])
        raw = json.dumps({"evidence_format": 2, "records": [rec(1, "@@")]}).replace("@@", escaped)
        _, got = self.study("rea", self.put("e.json", raw))
        self.assertIn("github-token@.", by_kind(got)["secret.embedded"])

    def test_rea_damaged_encoding_marks_unknowns(self):
        body = json.dumps({"evidence_format": 2, "records": [], "unknowns": [
            {"unknown_id": "u", "question": "q~"}]}).encode().replace(b"~", b"\xff")
        _, got = self.study("rea", self.put("b.json", body))
        self.assertIn(safety.UTF8_NOTE, got[0]["limitations"])

    def test_rea_long_and_unreadable_strings(self):
        _, got = self.rea([rec(1, {"port": "https://h.test:bad/x", "host": "https://h_é^/x"})],
                          [{"unknown_id": "u", "question": "w " * 40000}])
        kinds = by_kind(got)
        self.assertEqual(kinds["rea.unknown"]["u"]["claim"], "<long text not stored>")
        self.assertEqual(list(kinds["rea.list-strings"].values())[0]["data"]["result"],
                         {"port": "<url not stored>", "host": "<url not stored>"})

    def test_rea_cut_is_exact(self):
        deep = 1
        for _ in range(50):
            deep = [deep]
        _, got = self.rea([rec(1, ["abcdefghij"] * 1000), rec(2, deep), rec(3, {"k%03d" % i: i for i in range(900)}),
                           rec(4, None, limitations=["l%d" % i for i in range(30)])])
        got = {r["key"]: r for r in got}
        self.assertEqual(len(got["list_strings:1"]["data"]["result"]), 246)
        inner, levels = got["list_strings:2"]["data"]["result"], 0
        while isinstance(inner, list):
            inner, levels = inner[0], levels + 1
        self.assertEqual((inner, levels), ("...", importers.DEPTH_MAX))
        self.assertEqual(len(got["list_strings:3"]["data"]["result"]), 200)
        self.assertEqual(got["list_strings:4"]["limitations"],
                         ["l%d" % i for i in range(20)] + ["10 more rea limitations not kept", NOTE])

    def test_android_partial_reasons_one_at_a_time(self):
        data = "".join('<data android:scheme="s%d" android:host="h%d" android:path="/p%d"/>' % (i, i, i)
                       for i in range(7))
        for body in ('<uses-permission android:name="%s"/>' % ("n" * 600),
                     '<uses-permission android:name="%s"/>' % HIDDEN["aws-key"],
                     '<application><activity android:name=".A">%s</activity></application>'
                     % intent(data + data.replace("s", "t", 7) * 3)):
            study, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(body)})
            self.assertEqual(by_kind(records)["mobile.package"]["com.x"]["coverage"], "partial", body[:60])
        acts = "".join('<activity android:name=".A%d">%s</activity>' % (i, intent(data)) for i in range(20))
        _, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(
            "<application>%s</application>" % acts)})
        self.assertLessEqual(len(by_kind(records)["mobile.deeplink"]), importers.LINK_TOTAL)
        self.assertEqual(by_kind(records)["mobile.package"]["com.x"]["coverage"], "partial")

    def test_android_replaced_bytes_alone_make_the_histogram_partial(self):
        for lane, files in (("jadx", {"sources/a.java": b"package io.sentry;\n//\xff\n"}),
                            ("apktool", {"apktool.yml": "x",
                                         "smali/a.smali": b".class Lio/sentry/A;\n.class Lio/sentry/B;\n#\xff\n"})):
            _, records = self.tree(lane, files)
            sdk = by_kind(records)["mobile.sdk"]["io/sentry"]
            self.assertEqual((sdk["coverage"], sdk["data"]["classes"]), ("partial", 1))

    def test_android_unreadable_files_and_missing_module_code(self):
        _, records = self.tree("apktool", {"apktool.yml": b"\x00", "smali/a.smali": b"\x00",
                                           "res/values/strings.xml": b"\x00"})
        self.assertEqual(records, [])
        study, _ = self.tree("jadx", {"app/src/main/AndroidManifest.xml": manifest("")})
        self.assertEqual(study["coverage"]["missing"], ["app/src/main/java/"])

    def test_source_endpoints_carry_their_line_as_excerpt(self):
        _, records = self.tree("jadx", {"sources/a.java": 'x = 1;\ny = "/api/q"; // tail\n'})
        source = by_kind(records)["mobile.endpoint"]["/api/q"]["source"]
        self.assertEqual((source["line"], source["excerpt"]), (2, '"/api/q"'))


class LastGuardTest(Project):
    def walk(self, value):
        result = importers._Result(safety.Budget())
        return result, result.walk(value)

    def test_the_room_of_a_result(self):
        _, out = self.walk({"k%03d" % i: i for i in range(900)})
        self.assertEqual(len(out), 200)
        _, out = self.walk(list(range(900)))
        self.assertEqual(len(out), 400)
        _, out = self.walk({"token%03d" % i: "x" for i in range(900)})
        self.assertEqual(len(out), 134)
        _, out = self.walk(["abcdefg"] * 900)
        self.assertEqual(len(out), 320)

    def test_long_keys_and_deep_nesting_count_as_cut(self):
        result, out = self.walk({"n" * 201: 1, "a": 1})
        self.assertEqual((out, result.cut), ({"a": 1}, True))
        deep = 1
        for _ in range(importers.DEPTH_MAX + 1):
            deep = [deep]
        result, _ = self.walk(deep)
        self.assertTrue(result.cut)

    def test_a_colon_assignment_is_a_value_too(self):
        _, records = self.cap([step(1, "click", target="token:abc12", requests=[
            request("https://a.test/token:abc12")])])
        self.assertEqual(sorted(r["key"] for r in records), ["1 click token:<redacted>", "GET a.test/{id}"])
        study, got = self.tree("jadx", {"sources/a.java": 'x = "/api/password=abc";\ny = "/api/token:abc";\n'})
        self.assertEqual(got, [])
        self.assertIn("2 literals or names held a credential-like string and were not recorded",
                      study["coverage"]["notes"])

    def test_unknowns_that_are_not_understood_are_counted(self):
        study, _ = self.rea([], [1, {"unknown_id": "u"}])
        self.assertIn("2 unknowns of the bundle were not understood and were skipped", study["coverage"]["notes"])

    def test_a_mime_type_that_is_not_one_is_left_out(self):
        def entry(n, mime):
            return {"request": {"method": "GET", "url": f"https://a.test/m{n}x"},
                    "response": {"status": 200, "content": {"mimeType": mime}}}
        bad = ["text/", "/html", "text", "text/a b", "a/" + "b" * 100, "tex\u00e9/html", 5]
        _, records = self.cap([step(1, "wait")], har={"log": {"entries": [entry(i, m) for i, m in enumerate(bad)]
                                                            + [entry(99, "Text/HTML; q=1")]}})
        types = {r["key"]: r["data"]["responseTypes"] for r in records if r["kind"] == "web.endpoint"}
        self.assertEqual(types.pop("GET a.test/m99x"), ["text/html"])
        self.assertEqual(set(map(tuple, types.values())), {()})


WATCHED = []  # (inside, what was touched) while a spy is on: an audit hook cannot be taken off again


def _audit(event, args):
    if WATCHED and event in ("open", "os.listdir", "os.scandir") and args and isinstance(args[0], (str, bytes, Path)):
        inside, looked = WATCHED[-1]
        if str(os.fsdecode(args[0])).startswith(inside):
            looked.append((event, str(args[0])))


sys.addaudithook(_audit)


class AuthorizationFirstTest(Project):
    """The authorization is checked before a file of the target is looked at, opened or read."""

    def run_command(self, module, path, **over):
        args = argparse.Namespace(**dict(dict(template=False, path=str(path), har=None, id=None, authorization=None,
                                              own=False, json=False, cmd="study x", source="rea"), **over))
        inside = str(self.tmp / "in")
        looked = []

        def spy(real):
            def call(target, *a, **kw):
                if isinstance(target, (str, bytes, Path)) and str(target).startswith(inside):
                    looked.append((real.__name__, str(target)))
                return real(target, *a, **kw)
            return call

        patches = [mock.patch("builtins.open", spy(open)), mock.patch("io.open", spy(io.open))]
        patches += [mock.patch(f"os.{name}", spy(getattr(os, name)))
                    for name in ("open", "scandir", "listdir", "stat", "lstat")]
        patches += [mock.patch(f"os.path.{name}", spy(getattr(os.path, name)))  # Windows: not through os.stat
                    for name in ("exists", "lexists", "isfile", "isdir", "islink", "getsize", "realpath")]
        patches += [mock.patch.object(Path, "stat", spy(Path.stat))]  # Python 3.10: Path keeps its own os.stat
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            WATCHED.append((inside, looked))
            stack.callback(WATCHED.pop)
            with self.assertRaises(BlueprintError) as ctx:
                module.command("x", args, self.root)
        return ctx.exception, looked

    def test_no_authorization_means_nothing_is_looked_at(self):
        good = FT.make_capture(self.tmp / "in" / "c.json")[0]
        bad = self.put("bad.json", "not json")
        bundle = FT.make_rea_bundle(self.tmp / "in" / "b.json")[0]
        missing = self.tmp / "in" / "none"
        folder = self.tmp / "in"
        cases = [(capture, p, {}) for p in (good, bad, missing, folder)]
        cases += [(capture, good, {"har": str(missing)}), (capture, good, {"har": str(bad)})]
        for source in ("rea", "jadx", "apktool"):
            cases += [(importers, p, {"source": source}) for p in (bundle, bad, missing, folder)]
        answers = set()
        for module, path, over in cases:
            with self.subTest(module=module.__name__, path=path.name, over=sorted(over)):
                error, looked = self.run_command(module, path, **over)
                self.assertEqual((error.error, error.code, looked), ("not-authorized", 3, []))
                answers.add((error.message, error.next))
        self.assertEqual(len(answers), 1)

    def test_the_spy_sees_each_way_of_looking(self):
        path = str(self.put("seen.json", "{}"))
        looks = [lambda p, n=name: getattr(os.path, n)(p) for name in
                 ("exists", "lexists", "isfile", "isdir", "islink", "getsize", "realpath")]
        looks += [lambda p: os.stat(p), lambda p: os.listdir(os.path.dirname(p)), lambda p: Path(p).read_bytes(),
                  lambda p: Path(p).is_file(), lambda p: __import__("_io").open(p).close()]
        for i, look in enumerate(looks):
            def command(sub, args, root, look=look):
                look(path)
                raise BlueprintError("usage", "x")

            error, looked = self.run_command(mock.Mock(command=command), path)
            self.assertTrue(looked, i)

    def test_a_statement_that_is_too_short_is_refused_before_the_file(self):
        for module in (capture, importers):
            error, looked = self.run_command(module, self.tmp / "in" / "none", authorization="mine")
            self.assertEqual((error.error, looked), ("not-authorized", []))


class SecondRoundTest(Project):
    def flows(self, steps, **kw):
        study, records = self.cap(steps, **kw)
        return study, by_kind(records)

    def test_what_is_left_out_of_a_record_makes_it_partial(self):
        _, got = self.flows([step(1, "click", target="x" * 1001), step(2, "click", screen="y" * 1001),
                             step(3, "click", target="fine"),
                             step(4, requests=[request("https://a.test/q?12345=1"), request("https://a.test/b?flag"),
                                               request("https://a.test/k", responseShape={HIDDEN["aws-key"]: 1}),
                                               request("https://a.test/ok?q=1")])])
        flows = got["flow.step"]
        for key in ("1 click", "2 click"):
            self.assertEqual((flows[key]["coverage"], flows[key]["limitations"]), ("partial", [capture.NO_LABEL]))
        self.assertEqual(flows["3 click fine"]["coverage"], "complete")
        ends = got["web.endpoint"]
        for path in ("q", "b"):
            self.assertEqual((ends["GET a.test/" + path]["coverage"], ends["GET a.test/" + path]["limitations"]),
                             ("partial", [capture.NO_QUERY]))
        self.assertEqual(ends["GET a.test/ok"]["coverage"], "complete")
        shape = got["web.payload-shape"]["GET a.test/k response"]
        self.assertEqual((shape["coverage"], shape["limitations"]), ("partial", [capture.NO_KEYS]))

    def test_a_skipped_step_or_entry_makes_the_requests_partial(self):
        good = request("https://a.test/x", responseShape={"a": 1})
        for steps, har in (([1, step(1, requests=[good])], None),
                           ([step(1, requests=[1, good])], None),
                           ([step(1)], {"log": {"entries": [
                               {"request": {"method": "GET", "url": "https://a b/"}, "response": {}},
                               {"request": {"method": "GET", "url": "https://a.test/x"}, "response": {"status": 200}}]}})):
            _, got = self.flows(steps, har=har)
            record = got["web.endpoint"]["GET a.test/x"]
            self.assertEqual((record["coverage"], record["limitations"]), ("partial", [capture.SOME_LEFT]))

    def test_a_password_in_a_url_is_dropped_and_the_route_kept(self):
        url = "https://bob:" + PASSWORD + "@h.test/q?x=1"
        _, records = self.tree("jadx", {"sources/a.java": 'x = "%s";\n' % url})
        got = by_kind(records)
        self.assertEqual(list(got["mobile.endpoint"]), ["https://h.test/q"])
        self.assertIn("url-password@sources/a.java", got["secret.embedded"])
        _, got = self.flows([step(1, requests=[request(url)])])
        self.assertEqual(list(got["web.endpoint"]), ["GET h.test/q"])
        self.assertIn("url-password@.", got["secret.embedded"])
        _, records = self.rea([rec(1, url)])
        self.assertEqual(by_kind(records)["rea.list-strings"]["list_strings:1"]["data"]["result"], "https://h.test/q")
        self.assertEqual(found_in(self.stored()), [])

    def test_a_password_without_a_scheme(self):
        pair = "admin:" + PASSWORD + "@localhost"
        self.cap([step(1, "click", target="open " + pair, screen=pair, requests=[
            request("https://a.test/" + pair, requestShape={pair: 1}), request("https://a.test/?" + pair + "=1")])])
        self.rea([rec(1, {pair: pair, "a": "see " + pair}, limitations=[pair], authority=pair,
                      locations=[{"kind": "address", "address": pair}, {"kind": "artifact-path", "path": pair}]),
                  rec(2, operation=pair), rec(3, subject={"name": pair})],
                 [{"unknown_id": pair, "question": pair}])
        self.tree("jadx", {"sources/a.java": 'x = "/api/%s";\n' % pair, "resources/AndroidManifest.xml": manifest(
            '<uses-permission android:name="%s"/><application android:networkSecurityConfig="%s"/>' % (pair, pair),
            'package="com.x" android:versionName="%s"' % pair)})
        self.assertEqual(found_in(self.stored()), [])

    def test_a_link_part_that_is_not_one_gives_no_wider_link(self):
        secret = "admin:" + PASSWORD
        bad = ['android:scheme="https://%s' '@h.test/x?token=%s"' % (secret, QUERY), 'android:scheme="%s"' % EMAIL,
               'android:scheme="a b"', 'android:scheme="s" android:host="%s"' % secret,
               'android:scheme="s" android:host="h/x"',
               'android:scheme="s" android:host="h" android:path="//%s@localhost/x"' % secret,
               'android:scheme="s" android:host="h" android:pathPrefix="https://h.test/x"']
        for data in bad:
            with self.subTest(data=data.split("=")[0] + data[-12:]):
                for element in ("data", "x:data"):
                    body = ('<application><activity android:name=".A" xmlns:x="u">%s</activity></application>'
                            % intent('<%s android:scheme="ok" android:host="h"/><%s %s/>' % (element, element, data)))
                    study, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(body)})
                    got = by_kind(records)
                    # a bad scheme costs only itself; a bad host or path would widen the links of the filter
                    only_scheme = "android:host" not in data
                    self.assertEqual(list(got.get("mobile.deeplink", {})), ["ok://h"] if only_scheme else [])
                    self.assertEqual(got["mobile.package"]["com.x"]["coverage"], "partial")
                    self.assertTrue(any("some values of a manifest" in n for n in study["coverage"]["notes"]))
        self.assertEqual(found_in(self.stored()), [])

    def test_names_and_link_parts_that_are_fine_are_kept(self):
        body = ('<uses-permission android:name="com.x.permission.GO-2"/><application>'
                '<activity android:name=".A$B">%s</activity><service android:name="${serviceName}"/></application>'
                % intent('<data android:scheme="${appScheme}" android:host="*.h.test"/>'))
        _, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(body)})
        got = by_kind(records)
        self.assertEqual((list(got["mobile.permission"]), list(got["mobile.deeplink"])),
                         (["com.x.permission.GO-2"], ["${appScheme}://*.h.test"]))
        self.assertEqual(got["mobile.package"]["com.x"]["coverage"], "complete")

    def test_dev_server_file_paths_are_cut(self):
        _, records = self.tree("jadx", {"sources/a.java": 'x = "http://localhost:5173/@fs/srv2/someone/app.js";\n'})
        self.assertEqual(list(by_kind(records)["mobile.endpoint"]), ["http://localhost:5173/@fs/{rest*}"])
        _, records = self.rea([rec(1, "http://localhost:5173/@fs/srv2/someone/app.js")])
        self.assertEqual(records[0]["data"]["result"], "http://localhost:5173/@fs/{rest*}")

    def test_the_package_count_is_partial_when_the_engine_skipped_something(self):
        _, records = self.tree("jadx", {"sources/a.java": "package io.sentry;\n",
                                        "resources/AndroidManifest.xml": "<?xml version='1.0'?><other/>"})
        self.assertEqual(by_kind(records)["mobile.sdk"]["io/sentry"]["coverage"], "partial")

    def test_modules_are_read_from_their_code_folders_only(self):
        files = {"app/src/main/AndroidManifest.xml": manifest(""), "app/src/main/java/a.java": 'x = "/api/in";\n',
                 "app/src/main/kotlin/b.kt": 'x = "/api/kt";\n', "app/src/test/java/c.java": 'x = "/api/test";\n',
                 "other/src/main/java/d.java": 'x = "/api/other";\n', "sources/e.java": 'x = "/api/plain";\n'}
        _, records = self.tree("jadx", files)
        self.assertEqual(sorted(by_kind(records)["mobile.endpoint"]), ["/api/in", "/api/kt", "/api/plain"])

    def folders(self):
        """The folders of this machine the rule knows. On Windows they all stand in the user's folder, so the folder
        of the inputs is one too; elsewhere /tmp alone is no folder of anyone."""
        out = [self.root, Path(tempfile.gettempdir()), Path.home()] + [self.tmp / "in"] * (os.name == "nt")
        return [f for f in out if evidence.path_forms(str(f))]

    def spellings(self, folder):
        """The folder as a URL, a tool or a system may write it."""
        path = str(folder).replace("\\", "/").rstrip("/")
        out = {path, str(folder)}
        if path[1:2] == ":":
            out.add("/" + path[0] + path[2:])
        return out | {p.replace(" ", "%20") for p in out}

    def assertNoFolder(self):
        """The folder as plain text, in any spelling, in anything stored (not through the rule that refuses it)."""
        stored = self.stored().lower()
        for folder in self.folders():
            for form in evidence.path_forms(str(folder)) | self.spellings(folder):
                form = form.rstrip("/\\").lower()
                for text in (form, json.dumps(form)[1:-1]):
                    self.assertNotIn(text, stored, str(folder))

    def test_no_known_folder_of_this_machine_is_stored(self):
        forms = []
        for folder in self.folders():
            forms += sorted(evidence.path_forms(str(folder)))
        for i, form in enumerate(forms):
            where = form.rstrip("/\\") + "/file.txt"
            url = "https://h.test/" + where.lstrip("/").replace("\\", "/")
            self.cap([step(1, "click", target=where, screen="at " + where), step(2, "navigate", url=url),
                      step(3, requests=[request(url, requestShape={where: 1}), request("https://h.test/?" + where)])])
            self.rea([rec(i, {where: where, "a": "see " + where}, limitations=[where], authority=where,
                          locations=[{"kind": "address", "address": where}])], [{"unknown_id": "u", "question": where}])
            xml = where.replace("&", "&amp;").replace('"', "&quot;")
            self.tree("jadx", {"sources/a.java": 'y = "%s";\n' % url,
                               "resources/AndroidManifest.xml": manifest(
                                   '<uses-permission android:name="%s"/>' % xml, 'package="com.x" '
                                   'android:versionName="%s"' % xml)})
        self.assertNoFolder()

    def test_no_folder_is_composed_into_a_key(self):
        for folder in self.folders():
            for form in sorted(self.spellings(folder)):
                bare = form.rstrip("/\\").replace("\\", "/").lstrip("/").replace(" ", "%20")
                if not bare:
                    continue
                self.cap([step(1, "navigate", url="http://h.test/%s/a.js" % bare,
                               requests=[request("http://h.test/%s/a.js" % bare)])],
                         har={"log": {"entries": [{"request": {"method": "GET", "url": "http://h.test/%s/a.js" % bare},
                                                   "response": {"status": 200}}]}})
                for package, name in (("ok.app", "@string/%s/x" % bare), ("ok.app", "@/%s/x" % bare),
                                      ("@/%s" % bare, ".M"), ("@string/%s" % bare, ".M")):
                    body = ('<application><activity android:name="%s">%s</activity><service android:name="%s"/>'
                            '</application>' % (name, intent('<data android:scheme="s" android:host="@/%s"/>' % bare),
                                                name))
                    self.tree("jadx", {"resources/AndroidManifest.xml": manifest(body, 'package="%s"' % package)})
        self.assertNoFolder()

    def test_a_route_spelled_like_a_folder_is_left_out_on_every_system(self):
        # a folder that is not on a drive is not looked for behind a host name, so the path is asked about alone
        where = "/srv/build/my%20proj/a.js"
        with mock.patch.object(evidence, "known_folders", lambda root, folders=(): {"/srv/build/my proj"}):
            self.cap([step(1, "navigate", url="https://h.test" + where, requests=[request("https://h.test" + where)])])
            study, records = self.tree("jadx", {"sources/A.java": 'a = "https://h.test%s"; b = "/api/ok";\n' % where})
        self.assertNotIn("srv/build", self.stored())
        self.assertEqual(list(by_kind(records)["mobile.endpoint"]), ["/api/ok"])
        self.assertIn("1 endpoints named a folder of this machine and were not recorded", study["coverage"]["notes"])

    def test_a_request_that_names_a_folder_is_left_out_and_counted(self):
        url = "http://h.test/" + str(Path.home()).replace("\\", "/").replace(" ", "%20").lstrip("/") + "/a.js"
        study, records = self.cap([step(1, "navigate", url=url, requests=[request(url), request("http://h.test/ok")])])
        got = by_kind(records)
        self.assertEqual(list(got["web.endpoint"]), ["GET h.test/ok"])
        self.assertIn("2 requests or navigate URLs named a folder of this machine and were left out",
                      study["coverage"]["notes"])
        self.assertIn("1 navigate", got["flow.step"])

    def test_a_placeholder_and_a_resource_reference_as_a_host_stay(self):
        body = ('<application><activity android:name="${applicationId}">%s</activity></application>'
                % intent('<data android:scheme="@string/scheme" android:host="h.test"/>'))
        _, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(body)})
        got = by_kind(records)
        self.assertEqual(list(got["mobile.deeplink"]), ["@string/scheme://h.test"])
        self.assertIn("mobile.screen", got)
        self.assertEqual(got["mobile.package"]["com.x"]["coverage"], "complete")


class TypedValueTest(Project):
    """A typed value is never stored, however it comes back (PR #33, M1)."""

    def typed(self, values, **later):
        steps = [step(i, "type", target="field", value=v) for i, v in enumerate(values, 1)]
        steps.append(step(900, **later))
        study, records = self.cap(steps)
        return study, by_kind(records)

    def test_a_host_that_holds_one(self):
        url = "https://acme-secretcorp.slack.test/x"
        _, got = self.typed(["acme-secretcorp"], action="navigate", url=url,
                            requests=[request(url, responseShape={"a": 1})])
        self.assertNotIn("secretcorp", self.stored())
        end = got["web.endpoint"]["GET {host}/x"]
        self.assertEqual((end["coverage"], end["limitations"]), ("partial", [capture.TYPED_HOST]))
        self.assertEqual(got["web.payload-shape"]["GET {host}/x response"]["limitations"], [capture.TYPED_HOST])
        self.assertIn("900 navigate {host}/x", got["flow.step"])
        self.assertIn(capture.TYPED_HOST, got["flow.step"]["900 navigate {host}/x"]["limitations"])

    def test_white_space_and_case_are_the_same_on_both_sides(self):
        for value in ("Hunter22secret\n", "  Hunter22secret  "):
            _, got = self.typed([value], action="click", target="x Hunter22secret")
            self.assertIn("900 click x <typed:14 chars>", got["flow.step"])
        for label in ("Welcome john  smith", "Welcome john\u00a0smith", "Welcome john\nsmith",
                      "Welcome JOHN\u200b smith", "Welcome \uff4aohn smith"):
            _, got = self.typed(["john smith"], action="click", target=label, screen=label)
            self.assertIn("900 click Welcome <typed:10 chars>", got["flow.step"], ascii(label))
        self.assertNotIn("smith", self.stored().lower())

    def test_encoded_in_a_path_or_a_label(self):
        for value, url in (("john smith", "https://a.test/search/john+smith/x"),
                           ("john smith", "https://a.test/john%2520smith/x"),
                           ("john/smith", "https://a.test/s/john/smith/x"),
                           ("a+b smith", "https://a.test/a+b%20smith/x")):
            with self.subTest(url=url):
                _, got = self.typed([value], action="navigate", url=url, requests=[request(url)])
                self.assertNotIn("smith", self.stored())
                self.assertNotIn("john", self.stored())
                self.assertTrue(any("{id}" in k and k.endswith("/x") for k in got["web.endpoint"]))
        _, got = self.typed(["john smith&co"], action="click", target="/s/john%20smith%26co",
                            screen="at /s/john+smith%26co now")
        flow = got["flow.step"]["900 click"]
        self.assertEqual((flow["data"]["screen"], flow["limitations"]), (None, [capture.NO_LABEL]))
        self.assertNotIn("smith", self.stored())

    def test_every_string_of_a_list_or_object_value(self):
        for value in (["Hunter22secret"], {"text": "Hunter22secret"}, {"a": [{"b": "Hunter22secret"}]}):
            _, got = self.typed([value], action="click", target="x Hunter22secret")
            self.assertIn("900 click x <typed:14 chars>", got["flow.step"])
        self.assertNotIn("Hunter22secret", self.stored())

    def test_a_long_value_is_learned_by_its_first_1000_characters(self):
        value = "Zq" + "longtyped " * 150
        _, got = self.typed([value], action="navigate", url="https://a.test/" + value.replace(" ", "%20") + "/x")
        self.assertNotIn("longtyped", self.stored())

    def test_consecutive_type_steps_are_learned_joined(self):
        _, got = self.typed(["abcdef", "defghi"], action="click", target="row abcdefghi end")
        self.assertIn("900 click row <typed:9 chars> end", got["flow.step"])
        for values, label in ((["Hunter", "22", "se"], "Hunter22se"), (list("hunter22"), "hunter22")):
            _, got = self.typed(values, action="click", target=label)
            self.assertIn(f"900 click <typed:{len(label)} chars>", got["flow.step"])
        steps = [step(1, "type", target="user", value="bob-the-first")]
        steps += [step(2 + i, "type", target="pw", value=c) for i, c in enumerate("hunter22")]
        _, records = self.cap(steps + [step(50, "click", target="hunter22")])
        self.assertIn("50 click <typed:8 chars>", by_kind(records)["flow.step"])

    def test_base64_of_a_typed_value(self):
        value = "Hunter22?>secret"
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            text = encode(value.encode()).decode()
            self.typed([value], action="click", target="x " + text.rstrip("="), screen=text)
            self.assertNotIn(text.rstrip("=")[:12], self.stored())

    def test_over_500_values_nothing_concrete_is_stored(self):
        secret = "Hunter2pw"
        steps = [step(i, "type", value=f"value-{i:05d}") for i in range(501)]
        steps += [step(600, "type", value=secret),
                  step(601, "navigate", url=f"https://h.test/u/{secret}", screen=secret,
                       requests=[request(f"https://h.test/u/{secret}?{secret}=1&q=2",
                                         requestShape={secret: 1, "plain": 1})]),
                  step(602, "click", target=secret, requests=[request(f"https://{secret.lower()}.test/x")])]
        study, records = self.cap(steps)
        got = by_kind(records)
        self.assertNotIn(secret.lower(), self.stored().lower())
        self.assertEqual(sorted(got["web.endpoint"]), ["GET h.test/{id}/{id}", "GET {host}/{id}"])
        end = got["web.endpoint"]["GET h.test/{id}/{id}"]
        self.assertEqual((end["data"]["queryParams"], end["coverage"]), ([], "partial"))
        self.assertIn(capture.MANY_VALUES, end["limitations"])
        self.assertEqual(got["web.payload-shape"]["GET h.test/{id}/{id} request"]["data"]["shape"],
                         {"{id}": "number"})
        self.assertNotIn("flow.screen", got)
        self.assertIn(capture.MANY_VALUES, got["flow.step"]["601 navigate h.test/{id}/{id}"]["limitations"])
        self.assertEqual([n for n in study["coverage"]["notes"] if "500" in n], [capture._COUNTED["many"]])

    def test_the_template_says_that_short_values_stay(self):
        self.assertIn("shorter than 4 characters", "\n".join(capture.TEMPLATE_PROCEDURE))
        _, got = self.typed(["123"], action="click", target="cvv 123")
        self.assertIn("900 click cvv 123", got["flow.step"])

    def test_the_search_finds_the_longest_match_at_every_place(self):
        values = ["abcd", "abcdabcd", "abce", "bcdab", "xxxx", "abcdz", "cdabq"]
        typed = capture._Typed(values)
        for text in ("abcdabcdabcf", "zzabcdabqxx", "xxxxxxxx", "abcdabcabceabcdz", "", "abc"):
            covered = set()
            for i in range(len(text)):
                for v in values:
                    if text.startswith(v, i):
                        covered.update(range(i, i + len(v)))
            got = set()
            for a, b in typed.spans(text):
                got.update(range(a, b))
            self.assertEqual(got, covered, text)


PW = "hunter2" + "pw"
BASIC = base64.b64encode(("user:" + PW).encode()).decode()


class CredentialTest(Project):
    """No password, cookie or Basic credential from a label or a rea result (PR #33, M2)."""

    def label(self, text):
        _, records = self.cap([step(1, "click", target=text, screen=text)])
        return by_kind(records)["flow.step"]

    def test_everything_after_a_credential_name_goes(self):
        for text, shown in (("Authorization: Basic " + BASIC, "Authorization: <redacted>"),
                            ("Authorization: Bear" + "er abc123", "Authorization: <redacted>"),
                            ("Cookie: sid=abc123; theme=" + PW, "Cookie: <redacted>"),
                            ("password: hunter two words", "password: <redacted>"),
                            ("password=hun&ter2pw", "password=<redacted>"),
                            ("password:\n" + PW, "password: <redacted>"),
                            ("password:\u00a0" + PW, "password: <redacted>"),
                            ("password=<" + PW, "password=<redacted>"),
                            ("x passcode: " + PW, "x passcode: <redacted>"),
                            ("PASS=" + PW, "PASS=<redacted>"), ("PIN: 4821", "PIN: <redacted>"),
                            ("otp: 482190", "otp: <redacted>"), ("sid=abc123", "sid=<redacted>"),
                            ("DB_PASS = " + PW, "DB_PASS = <redacted>"), ("x-auth: " + PW, "x-auth: <redacted>"),
                            ("userPin: 4821", "userPin: <redacted>"),
                            ("pass\uff1a " + PW, "pass: <redacted>")):
            with self.subTest(text=ascii(text)):
                flow = self.label(text)["1 click " + shown]
                self.assertEqual((flow["data"]["screen"], flow["coverage"], flow["limitations"]),
                                 (shown, "partial", [capture.REPLACED_LABEL]))
        for text in (PW, BASIC, "abc123", "482190", "4821", "two words", "ter2pw"):
            self.assertNotIn(text, self.stored())

    def test_other_labels_stay(self):
        for text in ("sort=name page: 2", "bypass: on", "Spinner: slow", "password", "Passport: none", "author: a"):
            flow = self.label(text)["1 click " + text]
            self.assertEqual((flow["coverage"], flow["limitations"]), ("complete", []), text)

    def result(self, value):
        _, records = self.rea([rec(1, value)])
        return by_kind(records)["rea.list-strings"]["list_strings:1"]

    def assertGone(self):
        for text in (PW, BASIC):
            self.assertNotIn(text, self.stored())

    def test_under_a_credential_key_everything_goes(self):
        got = self.result({"password": [PW], "Password": {"value": PW}, "credentials": {"user": "bob", "pass": PW},
                           "x-auth": PW, "sid": 12345, "session": True, "apiToken": 12345, "secret": None,
                           "tokens": 17, "secretCount": 5, "sessionTimeout": 30, "cookieEnabled": False,
                           "token_count": [PW]})["data"]["result"]
        gone = "<redacted>"
        self.assertEqual(got, {"password": gone, "Password": gone, "credentials": gone, "x-auth": gone, "sid": gone,
                               "session": gone, "apiToken": gone, "secret": None, "tokens": 17, "secretCount": 5,
                               "sessionTimeout": 30, "cookieEnabled": gone, "token_count": gone})
        self.assertGone()

    def test_name_value_pairs_and_headers(self):
        got = self.result({"a": [{"name": "Authorization", "value": "Basic " + BASIC}, {"key": "api_key", "value": PW},
                                 {"name": "Accept", "value": "json"}],
                           "cookies": [{"name": "sid", "value": PW}],
                           "headers": [{"name": "X-Thing", "value": PW}],
                           "requestHeaders": {"set-cookie": ["sid=" + PW], "x-auth": PW, "value": PW}})["data"]["result"]
        self.assertEqual(got["a"], [{"name": "Authorization", "value": "<redacted>"},
                                    {"key": "api_key", "value": "<redacted>"}, {"name": "Accept", "value": "json"}])
        self.assertEqual(got["headers"], [{"name": "X-Thing", "value": "<redacted>"}])
        self.assertEqual(got["requestHeaders"], {"set-cookie": "<redacted>", "x-auth": "<redacted>",
                                                 "value": "<redacted>"})
        self.assertGone()

    def test_a_string_that_is_no_name_is_only_its_length(self):
        values = ["curl -u bob:" + PW + " https://h.test/", "mysql -p" + PW, "--password " + PW, "DB_PASS=" + PW,
                  "password:" + PW, "x " * 70, "n" * 121, "", "a/b", "bob@h"]
        r = self.result({"v": values, "curl -u bob:" + PW: 1, "mysql -p" + PW: 2, "keep": "a.b$c:<d>-e_1",
                         "digest": "sha256:" + SHA, "address": "0x1000", "url": "https://h.test/u/12?k=" + PW})
        got = r["data"]["result"]
        self.assertEqual(got["v"], [f"<text:{len(v)} chars>" for v in values])
        first, second = f"<text:{len('curl -u bob:' + PW)} chars>", f"<text:{len('mysql -p' + PW)} chars>"
        # both keys hold the word "pw" (in the password itself): a credential name, so the values go
        self.assertEqual((got[first], got[second]), ("<redacted>", "<redacted>"))
        self.assertEqual((got["keep"], got["digest"], got["address"], got["url"]),
                         ("a.b$c:<d>-e_1", "sha256:" + SHA, "0x1000", "https://h.test/u/{id}"))
        self.assertIn(importers.REPLACED, r["limitations"])
        self.assertNotIn(PW, r["claim"])
        self.assertGone()

    def test_two_keys_of_one_length_are_both_kept(self):
        got = self.result({"a b": 1, "c d": 2, "e f": 3})["data"]["result"]
        self.assertEqual(got, {"<text:3 chars>": 1, "<text:3 chars>#2": 2, "<text:3 chars>#3": 3})

    def test_a_result_with_nothing_replaced_says_nothing(self):
        r = self.result({"a": "name", "n": 1, "u": "https://h.test/x"})
        self.assertEqual(r["limitations"], [NOTE])

    def test_free_text_of_a_bundle_loses_the_rest_of_the_line(self):
        self.rea([rec(1, None, limitations=["Cookie: sid=abc; t=" + PW, "password:\n" + PW],
                      authority="pass: " + PW)], [{"unknown_id": "u", "question": "Authorization: Basic " + BASIC}])
        self.assertGone()

    def test_the_two_modules_share_their_text_rules(self):
        import inspect
        for name in ("credential_name", "hide_assigned", "hide_paths", "_looks_encoded", "_int", "_float", "_Long",
                     "secret_segment", "without_query", "hide_url_tokens",
                     "_token", "names_machine", "_Guard", "_straight", "views", "_cut_assigned", "holds_credential",
                     "hides_credential", "token_segment", "held_segment", "_hash"):
            self.assertEqual(inspect.getsource(getattr(capture, name)), inspect.getsource(getattr(importers, name)),
                             name)
        for name in ("_USERPASS", "_ASSIGNED", "_CAMEL", "_FOREIGN", "_PATH_END", "_RUN", "_AUTHORITY", "_BARE_URL"):
            self.assertEqual(getattr(capture, name).pattern, getattr(importers, name).pattern, name)
        for name in ("_WORDS", "_WORD_PAIRS", "ROUNDS", "CUT", "ALIKE", "ALIKE_MAX"):
            self.assertEqual(getattr(capture, name), getattr(importers, name), name)
        self.assertEqual([d for d, _ in capture.READINGS], [d for d, _ in importers.READINGS])


SLACK = "https://hooks.slack.com/services/T0000AAAA/B0000BBBB/" + "abCd1fGh2jKl3nOp" + "4qRs5tUv"
TELEGRAM = "https://api.telegram.org/bot123456789:" + "AAH" + "q1-w2_e3r4t5y6u7i8o9p0a1s2d3f4g5h6" + "/sendMessage"
TOKENS = ("abCd1fGh2jKl3nOp4qRs5tUv", "AAHq1-w2_e3r4t5y6u7i8o9p0", "bot123456789:")


class TokenPathTest(Project):
    """A URL whose path is itself the credential (PR #33, M3)."""

    def assertGone(self):
        for token in TOKENS:
            self.assertNotIn(token, self.stored())

    def test_in_source_code(self):
        code = 'a = "%s";\nb = "%s";\nc = "/api/users/12345/items";\n' % (SLACK, TELEGRAM)
        _, records = self.tree("jadx", {"sources/A.java": code})
        got = by_kind(records)["mobile.endpoint"]
        self.assertEqual(sorted(got), ["/api/users/{id}/items",
                                       "https://api.telegram.org/{id}/sendMessage",
                                       "https://hooks.slack.com/services/T0000AAAA/B0000BBBB/{id}"])
        excerpt = got["https://hooks.slack.com/services/T0000AAAA/B0000BBBB/{id}"]["source"]["excerpt"]
        self.assertIn("/B0000BBBB/********", excerpt)
        self.assertGone()

    def test_in_smali(self):
        _, records = self.tree("apktool", {"apktool.yml": "x", "smali/a.smali":
                                           '    const-string v0, "%s"\n' % TELEGRAM})
        self.assertEqual(list(by_kind(records)["mobile.endpoint"]), ["https://api.telegram.org/{id}/sendMessage"])
        self.assertGone()

    def test_in_a_capture_and_its_har(self):
        _, records = self.cap([step(1, "navigate", url=TELEGRAM, requests=[request(SLACK), request(TELEGRAM)])],
                              har={"log": {"entries": [{"request": {"method": "GET", "url": TELEGRAM},
                                                        "response": {"status": 200}}]}})
        self.assertEqual(sorted(set(by_kind(records)["web.endpoint"])),
                         ["GET api.telegram.org/{id}/sendMessage",
                          "GET hooks.slack.com/services/T0000AAAA/B0000BBBB/{id}"])
        self.assertGone()

    def test_in_a_rea_bundle(self):
        self.rea([rec(1, [SLACK, TELEGRAM, "POST " + SLACK], limitations=["sent to " + TELEGRAM + " twice"])],
                 [{"unknown_id": "u", "question": "who reads " + SLACK + "?"}])
        self.assertGone()
        self.assertIn("sent to https://api.telegram.org/{id}/sendMessage twice", self.stored())


def nowhere(n, **over):
    """A rea record without a location, over a named artifact of a known digest: its claim is not part of its id."""
    return rec(n, **dict({"locations": [], "subject": {"name": "App.exe", "identity": {"sha256": SHA}}}, **over))


class RepeatedRecordTest(Project):
    """Results that share a key stay apart, and a link never points at nothing (PR #33, M4)."""

    def test_a_repeated_key_is_numbered_in_bundle_order(self):
        records = [nowhere(1, result={"hits": 3}), nowhere(2, result={"hits": 0}), rec(3, links=["ev-2"])]
        records.append(nowhere(4, result={"hits": 7}))
        study, got = self.rea(records, [{"unknown_id": "u", "question": "a"}, {"unknown_id": "u", "question": "b"}])
        got = by_kind(got)
        ours = got["rea.list-strings"]
        self.assertEqual({k: r["data"]["result"] for k, r in ours.items() if "App" in k},
                         {"list_strings:App.exe": {"hits": 3}, "list_strings:App.exe#2": {"hits": 0},
                          "list_strings:App.exe#3": {"hits": 7}})
        self.assertEqual(ours["list_strings:3"]["links"], [ours["list_strings:App.exe#2"]["id"]])
        self.assertEqual({k: r["claim"] for k, r in got["rea.unknown"].items()}, {"u": "a", "u#2": "b"})
        self.assertIn("3 records or unknowns repeat the key of an earlier one and carry a number",
                      study["coverage"]["notes"])

    def test_a_long_key_keeps_its_number(self):
        op = "o" * 80
        _, got = self.rea([nowhere(i, operation=op, subject={"name": "n" * 200}) for i in (1, 2)])
        keys = sorted(r["key"] for r in got)
        self.assertEqual([len(k) <= evidence.KEY_MAX for k in keys], [True, True])
        self.assertEqual(sum(k.endswith("#2") for k in keys), 1)

    def test_a_link_to_a_record_that_was_refused_is_dropped(self):
        real = engine.Emitter.emit

        def refusing(em, kind, key, *args, **kw):  # as the guard for a folder of this machine answers
            return None if key == "list_strings:1" else real(em, kind, key, *args, **kw)

        with mock.patch.object(engine.Emitter, "emit", refusing):
            _, got = self.rea([rec(1), rec(2, links=["ev-1"])])
        self.assertEqual([(r["key"], r["links"]) for r in got], [("list_strings:2", [])])
        self.assertEqual(got[0]["limitations"], [NOTE, importers.DROPPED.format(1)])

    def test_a_stop_links_what_was_read(self):
        real, calls = importers._Rea._record, []

        def stopping(lane, em, record, counts):
            calls.append(1)
            if len(calls) > 2:
                raise safety.Stop("time-limit")
            return real(lane, em, record, counts)

        with mock.patch.object(importers._Rea, "_record", stopping):
            study, got = self.rea([rec(1), rec(2, links=["ev-1", "ev-3"]), rec(3)])
        got = {r["key"]: r for r in got}
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        self.assertEqual(got["list_strings:2"]["links"], [got["list_strings:1"]["id"]])
        self.assertEqual(got["list_strings:2"]["limitations"], [NOTE, importers.DROPPED.format(1)])


def yml(**values):
    """An apktool.yml with the four values at their places."""
    v = dict({"minSdkVersion": "'21'", "targetSdkVersion": "'30'", "versionCode": "'7'", "versionName": "2.0"}, **values)
    return ("sdkInfo:\n  minSdkVersion: %(minSdkVersion)s\n  targetSdkVersion: %(targetSdkVersion)s\n"
            "versionInfo:\n  versionCode: %(versionCode)s\n  versionName: %(versionName)s\n" % v)


class WrongFactTest(Project):
    """Nothing is stored that the input does not say (PR #33, M5)."""

    def test_declared_types_are_kept(self):
        declared = {"n": "number", "b": "boolean", "z": "null", "s": "string", "d": "date", "l": ["number"],
                    "o": {"x": "boolean"}, "real": 4}
        _, records = self.cap([step(1, requests=[request("https://a.test/x", requestShape=declared,
                                                         responseShape=[{"n": "number"}])])])
        got = by_kind(records)["web.payload-shape"]
        first = got["GET a.test/x request"]
        self.assertEqual(first["data"]["shape"], {"n": "number", "b": "boolean", "z": "null", "s": "string",
                                                  "d": "string", "l": ["number"], "o": {"x": "boolean"},
                                                  "real": "number"})
        self.assertEqual((first["coverage"], first["limitations"]), ("partial", [capture.ODD_TYPE]))
        second = got["GET a.test/x response"]
        self.assertEqual((second["data"]["shape"], second["coverage"]), ([{"n": "number"}], "complete"))

    def test_a_long_number_is_never_replaced_by_another(self):
        big = "9" * 31
        doc = '{"evidence_format": 2, "records": [%s]}' % json.dumps(rec(1, "@@")).replace(
            '"@@"', '{"modulus": %s, "f": %s.5, "neg": -%s}' % (big, "1" * 120, big))
        _, got = self.study("rea", self.put("b.json", doc))
        self.assertEqual(got[0]["data"]["result"], {"modulus": "<number:31 digits>", "f": "<number:121 digits>",
                                                    "neg": "<number:31 digits>"})
        self.assertNotIn("0.0", got[0]["claim"])
        raw = ('{"format": "app-blueprint-capture/1", "steps": [{"n": 1, "action": "type", "value": %s},'
               '{"n": 2, "action": "click", "target": "row %s"}]}' % (big, big))
        _, records = self.study(None, self.put("c.json", raw))
        flows = by_kind(records)["flow.step"]
        self.assertEqual(flows["1 type"]["claim"], "Step 1 of the recorded flow types <typed:31 chars>.")
        self.assertIn("2 click row <typed:31 chars>", flows)

    def test_only_android_attributes_count(self):
        body = ('<application android:debuggable="false" tools:debuggable="true" debuggable="true">'
                '<activity android:name="com.x.A" tools:name="com.x.Tool" name="com.x.Bare"/>'
                '<service tools:name="com.x.Ghost"/></application>')
        xml = manifest(body, 'xmlns:tools="http://schemas.android.com/tools" tools:package="com.other" '
                             'package="com.x" android:versionName="1" tools:versionName="2"')
        _, records = self.tree("jadx", {"resources/AndroidManifest.xml": xml})
        got = by_kind(records)
        self.assertEqual(got["mobile.setting"]["debuggable"]["data"], {"value": "false"})
        self.assertEqual(list(got["mobile.screen"]), ["com.x.A"])
        self.assertNotIn("mobile.service", got)
        self.assertEqual(list(got["mobile.package"]), ["com.x"])
        self.assertEqual(got["mobile.package"]["com.x"]["data"]["versionName"], "1")

    def test_a_package_in_a_comment_is_not_the_package(self):
        files = {"sources/a.java": "\ufeff// head\n/*\n package com.stripe.fake;\n** / **/\npackage io.sentry.real;\n",
                 "sources/b.kt": '@file:JvmName("x")\n\npackage retrofit2\n',
                 "sources/c.java": "/* never closed\npackage okhttp3;\n",
                 "sources/d.java": 'class A { String s = "\npackage com.facebook;"; }\n'}
        _, records = self.tree("jadx", files)
        self.assertEqual(sorted(by_kind(records)["mobile.sdk"]), ["io/sentry", "retrofit2"])

    def apk(self, text, manifest_attrs='package="com.x"'):
        _, records = self.tree("apktool", {"apktool.yml": text, "AndroidManifest.xml": manifest("", manifest_attrs)})
        return by_kind(records)["mobile.package"]["com.x"]

    def test_yml_keys_count_at_their_place_only(self):
        text = yml() + "unknownFiles:\n  versionName: x\n"
        text = "versionCode: 99\n" + text + "other:\n  minSdkVersion: 1\nsdkInfo:\n  nested:\n    targetSdkVersion: 1\n"
        r = self.apk(text)
        self.assertEqual((r["data"], r["coverage"]),
                         ({"versionName": "2.0", "versionCode": 7, "minSdk": 21, "targetSdk": 30}, "complete"))
        r = self.apk("versionInfo:\n  nested:\n    versionName: 3\n  minSdkVersion: 5\n")
        self.assertEqual((r["data"]["versionName"], r["data"]["minSdk"]), (None, None))

    def test_a_value_left_out_is_not_filled_from_elsewhere_and_is_said(self):
        for text in (yml(versionName="password=" + PASSWORD) + "  versionName: x\n", yml(versionName="v" * 513),
                     yml(versionName="'cut"), yml(versionName="|")):
            with self.subTest(text=text[-30:]):
                r = self.apk(text)
                self.assertEqual((r["data"]["versionName"], r["data"]["versionCode"]), (None, 7))
                self.assertEqual((r["coverage"], r["limitations"][-1]), ("partial", importers.YML_PARTLY))
        self.assertEqual(self.apk(yml(versionName="v" * 260))["data"]["versionName"], "v" * 260)

    def test_a_damaged_or_unread_yml_marks_the_package(self):
        for text in (yml().encode() + b"# \xff\n", b" " * (safety.LIMITS["textBytes"] + 1), b"\x00"):
            with self.subTest(text=text[:12]):
                r = self.apk(text)
                self.assertEqual((r["coverage"], r["limitations"][-1]), ("partial", importers.YML_PARTLY))
        r = self.apk(yml(versionName="'null'"))
        self.assertEqual(r["coverage"], "complete")

    def test_a_repeated_step_number_keeps_both_steps(self):
        study, records = self.cap([step(1, target="OK", screen="A"), step(1, target="OK", screen="B"),
                                   step(1, target="OK"), step(2, "wait")])
        flows = by_kind(records)["flow.step"]
        self.assertEqual({k: (r["data"]["screen"], r["data"]["next"]) for k, r in flows.items()},
                         {"1 click OK": ("A", 2), "1#2 click OK": ("B", 2), "1#3 click OK": (None, 2),
                          "2 wait": (None, None)})
        for key, r in flows.items():
            expected = [] if key == "2 wait" else [capture.REPEATED]
            self.assertEqual((r["limitations"], r["coverage"]), (expected, "partial" if expected else "complete"), key)
        self.assertIn("2 steps repeat the number of an earlier step", study["coverage"]["notes"])


def _texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _texts(v)
    elif isinstance(value, list):
        for v in value:
            yield from _texts(v)


class OneLineTest(Project):
    """A 5 MiB file of one line is read within the 10 seconds of 10.7 (PR #33, M7)."""

    def timed(self, lane, rel, unit, extra=None):
        size = safety.LIMITS["textBytes"]
        root = self.tmp / "in" / f"one{self.n}-{abs(hash(unit))}"
        for name, text in dict({rel: unit * (size // len(unit))}, **(extra or {})).items():
            path = self.put(f"{root.name}/{name}", text)
            path.read_bytes()  # a system that scans a new file does it now, not inside the time taken
        started = time.process_time()  # the work of this process: what else the machine does is not counted
        study, records = self.study(lane, root)
        self.assertLess(time.process_time() - started, 10, unit)
        self.assertEqual((study["coverage"]["stoppedBy"], study["coverage"]["skipped"]), (None, {}), unit)
        return by_kind(records)

    def test_java_and_kotlin(self):
        for unit in ("package a ", '"/api/a" ', "/* x */ ", "// ", '"\\/api\\/a" ', "@a "):
            with self.subTest(unit=unit):
                self.timed("jadx", "sources/a.java", unit)

    def test_smali(self):
        for unit in (".class La; ", 'const-string v0, "/api/a" ', '"/api/a" ', ".class "):
            with self.subTest(unit=unit):
                self.timed("apktool", "smali/a.smali", unit, {"apktool.yml": "x"})

    def test_the_declaration_is_still_found(self):
        _, records = self.tree("apktool", {"apktool.yml": "x", "smali/a.smali":
                                           "# .class Lcom/stripe/A;\n\n  .class public Lio/sentry/A;\n" + ".class " * 9})
        self.assertEqual(list(by_kind(records)["mobile.sdk"]), ["io/sentry"])


class BundleLimitTest(Project):
    """A rea bundle is bounded before it is parsed, and the parse counts against the time limit (PR #33, M8)."""

    def bundle(self):
        return self.put("b.json", {"evidence_format": 2, "records": [], "x": [{}, [], "[{"]})

    def refused(self, path):
        with self.assertRaises(BlueprintError) as ctx:
            self.study("rea", path)
        self.assertEqual(ctx.exception.error, "target-unsupported")
        self.assertIn("at most 16 MiB and 2,000,000 '[' and '{'", ctx.exception.message)

    def test_the_two_limits(self):
        self.assertEqual((importers.REA_MAX, importers.BRACKETS_MAX), (16 * 1024 * 1024, 2_000_000))
        path = self.bundle()
        size, brackets = path.stat().st_size, sum(path.read_bytes().count(c) for c in (b"[", b"{"))
        with mock.patch.object(importers, "REA_MAX", size), mock.patch.object(importers, "BRACKETS_MAX", brackets):
            self.study("rea", path)
        for name, value in (("REA_MAX", size - 1), ("BRACKETS_MAX", brackets - 1)):
            with mock.patch.object(importers, name, value), mock.patch.object(importers, "_bundle") as parse:
                self.refused(path)
                parse.assert_not_called()

    def test_a_file_over_16_mib(self):
        self.refused(self.put("big.json", b'{"evidence_format": 2, "records": []}' + b" " * importers.REA_MAX))

    def test_the_parse_counts_against_the_time_limit(self):
        real = importers._bundle

        def slow(data):
            time.sleep(1.2)
            return real(data)

        path = self.put("b.json", {"evidence_format": 2, "records": [rec(1)]})
        with mock.patch.object(importers, "_bundle", slow):
            study, records = self.study("rea", path, time_limit=1)
        self.assertEqual((study["coverage"]["stoppedBy"], records), ("time-limit", []))


class ShouldFixTest(Project):
    """The should-fix findings of PR #33."""

    def test_a_long_query_does_not_lose_the_endpoint(self):
        url = "https://h.test/collect?d=" + "x" * 20000 + "&e=1"
        _, records = self.cap([step(1, "navigate", url=url, requests=[request(url)])])
        got = by_kind(records)
        self.assertEqual(got["web.endpoint"]["GET h.test/collect"]["data"]["queryParams"], ["d", "e"])
        self.assertIn("1 navigate h.test/collect", got["flow.step"])
        _, records = self.rea([rec(1, url)])
        self.assertEqual(records[0]["data"]["result"], "https://h.test/collect")
        _, records = self.cap([step(1, requests=[request("https://h.test?mail=a@b")])])
        self.assertNotIn("mail", self.stored().split("web.endpoint")[-1] if "a@b" in self.stored() else "")
        self.assertNotIn("a@b", self.stored())

    def jadx_endpoints(self, code):
        study, records = self.tree("jadx", {"sources/A.java": code})
        return study, by_kind(records).get("mobile.endpoint", {})

    def test_an_endpoint_in_a_comment_says_so(self):
        _, got = self.jadx_endpoints('// "https://dead.test/api"\n/* "/api/old" */\nb = "/api/live"; // "/api/live"\n'
                                     'c = "// not a comment"; d = "/api/after";\ne = \'"\'; f = "/api/quote";\n'
                                     '/* "/api/later" */ g = "/api/later";\n'
                                     'h = """\n/* """; i = "/api/raw";\n')
        said = {k: (r["limitations"] == [importers.BY_TOOL["jadx"], importers.COMMENTED], r["coverage"])
                for k, r in got.items()}
        comment, code = (True, "partial"), (False, "complete")
        self.assertEqual(said, {"https://dead.test/api": comment, "/api/old": comment, "/api/live": code,
                                "/api/after": code, "/api/quote": code, "/api/later": code, "/api/raw": code})
        self.assertEqual(got["/api/later"]["source"]["line"], 6)

    def test_a_literal_the_code_appends_to_says_so(self):
        _, got = self.jadx_endpoints('a = "https://part.test/" + id;\nb = "/api/whole";\n')
        self.assertIn(importers.APPENDED, got["https://part.test/"]["limitations"])
        self.assertEqual(got["https://part.test/"]["coverage"], "partial")
        self.assertEqual(got["/api/whole"]["coverage"], "complete")

    def test_java_escapes_are_decoded_or_counted(self):
        study, got = self.jadx_endpoints('a = "https:\\/\\/h.test\\/a?k=' + QUERY + '";\n'
                                         'b = "\\u002fapi\\u002fb"; c = "/api/c\\\\d"; d = "/api/d\\q";\n'
                                         'e = "not\\n a route"; f = "/api/f\\u0020g";\n')
        self.assertEqual(sorted(got), ["/api/b", "https://h.test/a"])
        self.assertIn("3 literals with an escape were not read as endpoints", study["coverage"]["notes"])
        self.assertEqual(found_in(self.stored()), [])
        study, got = self.jadx_endpoints('a = "\\u002fapi/' + "".join("\\u%04x" % ord(c) for c in HIDDEN["aws-key"]) + '";')
        self.assertEqual(got, {})
        self.assertNotIn(HIDDEN["aws-key"], self.stored())
        _, records = self.tree("apktool", {"apktool.yml": "x",
                                           "smali/a.smali": 'const-string v0, "https:\\/\\/h.test/s"\n'})
        self.assertEqual(list(by_kind(records)["mobile.endpoint"]), ["https://h.test/s"])

    def test_a_filter_narrowed_in_a_way_the_key_does_not_show_is_partial(self):
        for extra in ('android:port="8443"', 'android:pathSuffix="x"', 'android:pathAdvancedPattern="x"',
                      'android:mimeType="a/b"'):
            body = ('<application><activity android:name=".A">%s</activity><activity android:name=".B">%s</activity>'
                    '</application>' % (intent('<data android:scheme="https" android:host="h.test" %s/>' % extra),
                                        intent('<data android:scheme="https" android:host="open.test"/>')))
            _, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(body)})
            got = by_kind(records)
            narrow = got["mobile.deeplink"]["https://h.test"]
            self.assertEqual((narrow["coverage"], narrow["limitations"][-1]), ("partial", importers.NARROWED), extra)
            self.assertEqual(got["mobile.deeplink"]["https://open.test"]["coverage"], "complete")
            self.assertEqual(sorted(got["mobile.screen"]), ["com.x.A", "com.x.B"])

    def test_methods_and_mime_types(self):
        def entry(n, method="GET", mime="text/html"):
            return {"request": {"method": method, "url": f"https://a.test/m{n}x"},
                    "response": {"status": 200, "content": {"mimeType": mime}}}
        har = {"log": {"entries": [entry(1, PASSWORD[:7]), entry(2, "FETCH"), entry(3, "patch"),
                                   entry(4, mime="x/Hunter22secret"), entry(5, mime="x/" + HIDDEN["aws-key"])]}}
        study, records = self.cap([step(1, "type", value="Hunter22secret", requests=[
            request("https://a.test/step", "PROPFIND")])], har=har)
        ends = by_kind(records)["web.endpoint"]
        self.assertEqual(sorted(ends), ["GET a.test/m4x", "GET a.test/m5x", "PATCH a.test/m3x"])
        self.assertEqual([ends[k]["data"]["responseTypes"] for k in ("GET a.test/m4x", "GET a.test/m5x")], [[], []])
        self.assertNotIn("Hunter22secret".lower(), self.stored().lower())
        self.assertEqual(found_in(self.stored()), [])
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 2})

    def test_a_status(self):
        def entry(n, **response):
            return {"request": {"method": "GET", "url": f"https://a.test/s{n}x"}, "response": response}
        har = {"log": {"entries": [entry(1, status="201"), entry(2, status="20"), entry(3, status="OK"), entry(4),
                                   entry(5, status=True), entry(6, status=200)]}}
        _, records = self.cap([step(1, requests=[{"method": "GET", "url": "https://a.test/none"},
                                                 request("https://a.test/bad", status=2000),
                                                 request("https://a.test/text", status="204")])], har=har)
        got = {k.split("/")[1]: (r["data"]["statuses"], capture.BAD_STATUS in r["limitations"])
               for k, r in by_kind(records)["web.endpoint"].items()}
        self.assertEqual(got, {"s1x": ([201], False), "s2x": ([], True), "s3x": ([], True), "s4x": ([], True),
                               "s5x": ([], True), "s6x": ([200], False), "none": ([], False), "bad": ([], True),
                               "text": ([204], False)})

    def test_detection_works_within_a_budget(self):
        root = FT.make_jadx_dir(self.tmp / "in" / "g", "gradle")[0]
        self.assertTrue(importers.LANES["jadx"].detect(root))
        with mock.patch.dict(safety.LIMITS, {"timeLimit": -1}):
            self.assertFalse(importers.LANES["jadx"].detect(root))

    def test_a_string_in_a_comment_of_strings_xml_is_not_counted(self):
        study, _ = self.tree("apktool", {"apktool.yml": "x", "res/values/strings.xml":
                                         '<resources><!-- <string name="a">x</string> -->\n<string name="b">y</string>'
                                         "<!-- never closed <string a></resources>"})
        self.assertIn("res/values/strings.xml holds 1 strings (counted only; no text stored)",
                      study["coverage"]["notes"])

    def test_paths_of_the_producing_computer(self):
        paths = ["/usr/home/jane/x", "/export/home/jane/x", "Users\\Jane\\proj", "file:///D%3A/Users/Jane/x",
                 "C:\\Users\\Jane Doe\\x", "C%3A%5CUsers%5CJane"]  # scan-private: allow
        for i, path in enumerate(paths):
            _, records = self.cap([step(1, "click", target="open " + path, screen=path)])
            flow = by_kind(records)["flow.step"]["1 click open <path>"]
            self.assertEqual((flow["data"]["screen"], flow["coverage"]), ("<path>", "partial"), path)
            self.rea([rec(1, limitations=["from " + path])], [{"unknown_id": "u", "question": "at " + path}])
        for name in ("jane", "Jane"):
            self.assertNotIn(name, self.stored())

    def test_the_limits_of_names_and_values(self):
        for n, kept in ((512, True), (513, False)):
            _, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(
                '<uses-permission android:name="%s"/>' % ("p" * n))})
            self.assertEqual("mobile.permission" in by_kind(records), kept, n)
        for n, kept in ((255, True), (256, False)):
            _, records = self.rea([rec(1, subject={"name": "n" * n})])
            self.assertEqual(len(records), int(kept), n)
        for n, key in ((100, "k-" * 50), (101, "{id}")):
            name = ("k-" * 51)[:n]
            _, records = self.cap([step(1, requests=[request("https://a.test/", requestShape={name: 1})])])
            self.assertEqual(list(by_kind(records)["web.payload-shape"]["GET a.test/ request"]["data"]["shape"]),
                             [key], n)

    def test_a_literal_the_mask_would_change_is_not_recorded(self):
        study, got = self.jadx_endpoints('a = "/api/password,`x`";\n')
        self.assertEqual(got, {})
        self.assertIn("1 literals or names held a credential-like string and were not recorded",
                      study["coverage"]["notes"])

    def test_a_link_repeated_after_the_cap_is_not_one_more(self):
        records = [rec(i) for i in range(1, 101)]
        records.append(rec(500, links=[f"ev-{i}" for i in range(1, 101)] + ["ev-1", "ev-100"]))
        study, got = self.rea(records)
        last = [r for r in got if r["key"] == "list_strings:500"][0]
        self.assertEqual((len(last["links"]), last["limitations"]), (100, [NOTE]))
        self.assertEqual(study["coverage"]["notes"], [])

    def test_a_har_entry_with_a_bad_method(self):
        har = {"log": {"entries": [{"request": {"method": 5, "url": "https://a.test/x"}, "response": {"status": 200}}]}}
        study, records = self.cap([step(1, "wait")], har=har)
        self.assertNotIn("web.endpoint", by_kind(records))
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 1})

    def test_one_damaged_smali_file_keeps_the_counts_partial(self):
        _, records = self.tree("apktool", {"apktool.yml": "x", "smali/a.smali": b".class Lio/sentry/A;\n#\xff\n",
                                           "smali/b.smali": ".class Lio/sentry/B;\n"})
        sdk = by_kind(records)["mobile.sdk"]["io/sentry"]
        self.assertEqual((sdk["coverage"], sdk["data"]["classes"]), ("partial", 2))


class SchemeTest(Project):
    """One rule with the mobile lane for the scheme of a deep link."""

    def links(self, *schemes):
        datas = "".join('<data android:scheme="%s"/>' % s for s in schemes)
        study, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(
            '<application><activity android:name=".A">%s</activity></application>' % intent(datas))})
        return study, by_kind(records).get("mobile.deeplink", {}), by_kind(records)

    def test_the_schemes_that_are_kept(self):
        google = "com.googleusercontent.apps.123456789012-" + "abcdefghij0123456789klmnopqrstuv"
        self.assertEqual(len(google), 72)
        kept = [google, "my_app", "${appScheme}", "${app-scheme}", "{appScheme}", "@string/scheme"]
        for scheme in kept:
            _, links, _ = self.links(scheme)
            self.assertEqual(list(links), [scheme + "://"], scheme)
            self.assertEqual(links[scheme + "://"]["coverage"], "complete", scheme)
        _, links, _ = self.links("s" * 255)  # the longest; the emitter cuts so long a key
        self.assertEqual([(r["coverage"], importers.CUT in r["limitations"]) for r in links.values()], [("partial", True)])

    def test_a_bad_scheme_costs_only_itself(self):
        for bad in ("s" * 256, "1app", "_app", "a b", "https://h.test", "password=Hunter22secret"):
            study, links, records = self.links("good", bad)
            self.assertEqual(list(links), ["good://"], bad)
            self.assertEqual(links["good://"]["coverage"], "partial", bad)
            self.assertIn("some values of the manifest were not read", links["good://"]["limitations"], bad)
            self.assertEqual(list(records["mobile.screen"]), ["com.x.A"], bad)


class BoundaryTest(Project):
    def test_500_distinct_typed_values_are_searched_and_501_close_the_names(self):
        for n, many in ((500, False), (501, True)):
            steps = [step(1, "select", value=["v%04d" % i for i in range(n)]),
                     step(2, "navigate", url="https://h.test/orders/list")]
            study, records = self.cap(steps)
            self.assertEqual("2 navigate h.test/orders/list" in by_kind(records)["flow.step"], not many, n)
            self.assertEqual(capture.MANY_VALUES in str(records), many, n)

    def test_a_secret_in_a_mime_type_is_counted_as_one(self):
        har = {"log": {"entries": [{"request": {"method": "GET", "url": "https://h.test/a"},
                                    "response": {"status": 200, "content": {"mimeType": "x/" + HIDDEN["aws-key"]}}}]}}
        study, _ = self.cap([step(1)], har=har)
        notes = " ".join(study["coverage"]["notes"])
        self.assertIn("credential-like", notes)
        self.assertNotIn("typed in the flow", notes)

    def test_a_typed_value_left_out_of_a_mime_type_is_counted(self):
        har = {"log": {"entries": [{"request": {"method": "GET", "url": "https://h.test/a"},
                                    "response": {"status": 200, "content": {"mimeType": "x/Hunter22secret"}}}]}}
        study, _ = self.cap([step(1, "type", value="Hunter22secret")], har=har)
        quiet, _ = self.cap([step(1, "type", value="Hunter22secret")])
        self.assertEqual(len(study["coverage"]["notes"]), len(quiet["coverage"]["notes"]) + 1)

    def test_type_steps_into_different_fields_are_learned_joined_too(self):
        _, records = self.cap([step(1, "type", value="Hunt", target="one"), step(2, "type", value="er22", target="two"),
                               step(3, "click", target="greet Hunter22")])
        self.assertNotIn("hunter22", self.stored().lower())
        self.assertIn("3 click greet <typed:8 chars>", by_kind(records)["flow.step"])

    def test_comments_and_null_in_apktool_yml(self):
        text = ("sdkInfo:\n# a comment at the margin\n\n  minSdkVersion: 21\n  targetSdkVersion: null\n"
                "versionInfo:\n  versionName: ''\n  versionCode: 7\n")
        _, records = self.tree("apktool", {"apktool.yml": text,
                                           "AndroidManifest.xml": manifest("", 'package="com.x"')})
        data = by_kind(records)["mobile.package"]["com.x"]["data"]
        self.assertEqual(data, {"versionName": None, "versionCode": 7, "minSdk": 21, "targetSdk": None})

    def test_a_repeated_escaped_literal_is_counted_each_time(self):
        code = 'a = "/api/d\\q";\n' * 3 + 'b = "\\u002fapi/' + "".join("\\u%04x" % ord(c) for c in HIDDEN["aws-key"]) + '";\n'
        study, _ = self.tree("jadx", {"sources/A.java": code + code.split("\n")[3] + "\n"})
        self.assertIn("3 literals with an escape were not read as endpoints", study["coverage"]["notes"])
        self.assertIn("2 literals or names held a credential-like string and were not recorded",
                      study["coverage"]["notes"])

    def test_each_kind_of_replacement_is_said(self):
        for result in ({"a sentence as a key": 1}, {"password": "x"}, {"n": 1}):
            _, records = self.rea([rec(1, result)])
            self.assertEqual(importers.REPLACED in records[0]["limitations"], result != {"n": 1}, result)
        long = self.put("long.json", '{"evidence_format": 2, "records": [{"operation": "o", "subject": {"name": "a"}, '
                        '"normalized_result": [%s]}]}' % ("9" * 5000))
        _, records = self.study("rea", long)
        self.assertIn(importers.REPLACED, records[0]["limitations"])


class CommandOutputTest(Project):
    def test_a_stopped_study_says_so_and_both_commands_return_0(self):
        study = {"id": "S-x", "coverage": {"skipped": {}, "truncated": True, "stoppedBy": "time-limit"},
                 "counts": {"evidence": 1, "secrets": 0}, "target": {"name": "n", "own": True}}
        args = argparse.Namespace(template=False, path=str(self.tmp / "none"), har=None, id=None, authorization=None,
                                  own=True, json=False, cmd="study capture", source="rea")
        for module in (capture, importers):
            out = io.StringIO()
            with mock.patch.object(engine, "run_study", return_value=study), contextlib.redirect_stdout(out):
                self.assertEqual(module.command("x", args, self.root), 0)
            self.assertIn("Stopped by the time-limit", out.getvalue())


class TimeCheckTest(Project):
    """Every loop over foreign input looks at the clock: the places that do, by function."""

    def test_the_places_that_look_at_the_clock(self):
        seen = set()
        real = safety.Budget.check_time

        def spy(budget):
            frame = sys._getframe(1)
            if Path(frame.f_code.co_filename).name in ("capture.py", "importers.py"):
                seen.add((Path(frame.f_code.co_filename).stem, frame.f_code.co_name, frame.f_lineno))
            return real(budget)

        many = {"k%d" % i: "v" for i in range(5000)}
        steps = [step(1, "type", value="abcdef", requests=[request("https://a.test/?q=1", requestShape={"a": 1})])]
        har = {"log": {"entries": [{"request": {"method": "GET", "url": "https://a.test/"},
                                    "response": {"status": 200}}]}}
        with mock.patch.object(safety.Budget, "check_time", spy):
            self.cap(steps, har=har, extra=many)
            self.rea([rec(1, ["y" * 70000, many], links=["ev-2"], limitations=["l"]),
                      rec(2, list(range(100)), extra=many)], [{"unknown_id": "u", "question": "q"}])
            self.tree("jadx", {"resources/AndroidManifest.xml": manifest("<application/>"),
                               "sources/a.java": 'package a;\nx = "/api/q";\n'})
            self.tree("apktool", {"apktool.yml": "versionCode: 1\n", "smali/a.smali":
                                  '.class La/B;\nconst-string v0, "/api/q"\n'})
        places = {}
        for module, name, line in seen:
            places[f"{module}.{name}"] = places.get(f"{module}.{name}", 0) + 1
        self.assertEqual(places, PLACES, sorted(set(places.items()) ^ set(PLACES.items())))


PLACES = {"capture._har": 1, "capture._secrets": 1, "capture._step_requests": 1, "capture._steps": 2,
          "capture._strings": 1, "capture.clean": 1, "capture.learn": 2,
          "capture.query_names": 1, "capture.typed_segments": 2,
          "importers._facts": 1, "importers._found": 1, "importers._modules": 1, "importers._node": 1,
          "importers._record": 2, "importers._records": 1, "importers._strings": 1, "importers._unknowns": 1,
          "importers.endpoints": 2, "importers.read": 1, 
          "importers.name": 1, "importers.run": 1, "importers.object": 2, "importers.walk": 1, "importers.yml": 1}


# ------------------------------------------------------------------------------------------------ generated sweeps

JSON_VALUES = [None, True, 0, 1.5, "s", [], {}, [[{"a": [1]}]], {"a": {"b": [None]}}, -1, 10 ** 30]


def keys_read():
    """The literal keys the two modules read from parsed documents."""
    out = set()
    for path in SOURCES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            key = None
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" \
                    and node.args:
                key = node.args[0]
            elif isinstance(node, ast.Subscript):
                key = node.slice
            elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
                key = node.left
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.isidentifier():
                out.add(key.value)
    return out


def damaged(value):
    """Copies of a document with each JSON type at every place of it, one place at a time."""
    yield from JSON_VALUES
    if isinstance(value, dict):
        for k, v in value.items():
            for bad in damaged(v):
                yield dict(value, **{k: bad})
    elif isinstance(value, list):
        for i, v in enumerate(value):
            for bad in damaged(v):
                yield value[:i] + [bad] + value[i + 1:]


CAPTURE_FULL = {"format": "app-blueprint-capture/1", "target": {"label": "a", "origin": "b"}, "recordedWith": "x",
                "steps": [{"n": 1, "action": "navigate", "url": "https://a.test/x", "screen": "S"},
                          {"n": 2, "action": "type", "target": "t", "value": "vvvvv", "note": "n",
                           "requests": [{"method": "GET", "url": "https://a.test/y?q=1", "status": 200,
                                         "requestShape": {"a": "string"}, "responseShape": [{"b": "string"}]}]}]}
HAR_FULL = {"log": {"entries": [{"startedDateTime": "x", "request": {
    "method": "GET", "url": "https://a.test/y?q=1", "queryString": [{"name": "q", "value": "1"}], "headers": [],
    "postData": {"mimeType": "application/json", "text": "{}"}},
    "response": {"status": 200, "content": {"mimeType": "application/json", "text": "e30=", "encoding": "base64"}}}]}}
REA_FULL = {"evidence_format": 2, "records": [
    {"evidence_id": "a", "operation": "o", "subject": {"name": "n", "identity": {"sha256": SHA}},
     "authority": "s", "provider": {"name": "p", "version": "1"}, "confidence": "observed",
     "normalized_result": {"a": [1]}, "limitations": ["l"], "evidence_links": [{"evidence_id": "a"}],
     "locations": [{"kind": "artifact-path", "path": "p"}, {"kind": "file-offset", "offset": 1},
                   {"kind": "address", "address": "0x1"}]}],
    "unknowns": [{"unknown_id": "u", "question": "q", "severity": "high", "status": "open"}]}


class SweepTest(Project):
    def names(self, value):
        if isinstance(value, dict):
            return set(value).union(*[self.names(v) for v in value.values()])
        if isinstance(value, list):
            return set().union(*[self.names(v) for v in value]) if value else set()
        return set()

    def test_the_documents_hold_every_key_the_modules_read(self):
        named = self.names(CAPTURE_FULL) | self.names(HAR_FULL) | self.names(REA_FULL)
        # read from the engine's own study record, not from a foreign file
        mine = {"skipped", "truncated", "stoppedBy", "own", "name", "id", "evidence", "secrets", "folder", "repeats", "escaped", "narrowed", "literals_of",
                "evidencePerKind", "unlearned", "timeLimit", "uncompared"}
        # the modules' own tables: counts, state, folder names, limits
        mine |= {"urls", "java", "kotlin", "literals", "repeat", "shapes", "query", "packages", "resources", "key",
                 "textBytes", "captureBytes", "reaBundleBytes",
                 "sources", "count", "typed", "basis", "long", "encoded", "coverage", "secret", "navigate", "keys", "har",
                 "data", "names", "artifact", "links", "binary", "values", "other", "labels", "claim", "res", "main", "partial",
                 "statuses", "src", "strings", "counts", "scheme", "bodies", "result", "host", "many", "digest", "unsound", "url", "endpoints"}
        self.assertEqual(keys_read() - named - mine, set())

    def run_lane(self, lane, doc, opts=None):
        """One lane over a document, without the store: no exception may leave it."""
        path = self.put("d.json", json.dumps(doc))
        budget = safety.Budget()
        target = engine.Target(path, budget, root=self.root)
        em = engine.Emitter("S-x", "d.json", budget, "import:rea")
        em.target, em.lane = target, lane.LANE
        lane.run(target, em, opts or {})
        records, coverage = em.finish()
        return records

    def test_capture(self):
        for doc in damaged(CAPTURE_FULL):
            if not (isinstance(doc, dict) and doc.get("format") == CAPTURE_FULL["format"]
                    and isinstance(doc.get("steps"), list)):
                with self.assertRaises(ValueError):
                    capture._document(json.dumps(doc).encode())
                continue
            self.run_lane(capture._LANE, doc)

    def test_har(self):
        har = str(self.tmp / "in" / "x.har")
        for doc in damaged(HAR_FULL):
            self.put("x.har", json.dumps(doc))
            self.run_lane(capture._LANE, CAPTURE_FULL, {"har": har})

    def test_rea(self):
        count = 0
        for doc in damaged(REA_FULL):
            path = self.put("d.json", json.dumps(doc))
            if not importers.LANES["rea"].detect(path):
                continue
            count += 1
            self.run_lane(importers.LANES["rea"], doc)
        self.assertGreater(count, 100)


REGEX_CASES = {  # pattern -> (prefix, filler, terminator)
    importers._USERPASS.pattern: [("a", "a", ":"), ("a:", "a", "!"), ("a:", ":", "@"), ("a:a@", "a:a@", "!")],
    importers._IDENTIFIER.pattern: [("a", "a", "!")],
    importers._SCHEME.pattern: [("a", "a", "!")],
    importers._HOST.pattern: [("a", "a", "!"), ("[", ":", "!")],
    importers._PLACEHOLDER.pattern: [("${", "a", "!")],
    importers._RESOURCE.pattern: [("@", "a", "!"), ("@", "a.", ":"), ("@a/", "a", "!")],
    importers._ASSIGNED.pattern: [("a", "a", "!"), ("a=", "a", "/"), ("password", " ", "!"), ("a", "=", "a"),
                                  ("a", "\"", "!"), ("a", "]", "!")],
    importers._CAMEL.pattern: [("A", "A", "a"), ("a", "a", "!"), ("1", "1", "a")],
    importers._AUTHORITY.pattern: [("//", "a", "!"), ("//a", "/", "!"), ("h.aa", "/", "!"), ("a", "a.", "!"), ("a.", "a", "!"), ("//", "//", "!"),
                                   ("h.aa:", "1", "!"), (" ", "a.a ", "!")],
    importers._RUN.pattern: [("a", "a", "!")],
    importers._ID.pattern: [("1", "1", "!"), ("a", "a", "!"), ("aaaaaaaa-", "a", "!")],
    importers._FREE.pattern: [("a", "a", "!"), ("a", " ", "!"), ("a ", "a ", "!"), ("a:", " ", "!"), ("a", "\n", "!")],
    importers._PAIR.pattern: [("a", "a", "!")],
    importers._SPLIT.pattern: [(" ", " ", "a")],
    importers._BARE_URL.pattern: [("a", "a.", "!"), ("a.", "a", "!"), ("h.aa:", "1", "!"), ("h.aa/", "a", " "),
                                  (" ", "a.a ", "!")],
    importers._NAME.pattern: [("a", "a", "!")],
    importers._EMBEDDED.pattern: [("http://", "a", " "), ("h", "http:", "/"), ("h", "ttp", "!")],
    capture._LABEL_URL.pattern: [("http://", "a", " "), ("h", "http:", "/"), ("http://a", "/", '"')],
    capture._MARK.pattern: [("<typed:", "1", "!"), ("<secret:", "a", "!"), ("<", "<url", "!")],
    capture._PLACED.pattern: [("<secret:", "a", "!")],
    capture._PATHLIKE.pattern: [("/home", "/", "x")],
    importers._FOREIGN.pattern: [("C:", "a", "\\"), ("Users", "\\", "!"), ("file:", "/", "!"), ("C%3", "A", "!"), ("\\\\", "a", "!"), ("/mnt/a/", "a", "!"), ("/home", "/", "x")],
    importers._PATH_END.pattern: [("a", "a", '"')],
    importers._HEX64.pattern: [("0", "0", "!")],
    importers._PACKAGE.pattern: [("package ", "a.", "!"), ("package", " ", "!"), ("package a", ".a", ".")],
    importers._CLASS.pattern: [(".class ", "a ", "!"), (".class L", "a", "!"), (".class", " ", "L;")],
    importers._CONST.pattern: [("const-string ", " ", "v"), ("const-string v", "1", "!")],
    importers._STRING_TAG.pattern: [("<string", "<string", " "), ("<!--", "-", "!"), ("<!--", "-a", "!")],
    importers._TOKEN.pattern: [("/*", "*", "!"), ('"', "\\\\", "\n"), ('"""', '""a', "!"), ("/", "/", "\n"), ("'", "\\a", "!")],
    importers._STRING.pattern: [('"', "\\\\", "\n"), ('"', "a", "!")],
    importers._ESCAPE.pattern: [("\\u", "u", "!"), ("\\", "\\", "!")],
    importers._ROUTE_START.pattern: [("http", "s", "!")],
    importers._APPEND.pattern: [(" ", " ", "!")],
    importers._YML.pattern: [("minSdkVersion:", "a", "\n"), ("versionName", "n", ":")],
    importers._HEAD.pattern: [("/*", "*", "!"), ("/*", "a*", "!"), ("/", "/", "\n"), ("@", "@", "!"), (" ", " ", "!"), ("/**", "/", "!")],
}
INLINE = {r"[A-Za-z]:"}  # one character and a colon


def literal_patterns(path):
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "re":
            first = node.args[0]
            while isinstance(first, ast.BinOp):
                first = None
                break
            out.add(first.value if isinstance(first, ast.Constant) else None)
    return out


class LinearTest(unittest.TestCase):
    def test_every_regex_is_in_the_table(self):
        found = set()
        for path in SOURCES:
            found |= literal_patterns(path)
        compiled = {v.pattern for m in (capture, importers) for v in vars(m).values() if isinstance(v, re.Pattern)}
        self.assertEqual((compiled | {p for p in found if p}) - set(REGEX_CASES) - INLINE, set())

    def test_worst_cases(self):
        for pattern, cases in REGEX_CASES.items():
            rx = re.compile(pattern)
            for prefix, filler, term in cases:
                for i, text in enumerate(worst_cases(prefix, filler, term)):
                    started = time.monotonic()
                    for _ in safety.finditer(rx, text):
                        pass
                    self.assertLess(time.monotonic() - started, 10, f"{pattern!r} {prefix!r} {i}")

    def test_the_text_cleaners_are_linear(self):
        for unit in ("C:\\", "/home/", '"/api/', "password= ", "a@", "://a@"):
            text = (unit * (safety.LIMITS["textBytes"] // len(unit)))
            started = time.monotonic()
            importers.hide_paths(text)
            for _ in range(20):
                importers.clean(text[:importers.STRING_MAX])
            self.assertLess(time.monotonic() - started, 60, unit)


# ------------------------------------------------------------------------------------------------ determinism, CLI

class DeterminismTest(Project):
    def test_two_runs_give_the_same_bytes(self):
        inputs = [(None, FT.make_capture(self.tmp / "in" / "c.json")[0]),
                  ("rea", FT.make_rea_bundle(self.tmp / "in" / "b.json", "tolerant")[0]),
                  ("jadx", FT.make_jadx_dir(self.tmp / "in" / "j")[0]),
                  ("apktool", FT.make_apktool_dir(self.tmp / "in" / "a")[0])]
        for i, (lane, path) in enumerate(inputs):
            texts = []
            for run in (1, 2):
                self.study(lane, path, sid=f"S-d{i}{run}")
                text = (self.root / ".blueprint/studies" / f"S-d{i}{run}" / "evidence.jsonl").read_bytes()
                texts.append(text.replace(f"S-d{i}{run}".encode(), b"S-d"))
            self.assertEqual(texts[0], texts[1])


class CommandTest(Project):
    def cli(self, *args, cwd=None, code=0):
        r = S.run_script(S.LAUNCHER, ["study", *args], cwd or self.root)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r

    def test_template_needs_no_project(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        out = self.cli("capture", "--template", cwd=empty).stdout
        for text in ("app-blueprint-capture/1", "test account", "never values", "captcha", "send, buy, post or delete"):
            self.assertIn(text, out)
        data = json.loads(self.cli("capture", "--template", "--json", cwd=empty).stdout)
        self.assertEqual((data["command"], data["data"]["skeleton"]["format"]),
                         ("study capture", "app-blueprint-capture/1"))
        self.assertEqual(list(empty.iterdir()), [])
        skeleton = self.put("s.json", data["data"]["skeleton"])
        _, records = self.study(None, skeleton)
        self.assertEqual(len(by_kind(records)["flow.step"]), 2)

    def test_capture(self):
        path, _ = FT.make_capture(self.tmp / "in" / "c.json")
        har = self.put("x.har", HAR_FULL)
        out = self.cli("capture", path, "--har", har, "--authorization", "my own test account on my app").stdout
        self.assertIn("Studied c.json (capture):", out)
        self.assertIn("study synth S-c", out)
        self.assertIn("Not committed", out)
        self.assertEqual(leaks(self.stored(), machine_strings(self.tmp)), [])
        out = self.cli("capture", path, "--own", "--id", "S-two", "--json").stdout
        data = json.loads(out)
        self.assertEqual(data["data"]["study"]["id"], "S-two")
        out = self.cli("capture", path, "--own", "--id", "S-three").stdout
        self.assertNotIn("Not committed", out)

    def test_capture_errors(self):
        good, _ = FT.make_capture(self.tmp / "in" / "c.json")
        bad = self.put("bad.json", "{}")
        big = self.put("big.json", b" " * (safety.LIMITS["captureBytes"] + 1))
        cases = [([bad, "--own"], "bad-capture", 1), ([big, "--own"], "bad-capture", 1),
                 ([self.tmp / "in", "--own"], "bad-capture", 1),
                 ([self.tmp / "none.json", "--own"], "target-not-found", 1),
                 ([good], "not-authorized", 3), ([good, "--own", "--har", self.tmp / "none.har"], "target-not-found", 1),
                 ([good, "--own", "--har", self.tmp / "in"], "target-unsupported", 1), (["--own"], "usage", 64)]
        for args, error, code in cases:
            with self.subTest(error=error, args=[str(a)[-8:] for a in args]):
                r = self.cli("capture", *args, "--json", code=code)
                body = json.loads(r.stdout)
                self.assertEqual(body["error"]["code"], error, body)
        self.assertIn("over 5 MiB", self.cli("capture", big, "--own", code=1).stderr)
        self.assertFalse((self.root / ".blueprint" / "studies").exists())

    def test_import(self):
        jadx, _ = FT.make_jadx_dir(self.tmp / "in" / "out")
        out = self.cli("import", jadx, "--from", "jadx", "--own").stdout
        self.assertIn("Imported out (jadx):", out)
        self.assertIn("1 secrets redacted", out)
        self.assertNotIn("Not committed", out)
        bundle, _ = FT.make_rea_bundle(self.tmp / "in" / "b.json")
        r = self.cli("import", bundle, "--from", "rea", "--authorization", "the vendor licence allows it", "--json")
        self.assertEqual(json.loads(r.stdout)["data"]["study"]["lanes"], ["rea"])
        r = self.cli("import", jadx, "--from", "apktool", "--own", "--id", "S-x", "--json", code=1)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "target-unsupported")
        self.cli("import", bundle, "--from", "rea", code=3)
        self.assertEqual(leaks(self.stored(), machine_strings(self.tmp)), [])


def encoded(path, rounds=1):
    """path with the first character of its last segment percent encoded, so no folder is read in it as written."""
    head, _, last = path.rstrip("/").rpartition("/")
    out = "%%%02X" % ord(last[0]) if last[0].isascii() else last[0]
    for _ in range(rounds - 1):
        out = out.replace("%", "%25")
    return head + "/" + out + last[1:]


class SecondReviewTest(Project):
    """The second review of the pull request."""

    folders = SecondRoundTest.folders
    spellings = SecondRoundTest.spellings

    def assertNoFolderDecoded(self):
        """The folders as plain text in anything stored, as written and percent decoded up to three times."""
        text = self.stored()
        for _ in range(4):
            stored = text.lower().replace("\\\\", "/")
            for folder in self.folders():
                for form in evidence.path_forms(str(folder)) | self.spellings(folder):
                    self.assertNotIn(form.rstrip("/\\").replace("\\", "/").lower(), stored, str(folder))
            text = unquote(text)

    def planted(self):
        """Each known folder as a URL path may spell it, a file below it: written and encoded."""
        out = []
        for folder in self.folders():
            path = str(folder).replace("\\", "/").rstrip("/")
            path = "/" + path[0] + path[2:] if path[1:2] == ":" else path
            path = path.replace(" ", "%20")
            out += [path + "/build/x", encoded(path) + "/build/x", encoded(path, 3) + "/x",
                    path.replace("/", "%2F") + "/x"]
        return out

    def test_the_text_of_a_dropped_link_is_not_stored(self):
        links = self.planted() + ["ev-404", 7]
        _, records = self.rea([rec(1, links=links)])
        self.assertEqual(records[0]["limitations"], [NOTE, "link not understood; dropped",
                                                     importers.DROPPED.format(len(links) - 1)])
        self.assertNoFolderDecoded()

    def test_no_folder_is_stored_however_it_is_encoded(self):
        paths = self.planted()
        urls = ["https://h.test" + p for p in paths] + ["https://h.test/%2F" + p.lstrip("/") for p in paths] \
            + ["h.test" + p for p in paths]
        records = [rec(1)]
        for i, url in enumerate(urls):
            records += [rec(10 * i + 2, url), rec(10 * i + 3, {"a": [url], url: 1}), rec(10 * i + 4, limitations=[url]),
                        rec(10 * i + 5, limitations=["see " + url]), rec(10 * i + 6, authority=url),
                        rec(10 * i + 7, operation="op", subject={"name": "n"},
                            locations=[{"kind": "address", "address": url}])]
        self.rea(records, [{"unknown_id": f"u{i}", "question": "what is " + url + " for"} for i, url in enumerate(urls)]
                 + [{"unknown_id": url, "question": "q"} for url in urls])
        self.assertNoFolderDecoded()
        literals = "".join('a("%s");\n' % u for u in urls[:len(paths)] + ["/api" + p for p in paths])
        links = "".join(intent('<data android:scheme="s" android:host="h" android:pathPrefix="%s"/>' % p)
                        for p in paths)
        self.tree("jadx", {"sources/a.java": literals, "resources/AndroidManifest.xml": manifest(
            '<application><activity android:name=".A">%s</activity></application>' % links)})
        self.assertNoFolderDecoded()
        steps = [step(i, "click", target=u, screen="on " + u) for i, u in enumerate(urls)]
        steps += [step(1000 + i, "navigate", url=u) for i, u in enumerate(urls[:len(paths)])]
        steps.append(step(2000, requests=[request(u, requestShape={u: 1}) for u in urls]
                          + [request("https://h.test/q?%s=1" % u) for u in paths]))
        har = {"log": {"entries": [{"request": {"method": "GET", "url": u}, "response": {"status": 200}}
                                   for u in urls[:len(paths)]]}}
        self.cap(steps, har=har)
        self.assertNoFolderDecoded()

    def test_a_record_beside_one_with_a_folder_is_kept(self):
        url = "https://h.test" + encoded(self.planted()[0].rsplit("/build/x", 1)[0]) + "/build/x"
        _, records = self.rea([rec(1, {"u": url, "v": "https://h.test/fine"})])
        self.assertEqual(records[0]["data"]["result"], {"u": "<path>", "v": "https://h.test/fine"})
        _, records = self.cap([step(1, "click", target=url, screen="Home")])
        got = by_kind(records)
        self.assertEqual(list(got["flow.screen"]), ["Home"])
        self.assertEqual(got["flow.step"]["1 click"]["limitations"], [capture.NO_LABEL])
        self.assertNoFolderDecoded()


LONG_ROUTES = ("getUserNotificationSettings", "deleteUserNotificationSettings", "notification-preferences",
               "subscription-management", "password-reset-confirmation", "organization_memberships",
               "createPaymentIntentForOrder", "account-recovery-questions", "updateShippingAddressBook",
               "two_factor_authentication", "workspaceInvitationAcceptance", "exportTransactionHistory",
               "resendEmailVerification")


def random_tokens(length, count, alphabet):
    """Made-up tokens, the same on every run."""
    rng = random.Random(f"{length} {len(alphabet)}")
    return ["".join(rng.choice(alphabet) for _ in range(length)) for _ in range(count)]


class LongNameTest(Project):
    """Endpoint names are kept; tokens are not."""

    def test_long_route_names_are_kept(self):
        literals = "".join('x("/api/%s");\n' % n for n in LONG_ROUTES)
        _, records = self.tree("jadx", {"sources/a.java": literals})
        got = by_kind(records)["mobile.endpoint"]
        self.assertEqual(sorted(got), sorted("/api/" + n for n in LONG_ROUTES))
        self.assertEqual({r["coverage"] for r in got.values()}, {"complete"})
        _, records = self.rea([rec(1, ["https://h.test/v1/" + n for n in LONG_ROUTES[:4]])])
        self.assertEqual(records[0]["data"]["result"], ["https://h.test/v1/" + n for n in LONG_ROUTES[:4]])

    def test_random_tokens_are_found(self):
        base62 = string.ascii_letters + string.digits
        for alphabet in (base62, base62 + "-_"):
            for length in (24, 32, 43, 68):
                with self.subTest(length=length, alphabet=len(alphabet)):
                    tokens = random_tokens(length, 2000, alphabet)
                    self.assertGreaterEqual(sum(map(importers.secret_segment, tokens)), 1980)
        for name in LONG_ROUTES + tuple("v2." + n + ".json" for n in LONG_ROUTES):
            self.assertFalse(importers.secret_segment(name), name)

    def test_two_literals_under_one_key_are_partial(self):
        one, two = random_tokens(32, 2, string.ascii_letters + string.digits)
        _, records = self.tree("jadx", {"sources/a.java": 'a("/api/o/%s"); b("/api/o/%s"); c("/api/u/7");\n' % (one, two),
                                        "sources/b.java": 'c("/api/w/1"); d("/api/u/7/");\n',
                                        "sources/c.java": 'e("/api/w/2");\n'})
        got = [(r["key"], r["source"]["path"], r["coverage"], importers.SHARED in r["limitations"])
               for r in records if r["kind"] == "mobile.endpoint"]
        self.assertEqual(sorted(got), [("/api/o/{id}", "sources/a.java", "partial", True),
                                       ("/api/u/{id}", "sources/a.java", "complete", False),
                                       ("/api/u/{id}", "sources/b.java", "complete", False),
                                       ("/api/w/{id}", "sources/b.java", "partial", True),
                                       ("/api/w/{id}", "sources/c.java", "partial", True)])
        self.assertEqual(found_in(self.stored()), [])


class SeparatorTest(Project):
    """A typed value that the page shows with other separators (M3)."""

    def test_it_is_found_without_them(self):
        card, phone, mobile = "4111" + "1111" * 3, "0171" + "1234567", "+49 171 " + "7654321"
        name = "John Smith Berlin"
        steps = [step(i, "type", target=f"f{i}", value=v) for i, v in enumerate((card, phone, mobile, name))]
        shown = ["4111 1111 1111 1111", "4111-1111-1111-1111", "0171 1234567", "(0171) 123-45.67", "+491717654321",
                 "john-smith-berlin", "john_smith berlin", "JohnSmithBerlin"]
        for i, text in enumerate(shown):
            steps.append(step(10 + i, "click", target="ok " + text + " now", screen=f"Pay with {text}"))
        urls = ["https://a.test/card/4111-1111-1111-1111/x", "https://a.test/tel/+491717654321",
                "https://a.test/p/john-smith-berlin/x", "https://a.test/c/4111/1111/1111/1111/y",
                "https://a.test/q?john_smith_berlin=1"]
        steps.append(step(50, requests=[request(u, requestShape={"john.smith.berlin": 1}) for u in urls]))
        steps += [step(60 + i, "navigate", url=u) for i, u in enumerate(urls)]
        _, records = self.cap(steps)
        bare = re.sub(r"[^a-z0-9\n]", "", self.stored().lower())
        for value in (card, phone, mobile, name):
            self.assertNotIn(re.sub(r"[^a-z0-9]", "", value.lower()), bare)
        got = by_kind(records)
        self.assertEqual(got["flow.step"]["10 click ok <typed:19 chars> now"]["data"]["screen"],
                         "Pay with <typed:19 chars>")
        self.assertIn("GET a.test/p/{id}/x", got["web.endpoint"])

    def test_a_short_value_keeps_its_separators(self):
        _, records = self.cap([step(1, "type", target="f", value="ab-cd"), step(2, "click", target="ab cd and abcd")])
        self.assertEqual(sorted(r["key"] for r in records if r["key"].startswith("2 ")), ["2 click ab cd and abcd"])


class RouteInResultTest(Project):
    """A route of a rea result is what the import is for (S1)."""

    def test_a_route_is_kept_as_its_template(self):
        result = {"method": "GET", "path": "/api/orders", "other": "/api/orders/17?x=1#y",
                  "v": "/v1/getUserNotificationSettings", "disk": "/opt/thing/file", "spaced": "/api/a b"}
        _, records = self.rea([rec(1, result)])
        self.assertEqual(records[0]["data"]["result"], {
            "method": "GET", "path": "/api/orders", "other": "/api/orders/{id}",
            "v": "/v1/getUserNotificationSettings", "disk": "<text:%d chars>" % len(result["disk"]),
            "spaced": "<text:8 chars>"})

    def test_a_route_that_holds_a_folder_or_a_secret_is_not_kept(self):
        with mock.patch.object(evidence, "known_folders", lambda *a: tuple(evidence.path_forms("/api/12345/app"))):
            _, records = self.rea([rec(1, ["/api/12345/app/x", "/api/password=abc"])])
        self.assertEqual(records[0]["data"]["result"], ["<path>", "<text:17 chars>"])


class CredentialBesideTest(Project):
    """A value that a name beside it makes a credential (S2)."""

    def test_in_every_shape_it_takes(self):
        pw = PASSWORD
        shapes = [{"Name": "password", "Value": pw}, {"header": "Authorization", "value": pw},
                  {"id": "password", "value": pw}, {"Field": "secret", "value": pw}, {"param": "token", "Val": pw},
                  {"key": "password", "val": pw}, ["--password", pw], ["password", pw], ["mysql", "-u", "a:" + pw, "db"],
                  ["run", "--password", pw, "x"], {"headers": [["Authorization", pw]]}, {"headers": [["X-Custom", pw]]},
                  {"headers": {"X-Custom": pw}}, {"cookies": [pw]}, {"headers": pw}, {"Cookies": [{"name": "a", "v": pw}]},
                  {"request": {"headers": {"a": {"b": pw}}}}]
        shapes += [{word: pw} for word in ("bearer", "jwt", "pw", "psk", "totp", "creds", "csrf", "sig", "signature",
                                           "access_key", "AccessKeyId", "signingKey", "encryptionKey", "dbpass",
                                           "userpass")]
        _, records = self.rea([rec(i, shape) for i, shape in enumerate(shapes)])
        self.assertEqual(len(records), len(shapes))
        for record in records:
            self.assertNotIn(PASSWORD, json.dumps(record), record["claim"])

    def test_the_names_stay(self):
        result = {"headers": [["Accept", "x"], {"name": "Host", "value": "y"}], "pair": ["width", "height"],
                  "darkMode": True, "list": ["a", "b", "c"]}
        _, records = self.rea([rec(1, result)])
        self.assertEqual(records[0]["data"]["result"], {
            "headers": [["Accept", "<redacted>"], {"name": "Host", "value": "<redacted>"}],
            "pair": ["width", "height"], "darkMode": True, "list": ["a", "b", "c"]})


class FreeTextTest(Project):
    """The sentences of limitations and unknown questions (S3)."""

    def test_what_follows_a_credential_is_hidden(self):
        pw = PASSWORD
        lines = ["curl -u bob:" + pw + " https://h.test/", "mysql -u root -p" + pw, "tool --password " + pw,
                 "--auth-token=" + pw, "send Bearer " + pw, "Basic " + pw, "The Password is " + pw,
                 "password\n" + pw, "access_key=" + pw, "pw=" + pw, "totp: " + pw, "jwt is " + pw]
        _, records = self.rea([rec(i, limitations=[x]) for i, x in enumerate(lines)],
                              [{"unknown_id": f"u{i}", "question": x} for i, x in enumerate(lines)])
        for record in records:
            text = json.dumps(record)
            self.assertNotIn(pw, text)
            self.assertNotIn(pw[8:], text)

    def test_a_token_or_an_address_left_over_takes_the_whole_sentence(self):
        token = random_tokens(32, 1, string.ascii_letters + string.digits)[0]
        lines = ["the value " + token + " was seen", "ask " + EMAIL + " about it", "plain words stay as they are",
                 "see https://h.test/o/" + token + " for more"]
        _, records = self.rea([rec(1, limitations=lines)])
        kept = records[0]["limitations"]
        self.assertEqual(kept[2], "plain words stay as they are")
        self.assertEqual(kept[3], "see https://h.test/o/{id} for more")
        self.assertEqual(kept[0], "<text:%d chars>" % len(lines[0]))
        self.assertNotIn(token, self.stored())
        self.assertNotIn(EMAIL, self.stored())


class NameFieldTest(Project):
    """Fields of a rea record that should be names (S4)."""

    def test_a_value_that_is_no_name_is_left_out_and_said(self):
        bad = "password " + PASSWORD
        _, records = self.rea([rec(1, evidence_id=bad, authority=bad, provider={"name": bad, "version": bad},
                                   locations=[{"kind": "address", "address": bad}]),
                               rec(2, authority="static", provider={"name": "rizin", "version": "1.2"},
                                   locations=[{"kind": "address", "address": "0x1000"}])],
                              [{"unknown_id": "u", "question": "q", "status": bad, "severity": bad},
                               {"unknown_id": "v", "question": "q", "status": "open", "severity": "high"}])
        got = by_kind(records)
        one, two = got["rea.list-strings"]["list_strings:Acme.apk"], got["rea.list-strings"]["list_strings:0x1000"]
        self.assertEqual(one["data"]["rea"], {"id": None, "operation": "list_strings", "authority": None,
                                              "provider": None})
        self.assertNotIn("address", one["data"])
        self.assertIn(importers.NOT_A_NAME, one["limitations"])
        self.assertEqual(two["data"]["rea"]["provider"], "rizin 1.2")
        self.assertNotIn(importers.NOT_A_NAME, two["limitations"])
        first, second = got["rea.unknown"]["u"], got["rea.unknown"]["v"]
        self.assertEqual((first["data"], second["data"]), ({"severity": None, "status": None},
                                                          {"severity": "high", "status": "open"}))
        self.assertIn(importers.NOT_A_NAME, first["limitations"])
        self.assertNotIn(importers.NOT_A_NAME, second["limitations"])
        self.assertNotIn(PASSWORD, self.stored())


class CommonWordTest(Project):
    """A typed value that is a common word changes keys: the records say so (S5)."""

    def test_the_records_it_touched_are_partial(self):
        urls = ["https://a.test/api/users", "https://a.test/api/user-roles", "https://a.test/api/superusers"]
        steps = [step(1, "type", target="search box", value="users"),
                 step(2, "click", target="all users", screen="list of users", requests=[
                     request(u) for u in urls] + [request("https://a.test/k", responseShape={"users": 1})]),
                 step(3, "navigate", url=urls[0]), step(4, "click", target="other")]
        _, records = self.cap(steps, har={"log": {"entries": [
            {"request": {"method": "GET", "url": "https://a.test/har/users"}, "response": {"status": 200}}]}})
        got = by_kind(records)
        flows = {r["key"].split()[0]: r for r in got["flow.step"].values()}
        for n in ("2", "3"):
            self.assertEqual(flows[n]["coverage"], "partial", n)
            self.assertIn(capture.TYPED_PART, flows[n]["limitations"])
        self.assertNotIn(capture.TYPED_PART, flows["4"]["limitations"])
        for key in ("GET a.test/api/{id}", "GET a.test/har/{id}"):
            self.assertEqual(got["web.endpoint"][key]["coverage"], "partial", key)
            self.assertIn(capture.TYPED_PART, got["web.endpoint"][key]["limitations"])
        shape = got["web.payload-shape"]["GET a.test/k response"]
        self.assertEqual((shape["coverage"], shape["limitations"]), ("partial", [capture.TYPED_PART]))
        screen = got["flow.screen"]["list of <typed:5 chars>"]
        self.assertEqual((screen["coverage"], screen["limitations"]), ("partial", [capture.TYPED_PART]))


class FreeKeyTest(Project):
    """A numbered key never takes one that is taken (S6)."""

    def test_every_record_keeps_its_own_key(self):
        def at(n, name):
            return rec(n, subject={"name": name}, locations=[])

        _, records = self.rea([at(1, "x"), at(2, "x"), at(3, "x#2"), at(4, "x")],
                              [{"unknown_id": u, "question": "q"} for u in ("u", "u", "u#2", "u")])
        got = by_kind(records)
        self.assertEqual(sorted(got["rea.list-strings"]),
                         ["list_strings:x", "list_strings:x#2", "list_strings:x#2#2", "list_strings:x#3"])
        self.assertEqual(sorted(got["rea.unknown"]), ["u", "u#2", "u#2#2", "u#3"])


class TokenInSegmentTest(Project):
    """A token with something beside it in one path segment (S7)."""

    def test_it_is_found_everywhere(self):
        a, b = random_tokens(24, 2, string.ascii_letters + string.digits)
        segments = [a + ".json", a + "=", a + "~", "key:" + a, b[:17] + "." + b[7:23]]
        urls = ["https://h.test/f/" + s for s in segments]
        self.tree("jadx", {"sources/a.java": "".join('x("%s"); y("/api/%s");\n' % (u, s) for u, s in zip(urls, segments))})
        self.rea([rec(1, urls, limitations=urls)], [{"unknown_id": "u", "question": " ".join(urls)}])
        self.cap([step(1, "click", target=urls[0], requests=[request(u) for u in urls])])
        for token in (a, b[:17], b[7:23]):
            self.assertNotIn(token, self.stored())


class BareUrlTest(Project):
    """A URL written without its scheme (S8)."""

    def test_its_token_is_taken_out(self):
        token = random_tokens(24, 1, string.ascii_letters + string.digits)[0]
        url = "hooks.slack.com/services/T0000AAAA/B0000BBBB/" + token
        _, records = self.cap([step(1, "click", target="open " + url, screen=url + " page")])
        screen = "hooks.slack.com/services/T0000AAAA/B0000BBBB/{id}"
        got = by_kind(records)
        self.assertEqual(list(got["flow.screen"]), [screen + " page"])
        self.assertIn(capture.REPLACED_LABEL, got["flow.step"]["1 click open " + screen]["limitations"])
        _, records = self.rea([rec(1, limitations=["post to " + url + " daily"])])
        self.assertEqual(records[0]["limitations"][0], "post to " + screen + " daily")
        self.assertNotIn(token, self.stored())

    def test_its_folder_is_asked_about(self):
        with mock.patch.object(evidence, "known_folders", lambda *a: tuple(evidence.path_forms("/srv/12345/app"))):
            _, records = self.cap([step(1, "click", screen="h.test/srv/12345/app/x")])
            self.assertEqual(by_kind(records).get("flow.screen"), None)
            _, records = self.rea([rec(1, limitations=["at h.test/srv/12345/app/x now"])])
        self.assertNotIn("12345", self.stored())


class BoxByBoxTest(Project):
    """Values typed into several fields of one screen (S9)."""

    def test_a_code_typed_box_by_box(self):
        code = "48" + "2913"
        steps = []
        for i, digit in enumerate(code):
            steps += [step(10 * i, "click", target=f"box {i}", screen="Verify"),
                      step(10 * i + 1, "type", target=f"box {i}", value=digit, screen="Verify")]
        steps.append(step(90, "click", target="code " + code, screen="Verify"))
        self.cap(steps)
        self.assertNotIn(code, self.stored())

    def test_two_short_names(self):
        steps = [step(1, "type", target="first", value="Kim"), step(2, "click", target="last field"),
                 step(3, "type", target="last", value="Lee"), step(4, "type", target="more", value="other"),
                 step(5, "click", target="hello Kim Lee")]
        _, records = self.cap(steps)
        self.assertNotIn("Kim Lee", self.stored())
        self.assertIn("5 click hello <typed:7 chars>", by_kind(records)["flow.step"])

    def test_another_screen_starts_anew(self):
        steps = [step(1, "type", target="a", value="ab", screen="One"), step(2, "click", screen="Two"),
                 step(3, "type", target="b", value="cd", screen="Two"), step(4, "click", target="abcd", screen="Two")]
        _, records = self.cap(steps)
        self.assertIn("4 click abcd", by_kind(records)["flow.step"])


class SurvivorTest(Project):
    """Guards the second review's mutants showed to be untested."""

    def test_a_folder_with_an_id_in_it_is_asked_about_before_the_path_is_templated(self):
        with mock.patch.object(evidence, "known_folders", lambda *a: tuple(evidence.path_forms("/srv/12345/app"))):
            _, records = self.cap([step(1, requests=[request("https://h.test/srv/12345/app/x")])])
        self.assertEqual([r["key"] for r in records if r["kind"] == "web.endpoint"], [])

    def test_a_url_is_no_location_path(self):
        _, records = self.rea([rec(1, locations=[{"kind": "artifact-path", "path": "ab:" + "//h.test/a.js"}])])
        self.assertIsNone(records[0]["source"]["path"])
        self.assertIn("a location path was not a path inside the artifact; not stored", records[0]["limitations"])

    def test_a_parameter_of_a_manifest_path_is_dropped(self):
        body = '<application><activity android:name=".A">%s</activity></application>' % intent(
            '<data android:scheme="s" android:host="h" android:pathPrefix="/a;session=Zz91"/>')
        _, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(body)})
        self.assertEqual(list(by_kind(records)["mobile.deeplink"]), ["s://h/a"])
        self.assertNotIn("Zz91", self.stored())


class RoundTwoMutantTest(Project):
    """Guards of the second round that single-line mutants showed to be untested."""

    def test_the_free_text_rules_with_a_password_that_is_no_token(self):
        pw = "hunter" + "2x"
        lines = {"tool --password " + pw + " now": "tool --password <redacted>",
                 "curl -u bob:" + pw + " url": "curl -u <redacted>",
                 "mysql -p" + pw + " db": "mysql -p<redacted>",
                 "mysql -p " + pw: "mysql -p <redacted>",
                 "send Bearer " + pw + " along": "send Bearer <redacted>",
                 "the password is " + pw: "the password is <redacted>",
                 "password\n" + pw + "\nrest": "password <redacted> rest",
                 "a password was asked": "a password was asked",
                 "run -u now": "run -u now", "password:": "password:"}
        _, records = self.rea([rec(i, limitations=[x]) for i, x in enumerate(lines)])
        got = {r["key"]: r["limitations"][0] for r in records}
        self.assertEqual([got[f"list_strings:{i}"] for i in range(len(lines))], list(lines.values()))

    def test_a_very_long_text_is_not_read(self):
        long = "word " * 20000
        _, records = self.rea([rec(1, [long], limitations=[long], evidence_id=long)],
                              [{"unknown_id": "u", "question": long}])
        got = by_kind(records)
        record = got["rea.list-strings"]["list_strings:1"]
        self.assertEqual((record["data"]["result"], record["limitations"][0]),
                         (["<long text not stored>"], "<long text not stored>"))
        self.assertEqual(got["rea.unknown"]["u"]["claim"], "<long text not stored>")

    def test_a_hidden_value_is_said(self):
        for result in (["--password", "x1"], {"headers": {"a": "x1"}}, {"n": int("9" * 40)}, {"token": "x1"}):
            with self.subTest(result=str(result)[:30]):
                _, records = self.rea([rec(1, result)])
                self.assertIn(importers.REPLACED, records[0]["limitations"])

    def test_a_refused_record_is_noted_by_every_lane(self):
        def only(value, forms):
            return value in ("zzfolder", "s://zz/folder", "1 click a")  # whole keys: nothing asks before the guard

        with mock.patch.object(importers, "names_machine", only), mock.patch.object(capture, "names_machine", only):
            studies = [self.rea([rec(1, subject={"name": "zzfolder"}, locations=[])])[0],
                       self.tree("jadx", {"resources/AndroidManifest.xml": manifest(
                           '<application><activity android:name=".A">%s</activity></application>' % intent(
                               '<data android:scheme="s" android:host="zz" android:path="/folder"/>'))})[0],
                       self.cap([step(1, "click", target="a", requests=[request("https://a.test/x")])])[0]]
        for study in studies:
            self.assertIn("not stored: a value names a folder", " ".join(study["coverage"]["notes"]))

    def test_six_letters_and_digits_are_enough_to_look_without_separators(self):
        _, records = self.cap([step(1, "type", value="ab-cd-ef"), step(2, "click", target="see abcdef")])
        self.assertNotIn("abcdef", self.stored())

    def test_joined_pairs_do_not_count_as_typed_values(self):
        steps = [step(i, "type", target=f"f{i}", value=f"value{i:04d}") for i in range(400)]
        _, records = self.cap(steps + [step(900, "click", target="kept label")])
        self.assertIn("900 click kept label", by_kind(records)["flow.step"])


ANY_ID = "7439" + "79915630"
MODULES = (capture, importers)


def every_byte(text):
    """text with every character that is no letter or digit percent encoded."""
    return "".join(c if c.isalnum() else "".join("%%%02X" % b for b in c.encode()) for c in text)


class FolderInEveryFormTest(Project):
    """The folder question is asked on the text as given, decoded and as stored (third review, M1)."""

    FOLDERS = ("/srv/" + ANY_ID + "/secretproj", "D:/work/" + ANY_ID + "/secretproj", "/srv/" + "ab12" * 6 + "/secretproj",
               "/srv/build/secretproj")

    def setUp(self):
        super().setUp()
        known = tuple(f for x in self.FOLDERS for f in evidence.path_forms(x))
        patch = mock.patch.object(evidence, "known_folders", lambda *a: known)
        patch.start()
        self.addCleanup(patch.stop)

    def spelled(self):
        for folder in self.FOLDERS:
            path = "/d" + folder[2:] if folder[1] == ":" else folder
            yield from (path, path.replace("wor", "%77or").replace("srv", "s%72v"), path.replace("/", "%2F"),
                        path.replace("/", "%25252F"))

    def texts(self):
        for path in self.spelled():
            yield from ("https://h.test" + path + "/x", "h.test" + path + "/x", "h.test/" + path + "/x",
                        "https://h.test/" + path + "/x", "see h.test:80//" + path + "/x now")

    def assertGone(self):
        self.assertNotIn("secretproj", self.stored())

    def test_in_a_rea_bundle(self):
        texts = list(self.texts())
        _, records = self.rea([rec(i, {"v": x, x: 1}, limitations=[x], authority=x, locations=[
            {"kind": "artifact-path", "path": x}, {"kind": "address", "address": x}]) for i, x in enumerate(texts)],
            [{"unknown_id": x, "question": "q"} for x in texts] + [{"unknown_id": "u", "question": x} for x in texts])
        self.assertGone()
        got = by_kind(records)
        self.assertEqual(len(got["rea.list-strings"]), len(texts))  # the records themselves are kept
        self.assertEqual(len(got["rea.unknown"]), 2 * len(texts))
        for r in got["rea.list-strings"].values():
            self.assertEqual(r["limitations"][0], "<path>")

    def test_in_source_code_and_its_excerpt(self):
        texts = [x for x in self.texts() if x.startswith("https")]
        code = "".join('a("%s"); b("/api/ok%d"); c("/api%s/x");\n' % (x, i, p)
                       for i, (x, p) in enumerate(zip(texts, list(self.spelled()) * 2)) if "/d/" not in p)
        study, records = self.tree("jadx", {"sources/a.java": code})
        self.assertIn("mobile.endpoint", by_kind(records))
        for r in records:
            if r["kind"] == "mobile.endpoint" and not r["key"].startswith("/api"):
                self.fail(r["key"])
            if r["source"]["excerpt"]:
                self.assertNotIn("h.test", r["source"]["excerpt"])
        self.assertTrue(any("named a folder of this machine" in n for n in study["coverage"]["notes"]))

    def test_in_a_manifest(self):
        for path in self.spelled():
            _, records = self.tree("jadx", {"resources/AndroidManifest.xml": manifest(
                '<application><activity android:name=".A">%s</activity></application>'
                % intent('<data android:scheme="s" android:host="h" android:pathPrefix="%s/x"/>' % path),
                'package="com.x" android:versionName="%s"' % path)})
            self.assertEqual(by_kind(records)["mobile.package"]["com.x"]["coverage"], "partial", path)
        self.assertGone()

    def test_in_a_capture(self):
        texts = list(self.texts())
        steps = [step(0, "type", target="job", value=ANY_ID)]  # typed: the marker would hide a part of the folder
        steps += [step(i, "click", target=x, screen="on " + x) for i, x in enumerate(texts, 1)]
        steps += [step(1000 + i, "navigate", url=x) for i, x in enumerate(texts) if x.startswith("https")]
        steps.append(step(2000, "observe", target="fine", requests=[
            request(x, requestShape={x: 1}) for x in texts if x.startswith("https")]
            + [request("https://h.test/q?%s=1" % x) for x in self.spelled()]))
        har = {"log": {"entries": [{"request": {"method": "GET", "url": x}, "response": {"status": 200}}
                                   for x in texts if x.startswith("https")]}}
        _, records = self.cap(steps, har=har)
        self.assertGone()
        self.assertEqual({k for k in by_kind(records)["web.endpoint"]}, {"GET h.test/q"})

    def test_a_host_and_the_slashes_after_it_are_taken_away_together(self):
        known = tuple(evidence.path_forms("/srv/build/secretproj"))
        for module in MODULES:
            for text in ("h.test//srv/build/secretproj/x", "https://h.test//srv/build/secretproj",
                         "h.test:8080///srv/build/secretproj/x"):
                self.assertTrue(module.names_machine(text, known), text)
            for text in ("h.test/srv/build/other", "src/srv/build/secretproj", "h.test//srv/build"):
                self.assertFalse(module.names_machine(text, known), text)


class CredentialInEveryFormTest(Project):
    """The credential rules are asked on every decoding and on what is stored (third review, M2)."""

    def forms(self):
        yield from ("password%3D" + PW, "password%253D" + PW, "password%3A" + PW, "token%25253D" + PW, "pin%3A" + PW,
                    "bob%3A" + PW + "%40x", "pass%77ord%3D" + PW, "passw\uff4frd%3D" + PW, "password%EF%BC%9D" + PW,
                    "password%252525252525252525253D" + PW)
        for name in ("slack", "stripe-live", "jwt"):
            yield every_byte(HIDDEN[name])

    def assertGone(self):
        text = self.stored()
        for _ in range(8):
            for value in (PW, HIDDEN["slack"], HIDDEN["stripe-live"], HIDDEN["jwt"]):
                self.assertNotIn(value, text)
            text = unquote(text)

    def test_in_a_capture(self):
        for form in self.forms():
            with self.subTest(form=ascii(form)):
                url = "https://h.test/%s/x" % form
                _, records = self.cap([step(1, "navigate", url=url, screen=form, requests=[
                    request(url), request("https://h.test/q?" + form.replace("%", "%25") + "=1"),
                    request("https://h.test/s", responseShape={form: 1, "ok": 1})]),
                    step(2, "click", target="see h.test/" + form, screen="at " + url)],
                    har={"log": {"entries": [{"request": {"method": "GET", "url": url}, "response": {"status": 200}}]}})
                self.assertGone()
                got = by_kind(records)
                # one that is still encoded after five rounds is no URL that can be read safely
                read = [] if "2525252525" in form else ["GET h.test/{id}/x"]
                self.assertEqual(sorted(got["web.endpoint"]), ["GET h.test/q", "GET h.test/s"] + read)
                for r in records:
                    if r["kind"] != "secret.embedded" and r["key"] != "GET h.test/s":  # its shape is
                        self.assertEqual(r["coverage"], "partial", r["key"])

    def test_a_name_and_its_value_in_two_segments(self):
        url = "https://h.test/password%3D/" + PW
        _, records = self.cap([step(1, requests=[request(url)])])
        self.assertEqual([r["coverage"] for r in records if r["kind"] == "web.endpoint"], ["partial"])
        self.rea([rec(1, [url], limitations=[url])])
        self.tree("jadx", {"sources/a.java": 'a("%s");\n' % url})
        self.assertGone()

    def test_an_access_key_and_what_stands_beside_it(self):
        self.cap([step(1, requests=[request("https://h.test/s/" + HIDDEN["aws-key"] + "%3A" + PW + "/x")])])
        self.assertGone()

    def test_in_source_code_and_a_manifest(self):
        for form in self.forms():
            with self.subTest(form=ascii(form)):
                study, records = self.tree("jadx", {
                    "sources/a.java": 'a("https://h.test/%s/x"); b("/api/%s"); c("/api/ok");\n' % (form, form),
                    "resources/AndroidManifest.xml": manifest(
                        '<application><activity android:name=".A">%s</activity></application>'
                        % intent('<data android:scheme="s" android:host="h" android:path="/%s"/>' % form))})
                self.assertGone()
                got = by_kind(records)
                self.assertEqual(list(got["mobile.endpoint"]), ["/api/ok"])
                self.assertNotIn("mobile.deeplink", got)
                self.assertIn("2 literals or names held a credential-like string and were not recorded",
                              study["coverage"]["notes"])

    def test_in_a_rea_bundle(self):
        texts = []
        for form in self.forms():
            texts += [form, "https://h.test/%s/x" % form, "/api/" + form, "see " + form + " there", "h.test/" + form]
        self.rea([rec(i, {"v": x, x: 1, "name": x}, limitations=[x], authority=x, subject={"name": x.split("/")[-1]},
                      locations=[{"kind": "artifact-path", "path": x}]) for i, x in enumerate(texts)]
                 + [rec(900 + i, operation=x) for i, x in enumerate(texts)],
                 [{"unknown_id": x, "question": x} for x in texts])
        self.assertGone()

    def test_an_address_does_not_take_the_name_away_from_the_rest(self):
        text = "password%3Dbob" + "@x.test:" + PW
        self.rea([rec(1, limitations=[text])], [{"unknown_id": "u", "question": text}])
        self.cap([step(1, "click", target=text)])
        self.assertGone()

    def test_an_encoded_name_hides_its_value(self):
        self.rea([rec(1, {"%70assword": PW}), rec(2, ["%70assword", PW]), rec(3, {"name": "%70assword", "value": PW})])
        self.assertGone()

    def test_ordinary_texts_stay(self):
        kept = ["100%25 done + more", "a+b%20c", "see https://h.test/a?next=%2Fx%3Fa%3D1 now", "C++ and 50% off"]
        _, records = self.rea([rec(1, limitations=kept)])
        self.assertEqual(records[0]["limitations"][:4], [kept[0], kept[1], "see https://h.test/a now", kept[3]])
        _, records = self.cap([step(i, "click", target=x) for i, x in enumerate(("100%25 done + more", "C++ + 50% off"))]
                              + [step(9, requests=[request("https://h.test/a%20b/c+d/100%25")])])
        got = by_kind(records)
        self.assertEqual({r["coverage"] for r in records}, {"complete"})
        self.assertEqual(list(got["web.endpoint"]), ["GET h.test/a%20b/c+d/100%25"])


class RawTypedValueTest(Project):
    """Typed values are searched for before anything is masked (third review, M3)."""

    def test_a_value_that_holds_something_the_masks_take(self):
        for held in ("bob" + "@x.test", HIDDEN["aws-key"], HIDDEN["jwt"], HIDDEN["bearer"], "https://u:pw" + "@h.test/a"):
            for value in (held + " merger-9000", "merger-9000 " + held):
                with self.subTest(value=value[:20]):
                    path = value.replace("%", "%25").replace("/", "%2F").replace(" ", "%20").replace(":", "%3A")
                    url = "https://h.test/s/" + path + "/x"
                    _, records = self.cap([step(1, "type", target="search", value=value),
                                           step(2, "click", target="open " + value, screen="Results for " + value),
                                           step(3, "navigate", url=url, requests=[
                                               request(url), request("https://h.test/q?" + path + "=1"),
                                               request("https://h.test/k", requestShape={value: 1})])])
                    self.assertNotIn("merger", self.stored())
                    screen = by_kind(records)["flow.screen"][f"Results for <typed:{len(value)} chars>"]
                    self.assertEqual(screen["coverage"], "partial")

    def test_after_a_known_key_in_a_url(self):
        value = HIDDEN["aws-key"] + ":" + PW
        self.cap([step(1, "type", value=value), step(2, "navigate", url="https://h.test/s/" + value.replace(":", "%3A")
                                                     + "/x")])
        self.assertNotIn(PW, self.stored())

    def test_over_two_segments_of_which_one_is_an_address(self):
        value = "bob" + "@x.test/merger-9000"
        _, records = self.cap([step(1, "type", value=value), step(2, requests=[request("https://h.test/s/" + value)])])
        self.assertEqual(list(by_kind(records)["web.endpoint"]), ["GET h.test/s/{id}/{id}"])

    def test_a_typed_address_of_a_page(self):
        _, records = self.cap([step(1, "type", value="shop.test/orders"),
                               step(2, requests=[request("https://shop.test/orders"), request("https://shop.test/a")])])
        self.assertEqual(sorted(by_kind(records)["web.endpoint"]), ["GET shop.test/a", "GET {host}/{id}"])

    def test_what_templating_joins(self):
        _, records = self.cap([step(1, "type", value="ab/cd"), step(2, requests=[request("https://h.test/ab//cd")])])
        self.assertEqual(list(by_kind(records)["web.endpoint"]), ["GET h.test/{id}/{id}"])

    def test_a_secret_and_a_typed_value_side_by_side(self):
        _, records = self.cap([step(1, "type", value="hello"),
                               step(2, "click", target="hello " + HIDDEN["aws-key"] + " and bob" + "@x.test hello")])
        self.assertIn("2 click <typed:5 chars> <secret:aws-key> and ********** <typed:5 chars>",
                      by_kind(records)["flow.step"])

    def test_a_value_that_overlaps_a_secret_is_one_replacement(self):
        _, records = self.cap([step(1, "type", value="x bob"), step(2, "click", target="a x bob" + "@x.test end")])
        self.assertIn("2 click a <typed:12 chars> end", by_kind(records)["flow.step"])


class MergedScreenTest(Project):
    """Two screens that read alike once replaced are never one complete record (third review, M4)."""

    def test_the_record_says_how_many_it_stands_for(self):
        for labels in (("Profile of a" + "@x.test", "Profile of b" + "@y.test"), ("Open C:\\a\\x", "Open C:\\b\\y"),
                       ("password: abc", "password: def"), ("At https://h.test/a", "At https://h.test/b"),
                       ("Pay " + HIDDEN["aws-key"], "Pay " + HIDDEN["aws-key"][:-1] + "9"), ("z" * 210 + "a", "z" * 210 + "b")):
            with self.subTest(labels=labels[0][:20]):
                _, records = self.cap([step(1, "click", screen=labels[0]), step(2, "click", screen=labels[1]),
                                       step(3, "click", screen=labels[0]), step(4, "click", screen="Home")])
                got = by_kind(records)
                self.assertEqual(len(got["flow.screen"]), 2)
                self.assertEqual(got["flow.screen"].pop("Home")["coverage"], "complete")
                (screen,) = got["flow.screen"].values()
                self.assertEqual(screen["coverage"], "partial")
                self.assertIn(capture.ALIKE.format(2), screen["limitations"])
                if len(labels[0]) < 200:
                    self.assertEqual({r["coverage"] for r in got["flow.step"].values()}, {"partial", "complete"})
                    self.assertIn(capture.REPLACED_LABEL, got["flow.step"]["1 click"]["limitations"])

    def test_one_screen_seen_twice_is_one(self):
        _, records = self.cap([step(1, "click", screen="Home"), step(2, "click", screen=" Home ")])
        (screen,) = by_kind(records)["flow.screen"].values()
        self.assertEqual((screen["coverage"], screen["limitations"]), ("complete", []))

    def test_a_replaced_screen_alone_is_partial(self):
        _, records = self.cap([step(1, "click", screen="At https://h.test/a")])
        (screen,) = by_kind(records)["flow.screen"].values()
        self.assertEqual((screen["coverage"], screen["limitations"]), ("partial", [capture.REPLACED_LABEL]))

    def test_said_when_the_time_runs_out_too(self):
        real, calls = capture._step_requests, []

        def stopping(*args):
            calls.append(1)
            if len(calls) > 2:
                raise safety.Stop("time-limit")
            return real(*args)

        with mock.patch.object(capture, "_step_requests", stopping):
            _, records = self.cap([step(i, "click", screen="password: %d" % i) for i in range(5)])
        (screen,) = by_kind(records)["flow.screen"].values()
        self.assertIn(capture.ALIKE.format(2), screen["limitations"])

    def test_keys_that_are_cut_to_the_same_text(self):
        long = "https://h.test/" + "abc/" * 60
        _, records = self.cap([step(1, requests=[request(long + "one"), request(long + "two")])])
        (end,) = by_kind(records)["web.endpoint"].values()
        self.assertEqual(end["coverage"], "partial")
        self.assertIn(capture.ALIKE.format(2), end["limitations"])
        _, records = self.tree("jadx", {"sources/a.java": 'a("%sone"); b("%stwo");\n' % (long, long)})
        (end,) = by_kind(records)["mobile.endpoint"].values()
        self.assertEqual(end["coverage"], "partial")
        self.assertIn(importers.ALIKE.format(2), end["limitations"])


class IdAndOperationTest(Project):
    """unknown_id and operation follow the rules of the other fields (third review, M5)."""

    LINES = ("Bearer " + PW, "mysql -u root -p" + PW, "curl -u bob:" + PW + " https://h.test/", "Password is " + PW,
             "login Bearer " + PW, "password%20is%20" + PW, "tool --password " + PW)

    def test_an_unknown_id(self):
        _, records = self.rea([], [{"unknown_id": x, "question": "q"} for x in self.LINES]
                              + [{"unknown_id": "u-1", "question": "q"}])
        self.assertEqual(len(records), len(self.LINES) + 1)
        self.assertIn("u-1", by_kind(records)["rea.unknown"])
        self.assertNotIn(PW, self.stored())

    def test_an_operation(self):
        study, records = self.rea([rec(i, operation=x) for i, x in enumerate(self.LINES)]
                                  + [rec(90, operation=" list_strings "), rec(91, operation="a.b-c")])
        self.assertEqual(sorted(r["key"] for r in records), ["a.b-c:91", "list_strings:90"])
        self.assertNotIn(PW, self.stored())
        self.assertNotIn(PW, "".join(r["kind"] for r in records))
        self.assertIn("%d records were skipped: their operation is not a name that can be stored" % len(self.LINES),
                      study["coverage"]["notes"])


class LearningCostTest(Project):
    """Learning the typed values costs their length, and leaves time for the records (third review, S3)."""

    def flow(self, budget=None):
        em = mock.Mock()
        em.budget = budget or safety.Budget()
        return capture._Flow(em)

    def test_many_empty_values(self):
        started = time.monotonic()
        self.flow().learn([{"action": "type", "value": ""}] * 60000)
        self.assertLess(time.monotonic() - started, 20)

    def test_a_long_value_before_many_short_ones(self):
        import tracemalloc
        steps = [{"action": "type", "value": x} for x in ["a" * 16, "q" * 985] + ["v%05d" % i for i in range(20000)]]
        flow = self.flow()
        tracemalloc.start()
        try:
            flow.learn(steps)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 60 * 1024 * 1024)

    def test_when_the_time_runs_short_the_records_are_stored_as_templates(self):
        now = [0.0]
        real = capture._strings_of

        def slow(value, budget):
            now[0] += 1
            return real(value, budget)

        steps = [step(i, "type", target="field", value="value-%d" % i) for i in range(699)]
        steps.append(step(800, "type", target="field", value="Quince77"))
        steps.append(step(900, "click", target="Save", screen="Quince77", requests=[
            request("https://quince77.test/Quince77?Quince77=1", requestShape={"Quince77": 1})]))
        with mock.patch.object(capture, "_strings_of", slow):
            study, records = self.study(None, self.put("c.json", {"format": capture.FORMAT, "steps": steps}),
                                        clock=lambda: now[0])
        self.assertFalse(study["coverage"]["truncated"])
        self.assertIn(capture._COUNTED["unlearned"], study["coverage"]["notes"])
        got = by_kind(records)
        self.assertEqual(len(got["flow.step"]), 701)
        self.assertEqual({r["coverage"] for r in records}, {"partial"})
        self.assertIn(capture.UNLEARNED, got["web.endpoint"]["GET {host}/{id}"]["limitations"])
        self.assertNotIn("quince77", self.stored().lower())


class TrackedEndpointTest(Project):
    """What is kept to compare the literals of a study is bounded (third review, S4)."""

    def test_past_the_bound_the_records_say_so(self):
        files = {"sources/a%d.java" % n: "".join('x("/api/e%d");\n' % (10 * n + i) for i in range(10)) for n in range(3)}
        with mock.patch.object(importers, "TRACKED_MAX", 15):
            study, records = self.tree("jadx", files)
        got = [r for r in records if r["kind"] == "mobile.endpoint"]
        self.assertEqual(len(got), 30)
        left = [r for r in got if r["coverage"] == "partial"]
        self.assertEqual(len(left), 15)
        for r in left:
            self.assertIn(importers.UNCOMPARED, r["limitations"])
        self.assertTrue(any("for 15 more" in n for n in study["coverage"]["notes"]))

    def test_no_text_and_no_record_past_the_cap_is_held(self):
        states = []
        real = importers._Android.shared

        def spy(lane, em, state):
            states.append(state)
            return real(lane, em, state)

        files = {"sources/a%d.java" % n: "".join('x("/api/%s%d");\n' % ("long" * 100, 3000 * n + i) for i in range(3000))
                 for n in range(4)}
        with mock.patch.object(importers._Android, "shared", spy):
            self.tree("jadx", files)
        (state,) = states
        self.assertEqual(len(state["literals_of"]), 12000)
        self.assertTrue(all(type(x) is int for pair in state["literals_of"].items() for x in pair))
        self.assertLessEqual(len(state["endpoints"]), 8000)


class SharedGuardTest(unittest.TestCase):
    """The guards of the shared text rules, in both copies (survivors of the third review's mutants)."""

    def guard(self, module):
        em = mock.Mock()
        em.target.root, em.target.folders = "x", ()
        em.records = {}
        with mock.patch.object(evidence, "known_folders", lambda *a: tuple(evidence.path_forms("/srv/build/app"))):
            return module._Guard(em), em

    def test_emit_asks_every_field(self):
        folder = "/srv/build/app/x"
        for module in MODULES:
            for field, value in (("data", {"a": folder}), ("data", {folder: 1}), ("data", {"a": [{folder: 1}]}),
                                 ("limitations", [folder]), ("artifact", folder), ("path", folder)):
                with self.subTest(module=module.__name__, field=field):
                    guard, em = self.guard(module)
                    self.assertIsNone(guard.emit("a.b", "k", "c", **{field: value}))
                    self.assertEqual((guard.refused, em.emit.called), (1, False))
            for key, claim in ((folder, "c"), ("k", folder)):
                guard, em = self.guard(module)
                self.assertIsNone(guard.emit("a.b", key, claim))
            guard, em = self.guard(module)
            guard.emit("a.b", "k", "c", data={"a": "ok"}, limitations=["l"], artifact="a", path="p")
            self.assertTrue(em.emit.called)

    def test_a_token_that_shows_once_decoded(self):
        token = random_tokens(24, 1, string.ascii_letters + string.digits)[0]
        text = "h.test/a/" + token[:12] + "%" + "%02X" % ord(token[12]) + token[13:] + "/b"
        text = text.replace(token[1], "%" + "%02X" % ord(token[1]), 1)
        for module in MODULES:
            self.assertEqual(module.hide_url_tokens(text), "h.test/a/{id}/b")

    def test_where_a_token_begins(self):
        for module in MODULES:
            # 20 characters, not 24
            self.assertTrue(module._token("a1" * 10))
            self.assertFalse(module._token("a1" * 9 + "a"))
            # under 3.5 characters a piece: 24 in 7 pieces are, 28 in 8 are not, 32 in 8 are not
            self.assertTrue(module._token("abcd1234abcd1234abcd123a"))
            self.assertFalse(module._token("abcd-1234-abcd-1234-abcd"))
            self.assertFalse(module._token("abc-1234-abcd-1234-abc-1234"))
            # a quarter of the letters in the other case is strongly mixed, less is not
            self.assertTrue(module._token("AbbbAbbbAbbbAbbbAbbbbAbb".replace("bbb", "bb") + "AbbAbb"))
            self.assertFalse(module._token("Abbbbbbb-bb-bb-bb-bb-bb-bb-bb"))

    def test_each_rule_for_credentials_counts_by_itself(self):
        only = {"scrub": HIDDEN["stripe-live"], "mask": "?q=" + PW, "hide_assigned": "pin:4821"}
        for module in MODULES:
            for text in only.values():
                self.assertTrue(module.holds_credential(text), text)
                self.assertTrue(module.holds_credential(every_byte(text)), text)
                self.assertTrue(module.held_segment(every_byte(text)), text)
            self.assertEqual((jsscan.mask(only["scrub"]), module.hide_assigned(only["scrub"])), (only["scrub"],) * 2)
            self.assertEqual((safety.scrub(only["mask"])[1], module.hide_assigned(only["mask"])), ([], only["mask"]))
            self.assertEqual((safety.scrub(only["hide_assigned"])[1], jsscan.mask(only["hide_assigned"])),
                             ([], only["hide_assigned"]))
            for text in ("orders", "a+b", "100%25", "a%20b", "", "%", "%zz"):
                self.assertFalse(module.holds_credential(text), text)

    def test_a_route_with_either_kind_of_credential(self):
        for route in ("/api/pin:4821", "/api/a%3Fq%3D" + PW, "/api/bob" + "%40x.test:" + PW):
            self.assertIsNone(importers._route(route), route)

    def test_a_text_that_does_not_settle_answers_yes(self):
        deep = "a%" + "25" * 12 + "41"
        for module in MODULES:
            self.assertEqual(module.views(deep)[1], False)
            self.assertTrue(module.holds_credential(deep))
            self.assertTrue(module.hides_credential(deep))
            self.assertTrue(module.names_machine(deep, ()))
            self.assertEqual(module.views("a%252541"), (["a%252541", "a%2541", "a%41", "aA"], True))


class EachFormCountsTest(Project):
    """Each place and each form of the questions by itself (mutants of the third round)."""

    known = staticmethod(lambda *a: tuple(evidence.path_forms("/srv/" + ANY_ID + "/secret proj"))
                         + tuple(evidence.path_forms("/srv/build/secretproj"))
                         + tuple(evidence.path_forms("D:/work/build/secretproj")))

    def test_the_readings(self):
        for module in MODULES:
            self.assertIn("a b c", module.views("a+b%2Bc")[0])
            self.assertTrue(module.names_machine("https://h.test/srv/" + ANY_ID + "/secret+proj/x", self.known()))
            self.assertTrue(module.hides_credential("see " + every_byte(HIDDEN["slack"])))
            self.assertFalse(module.hides_credential("password=x a%20b"))  # shown as it is written: replaced in place

    def test_a_folder_that_shows_only_in_what_is_stored(self):
        url = "https://h.test/d;x=1/work/build/secretproj/x"
        cut = "x " * 138 + "/d/work/build/secretprojects/y"  # 300 characters end behind the folder's name
        with mock.patch.object(evidence, "known_folders", self.known):
            _, records = self.rea([rec(1, {"u": url, "v": "ok"}, limitations=[cut])])
            study, more = self.cap([step(1, requests=[
                request("https://h.test/srv;x=1/" + ANY_ID + "/secret%20proj/x"),
                request("https://h.test/s", requestShape={"/d/work/build/secretproj/x": 1, "ok": 1})])])
        self.assertEqual(records[0]["data"]["result"], {"u": "<path>", "v": "ok"})
        self.assertEqual(records[0]["limitations"][0], "<path>")
        got = by_kind(more)
        self.assertEqual(list(got["web.endpoint"]), ["GET h.test/s"])
        self.assertEqual(got["web.payload-shape"]["GET h.test/s request"]["data"]["shape"],
                         {"{id}": "number", "ok": "number"})
        self.assertIn("1 requests or navigate URLs named a folder of this machine and were left out",
                      study["coverage"]["notes"])

    def test_a_label_is_asked_about_once_more_as_it_is_stored(self):
        steps = [step(1, "type", value="hello"), step(2, "click", target="kept hello")]
        for name, answer in (("names_machine", lambda text, known: text == "kept <typed:5 chars>"),
                             ("holds_credential", lambda text, rules=(): text == "kept <typed:5 chars>")):
            with mock.patch.object(capture, name, answer):
                _, records = self.cap(steps)
            self.assertEqual(by_kind(records)["flow.step"]["2 click"]["limitations"][0], capture.NO_LABEL, name)

    def test_a_secret_that_is_gone_from_the_text_on_one_line(self):
        half = "\u00bd" * 12
        _, records = self.cap([step(1, "click", target="eyJ" + half + ".eyJ" + half + "." + half)])
        self.assertEqual(by_kind(records)["flow.step"]["1 click"]["limitations"], [capture.NO_LABEL])

    def test_what_a_flag_hides_after_many_line_breaks(self):
        self.rea([rec(1, limitations=["--password" + "\n" * 8 + PW])],
                 [{"unknown_id": "--password" + "\n" * 8 + PW, "question": "q"}])
        self.assertNotIn(PW, self.stored())

    def test_an_encoded_name_beside_an_address_in_a_subject(self):
        _, records = self.rea([rec(1, subject={"name": "password%3Dbob" + "@x.test:" + PW}, locations=[])])
        self.assertEqual(records[0]["source"]["artifact"], "<name not stored>")
        self.assertNotIn(PW, self.stored())

    def test_an_encoded_credential_costs_its_segment_only(self):
        _, records = self.rea([rec(1, ["https://h.test/password%3D" + PW + "/x"])])
        self.assertEqual(records[0]["data"]["result"], ["https://h.test/{id}/x"])

    def test_an_encoded_token_in_an_excerpt(self):
        token = random_tokens(24, 1, string.ascii_letters + string.digits)[0]
        shown = token[:10] + "".join("%%%02X" % ord(c) for c in token[10:14]) + token[14:]
        _, records = self.tree("jadx", {"sources/a.java": 'a("/api/%s/x");\n' % shown})
        (end,) = by_kind(records)["mobile.endpoint"].values()
        self.assertEqual(end["key"], "/api/{id}/x")
        self.assertNotIn(token, unquote(end["source"]["excerpt"]))

    def test_what_records_stand_for_is_kept_for_stored_records_only(self):
        for module in MODULES:
            em = mock.Mock()
            em.target.root, em.target.folders = "x", ()
            em.records = {i: {"coverage": "complete", "limitations": []} for i in range(9)}
            ids = iter([0, 0, 1, 2, 3])
            em.emit = lambda *a, **k: next(ids)
            guard = module._Guard(em)
            guard.room = 2
            for was in ("a", "b", "c", "d"):
                guard.emit("a.b", "k", "c", was=was)
                if was == "c":
                    del em.records[1]
            self.assertEqual(set(guard.stands), {0, 2})
            guard.emit("a.b", "k", "c", was="e")
            self.assertEqual(set(guard.stands), {0, 2, 3})
            guard.close()
            self.assertEqual(em.records[0], {"coverage": "partial", "limitations": [module.ALIKE.format(2)]})
            self.assertEqual(em.records[2], {"coverage": "complete", "limitations": []})


if __name__ == "__main__":
    unittest.main()
