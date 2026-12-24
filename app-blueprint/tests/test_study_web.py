"""W2-W: the web lane (study/web.py) and the JavaScript scanner (study/jsscan.py), contract 6.5.

Positive cases come from fixtures_text (built by another workstream from the same contract); the rest are hostile
inputs built here. Only this lane is used, so the tests hold whether the other study lanes exist or not. Every
secret-looking value is built from pieces."""
import ast
import base64
import json
import random
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import support as S

import fixtures_text as FT
from bp import evidence
from bp.study import engine, jsscan, safety, web
from test_study_core import isolated_launcher, leaks, machine_strings, worst_cases

OWN_SOURCES = [S.PACKAGE / "study" / "web.py", S.PACKAGE / "study" / "jsscan.py"]
LANE_FILES = {"study/web.py": OWN_SOURCES[0].read_text(encoding="utf-8"),
              "study/jsscan.py": OWN_SOURCES[1].read_text(encoding="utf-8")}
SUFFIX = {"har": ".har", "sourcemap": ".map", "bundle": ".js"}

# planted values: none of them may reach a stored file
EMAIL = "planted.person" + "@" + "mail.example.test"
PASSWORD = "Planted-" + "Passw0rd-zq81"
OPAQUE = "planted" + "opaque" + "7c1f9"                      # matches no secret pattern
SESSION = "planted" + "session" + "41d2"
PEM_LINES = ["MIIEplantedkeybodyline" + "0" * 20, "Zm9vplantedkeytail"]
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----\n" + "\n".join(PEM_LINES) + "\n-----END RSA " + "PRIVATE KEY-----"
TOKENS = [v for k, v in FT.SECRETS.items() if k not in ("private-key", "bearer")] + [FT.TOKEN]
PLANTED = [EMAIL, EMAIL.replace("@", "%40"), PASSWORD, OPAQUE, SESSION] + PEM_LINES + TOKENS


class Project(unittest.TestCase):
    """A planned project in a folder whose path has spaces and non-ASCII letters; targets lie outside it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bp web é ü "))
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
        record = engine.run_study(root, "web", target, study_id=sid or f"S-t{self.n}", own=True, lanes=[web], **kw)
        return record, evidence.load(root, record["id"])

    def stored(self, root=None):
        root = root or self.root
        return "\n".join(p.read_text(encoding="utf-8") for p in sorted((root / ".blueprint").rglob("*"))
                         if p.is_file())


def by_kind(records):
    out = {}
    for r in records:
        out.setdefault(r["kind"], {})[r["key"]] = r
    return out


class FixtureTest(Project):
    def assertFacts(self, records, facts):
        got = {}
        for r in records:
            got.setdefault(r["kind"], {}).setdefault(r["key"], []).append(r["data"])
        self.assertEqual({k: sorted(v) for k, v in got.items()}, {k: sorted(v) for k, v in facts["kinds"].items()})
        for kind, keys in facts["kinds"].items():
            for key, data in keys.items():
                self.assertIn(data, got[kind][key], f"{kind} {key}")

    def test_every_good_fixture_gives_exactly_its_facts(self):
        builders = {"a.har": FT.make_har, "a.map": FT.make_sourcemap, "a.js": FT.write_bundle,
                    "c.js": lambda p: FT.write_bundle(p, style="compact"), "e.js": FT.make_bundle_edge,
                    "h.js": FT.make_hermes_bundle}
        for name, build in builders.items():
            with self.subTest(fixture=name):
                path, facts = build(self.tmp / "in" / name)
                study, records = self.study(path)
                self.assertFacts(records, facts)
                self.assertEqual(study["coverage"]["skipped"], {})
                for value in facts.get("never_stored", []):
                    self.assertNotIn(value, self.stored())
                for r in records:
                    self.assertEqual((r["source"]["path"], r["source"]["digest"], r["by"].split("@")[0]),
                                     (".", study["target"]["digest"], "tool:web"))
                    self.assertEqual(r["basis"], "inferred" if r["kind"] == "web.flag" else "observed")
                    self.assertIn(r["kind"], web.KINDS)

    def test_a_saved_site(self):
        root, facts = FT.make_site(self.tmp / "in" / "site")
        _, records = self.study(root)
        got = {}
        for r in records:
            got.setdefault(r["source"]["path"], {}).setdefault(r["kind"], {})[r["key"]] = r["data"]
        self.assertEqual(got, facts["records_by_path"])
        empty, _ = FT.make_site(self.tmp / "in" / "empty", variant="empty")
        study, records = self.study(empty)
        self.assertEqual((records, study["coverage"]["skipped"]), ([], {}))

    def test_every_variant(self):
        for kind, suffix in SUFFIX.items():
            for variant in FT.VARIANTS[kind]:
                with self.subTest(kind=kind, variant=variant):
                    path, facts = FT.make_variant(self.tmp / "in" / kind / variant / ("f" + suffix), kind, variant)
                    study, records = self.study(path)
                    got = by_kind(records)
                    for k, keys in facts["kinds"].items():
                        for key, data in keys.items():
                            self.assertEqual(got[k][key]["data"], data, f"{k} {key}")
                    expected = facts["expect"]["skip"]
                    for reason in list(study["coverage"]["skipped"]) or [None]:
                        self.assertIn(reason, expected)
                    # secrets of a file that cannot be parsed are still reported (6.2 rule 6); nothing else is extra
                    extra = [(r["kind"], r["key"]) for r in records if r["kind"] != "secret.embedded"
                             and r["key"] not in facts["kinds"].get(r["kind"], {})]
                    self.assertEqual(extra, [])
                    for key, limitations in facts.get("record_limitations", {}).items():
                        k, _, name = key.partition(" ")
                        self.assertEqual([x for x in got[k][name]["limitations"] if x != safety.UTF8_NOTE], limitations)
                    if facts.get("coverage") == "partial":
                        self.assertTrue(records)
                        for r in records:
                            self.assertEqual((r["coverage"], safety.UTF8_NOTE in r["limitations"]),
                                             ("partial", True), r["kind"])
                    for value in facts.get("never_stored", []):
                        self.assertNotIn(value, self.stored())

    def test_bundle_records_have_lines_and_excerpts_embedded_ones_no_line(self):
        path, _ = FT.write_bundle(self.tmp / "in" / "a.js")
        _, records = self.study(path)
        got = by_kind(records)
        route = got["web.route"]["/reports"]["source"]
        self.assertEqual(route["line"], 4)
        self.assertTrue(route["excerpt"].startswith('<Route path="/reports"'), route["excerpt"])
        path, _ = FT.make_sourcemap(self.tmp / "in" / "a.map")
        _, records = self.study(path)
        got = by_kind(records)
        call = got["web.api-call"]["GET /api/items"]["source"]
        self.assertIsNone(call["line"])
        self.assertTrue(call["excerpt"].startswith('.get("/api/items")'), call["excerpt"])
        self.assertNotIn(FT.MAP_MARKER, self.stored())


class BehaviourTest(Project):
    """The rules of 6.5 the fixtures do not reach."""

    def js(self, text, name="a.js"):
        _, records = self.study(self.put(f"{self.n}/{name}", text))
        return by_kind(records)

    def har(self, entries):
        path, _ = FT.make_har(self.tmp / "in" / f"{self.n}.har", entries)
        study, records = self.study(path)
        return study, by_kind(records)

    def test_calls(self):
        got = self.js('fetch(`/api/items/${item.id}/tags`);\nfetch("/api/a", {body: f(), method: "PUT"});\n'
                      'o.post("https://api.example.test/api/b", x); prefetch("/api/no"); o.get("https://x.test/logo.png");\n'
                      'fetch("//api.example.test/v1/c"); x.open("patch", "/api/d"); fetch("relative/no");\n'
                      'var u = "https://" + h + "/api/no"; fetch(`https://${host}/api/e`);\n')
        self.assertEqual({k: v["data"]["host"] for k, v in got["web.api-call"].items()},
                         {"ANY /api/items/{id}/tags": None, "ANY /api/a": None,
                          "POST /api/b": "api.example.test", "ANY /v1/c": "api.example.test",
                          "PATCH /api/d": None, "ANY /api/e": None})

    def test_routes(self):
        got = self.js('a={path:""};b={path:"files/*"};c={filepath:"/no"};d={path:"a b"};e={path:"./x"};\n'
                      'f={path:"https://x.test/"};<Route path="rel"/>;g={path:"M1,2L3"};\n'
                      'self.__BUILD_MANIFEST=function(s){return{"/":[s],"/p/[...all]":[s],sortedPages:["/no"]}}("x")\n')
        self.assertEqual(set(got["web.route"]), {"/", "/files/{rest*}", "/p/{all*}"})
        self.assertEqual(got["web.route"]["/files/{rest*}"]["data"], {"relative": True})

    def test_flags_and_keys(self):
        got = self.js('a.isEnabled("one"); useVariation("no"); if (flags.no) {}; this.$i18n.t("a.three");\n'
                      'this.$t("a.one"); x.t("no.one"); myi18n.t("no.two"); i18n.t("a.two"); at("no.three");\n'
                      't("Not a key. Really"); t("nodot"); t("a..b");\n')
        self.assertEqual(set(got["web.flag"]), {"one"})
        self.assertEqual(set(got["web.i18n-key"]), {"a.one", "a.two", "a.three"})
        got = self.js('const g = require("@growthbook/growthbook");\nflags.yes; flags.filter(x); flags.length;\n')
        self.assertEqual(set(got["web.flag"]), {"yes"})

    def test_one_record_per_key_and_file_at_its_first_occurrence(self):
        _, records = self.study(self.put("a.js", '\nfetch("/api/x");fetch("/api/x");\nfetch("/api/x");\n'))
        self.assertEqual([r["source"]["line"] for r in records], [2])

    def test_frameworks_in_html_and_scripts(self):
        html = ('<!doctype html><html ng-version="17">\n<SCRIPT type="module">\nfetch("/api/inline");\n'
                'window.__NUXT__={}\n</SCRIPT>\n<script type="application/ld+json">{"path": "/no"}</script>\n'
                '<script id="__NEXT_DATA__" type="application/json">{"props":{"page":"/no"},"page":"/p/[id]"}</script>\n'
                '<script>fetch("/api/unclosed")')
        got = self.js(html, "index.html")
        self.assertEqual({k: v["data"]["from"] for k, v in got["web.framework"].items()},
                         {"angular": "html", "nuxt": "html", "next": "html"})
        self.assertEqual(set(got["web.api-call"]), {"ANY /api/inline", "ANY /api/unclosed"})
        self.assertIsNone(got["web.api-call"]["ANY /api/inline"]["source"]["line"])
        self.assertEqual(set(got["web.route"]), {"/p/{id}"})
        self.assertEqual(got["web.route"]["/p/{id}"]["source"]["excerpt"], "/p/[id]")

    def test_auth_order_and_hosts(self):
        e = [FT.har_entry("GET", "https://a.test/", t=0, resp_mime="text/html", resp_body="<p>"),
             FT.har_entry("GET", "https://a.test/oauth/token", t=9),
             FT.har_entry("GET", "https://a.test/login", t=5),
             FT.har_entry("GET", "https://a.test/oauth/token", t=1, req_headers={"Authorization": "bearer x"}),
             FT.har_entry("GET", "wss://b.test:443/s", t=2), FT.har_entry("GET", "data:text/plain,hi", t=3),
             FT.har_entry("GET", "https://a.test:bad/x", t=3), FT.har_entry("GET", "ftp://c.test/x", t=3)]
        study, got = self.har(e)
        self.assertEqual({k: (v["data"]["order"], v["data"]["auth-scheme"]) for k, v in got["web.auth-step"].items()},
                         {"GET a.test/oauth/token": (1, "Bearer"), "GET a.test/login": (2, None)})
        self.assertEqual(set(got["web.host"]), {"b.test"})
        self.assertIn("3 HAR entries without an http or websocket URL were not recorded", study["coverage"]["notes"])
        # two page hosts, equally often: the lowest in sort order is the page host
        page = [FT.har_entry("GET", f"https://{h}/", resp_mime="text/html", resp_body="<p>") for h in ("z.test", "y.test")]
        _, got = self.har(page)
        self.assertEqual(set(got["web.host"]), {"z.test"})

    def test_the_shape_is_that_of_the_first_successful_body(self):
        def entry(status, body):
            return FT.har_entry("GET", "https://a.test/x", status, resp_mime="application/json", resp_body=body)
        _, got = self.har([entry(401, {"error": "x"}), entry(200, {"ok": 1}), entry(200, {"later": 1})])
        self.assertEqual(got["web.payload-shape"]["GET a.test/x response"]["data"], {"shape": {"ok": "number"}})
        self.assertEqual(got["web.endpoint"]["GET a.test/x"]["data"]["count"], 3)

    def test_odd_values(self):
        e = FT.har_entry("GET", "https://a.test/u/" + EMAIL + ";jsessionid=" + SESSION + "?" + "A1b2" * 6, 200,
                         resp_mime="not a mime; x", resp_body="y")
        _, got = self.har([e])
        self.assertEqual(set(got["web.endpoint"]), {"GET a.test/u/{id}"})
        data = got["web.endpoint"]["GET a.test/u/{id}"]["data"]
        self.assertEqual((data["responseTypes"], data["queryParams"]), ([], []))
        path = self.put("big.har", '{"log":{"entries":[{"request":{"method":"GET","url":"https://a.test/n"},'
                                   '"response":{"status":' + "9" * 100000 + '}}]}}')
        _, records = self.study(path)
        self.assertEqual(by_kind(records)["web.endpoint"]["GET a.test/n"]["data"]["statuses"], [])

    def test_source_map_modules(self):
        url = "https://u:" + "pa!ss" + "@cdn.test/lib/a.js?t=" + SESSION
        doc = {"version": 3, "sources": [url, "webpack:///home/someone/p/a.js", "file:///C:/Users/someone/a.js",
                                         "file:///srv/a.js", "webpack:////Users/someone/a.js", "./b.js", None, "",
                                         "webpack://app/./src/deep/er/c.js", "a\\..\\b.js",
                                         "webpack:///./node_modules/.pnpm/react@18.2.0/node_modules/react/i.js"],
               "sourcesContent": [None, 7, "\x00binary", 'fetch("/api/ok")']}
        study, records = self.study(self.put("a.map", json.dumps(doc)))
        got = by_kind(records)
        self.assertEqual({k: v["data"]["sources"] for k, v in got["web.source-module"].items()},
                         {"(outside)": 5, "(root)": 1, "app/src": 1, "node_modules/.pnpm": 1, "cdn.test/lib": 1})
        self.assertNotIn(SESSION, self.stored())
        self.assertNotIn("pa!", self.stored())
        self.assertNotIn("someone", self.stored())
        self.assertEqual(set(got["web.framework"]), {"react"})
        self.assertEqual(set(got["web.api-call"]), {"ANY /api/ok"})
        self.assertEqual([n for n in study["coverage"]["notes"] if "sourcesContent" in n],
                         ["sourcesContent[1] is not a string; not scanned", "sourcesContent[2] is binary; not scanned"])
        study, records = self.study(self.put("i.map", '{"version":3,"sections":[]}'))
        self.assertEqual(study["coverage"]["skipped"], {"unsupported": 1})

    def test_a_secret_only_seen_decoded_is_counted(self):
        body = base64.b64encode(FT.SECRETS["aws-key"].encode()).decode()
        e = FT.har_entry("GET", "https://a.test/x", resp_mime="application/json", resp_body="{}")
        e["response"]["content"].update(text=body, encoding="base64")
        _, got = self.har([e])
        self.assertEqual(got["secret.embedded"]["aws-key@."]["data"], {"count": 1})
        escaped = '{"version":3,"sources":[],"sourcesContent":["k=\\u0041' + FT.SECRETS["aws-key"][1:] + '"]}'
        _, records = self.study(self.put("e.map", escaped))
        self.assertEqual(by_kind(records)["secret.embedded"]["aws-key@."]["data"], {"count": 1})

    def test_a_file_that_cannot_be_parsed_costs_only_itself(self):
        self.put("p/a.har", "{")
        folder = self.put("p/b.js", 'fetch("/api/after")').parent
        study, records = self.study(folder)
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 1})
        self.assertEqual({r["key"] for r in records}, {"ANY /api/after"})

    def test_base64_with_characters_outside_the_alphabet_is_not_shaped(self):
        e = FT.har_entry("GET", "https://a.test/x", resp_mime="application/json", resp_body="{}")
        e["response"]["content"].update(text=base64.b64encode(b"{}").decode() + "!!!!", encoding="base64")
        _, got = self.har([e])
        self.assertEqual(got["web.endpoint"]["GET a.test/x"]["limitations"], [web.NOT_BASE64])
        self.assertNotIn("web.payload-shape", got)

    def test_a_file_that_disappears_is_a_skip_and_the_rest_is_read(self):
        folder = self.put("d/a.js", 'fetch("/api/a")').parent
        self.put("d/b.js", 'fetch("/api/b")')
        real = engine.Target.read

        def read(target, rel, cap):
            if rel == "a.js":
                (folder / rel).unlink()
            return real(target, rel, cap)
        with mock.patch.object(engine.Target, "read", read):
            study, records = self.study(folder)
        self.assertEqual(study["coverage"]["skipped"], {"error": 1})
        self.assertEqual({r["key"] for r in records}, {"ANY /api/b"})

    def test_only_web_files_of_a_folder_are_read_and_detect(self):
        folder = self.put("f/notes.txt", 'fetch("/api/no")').parent
        self.put("f/A.JS", 'fetch("/api/yes")')
        self.put("f/x.jsx", 'fetch("/api/no2")')
        study, records = self.study(folder)
        self.assertEqual({r["key"] for r in records}, {"ANY /api/yes"})
        self.assertEqual((study["coverage"]["filesSeen"], study["coverage"]["filesScanned"]), (3, 1))
        self.assertTrue(web.detect(folder))
        self.assertFalse(web.detect(folder / "notes.txt"))
        for name in ("a.har", "a.map", "a.js", "a.mjs", "a.html"):
            self.assertTrue(web.detect(Path(name)), name)

    def test_the_time_limit_stops_a_large_scan(self):
        path = self.put("many.js", "".join(f't("a.k{i}");\n' for i in range(5000)))
        ticks = iter(range(10 ** 9))
        study, _ = self.study(path, clock=lambda: next(ticks) / 100, time_limit=1)
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")
        # matches that store nothing new are timed too
        path = self.put("same.js", 't("a.b");\n' * 30000)
        ticks = iter(range(10 ** 9))
        study, _ = self.study(path, clock=lambda: next(ticks), time_limit=15)
        self.assertEqual(study["coverage"]["stoppedBy"], "time-limit")

    def test_endpoint_literals_and_mask(self):
        text = 'a="https://u:' + PASSWORD + '@h.test/x?k=1";b=\'/api/u/' + EMAIL + "';c=`/v2/${x}`;d='/static/no'"
        self.assertEqual([v for _, v in jsscan.endpoint_literals(text)],
                         ["https://h.test/x", "/api/u/{id}", "/v2/${x}"])
        masked = jsscan.mask(text + "\r\nz")
        self.assertEqual((len(masked), masked.count("\n")), (len(text) + 3, 1))
        self.assertNotIn(PASSWORD, masked)
        self.assertNotIn(EMAIL, masked)


def planted_js():
    """Code that holds every planted value next to a fact, so it would sit in that fact's excerpt."""
    q = '"'
    lines = [
        'fetch("/api/marker"); var VISIBLE_MARKER_7q = 1;',
        f'fetch("/api/a?key={OPAQUE}&next={SESSION}"); x = "{EMAIL}";',
        f'fetch("/api/b", {{headers:{{Authorization:"Basic {OPAQUE}", "X-Api-Key": "{SESSION}"}}}});',
        f'fetch("/api/c", {{body:"user={EMAIL}&password={PASSWORD}"}}); login({{password:{q}{PASSWORD}{q}}});',
        f'fetch("/api/d"); db="postgres://admin:{PASSWORD}@db.test/x"; s.setItem("token", "{SESSION}");',
        f'fetch("https://svc:{PASSWORD}@api.example.test/api/e"); r="redis://:{PASSWORD}@cache:6379/0";',
        f'fetch("/api/f"); k = "{FT.SECRETS["aws-key"]}"; t = "{FT.SECRETS["bearer"]}"; j="{FT.SECRETS["jwt"]}";',
        f'fetch("/api/g"); g = "{FT.SECRETS["google-api-key"]}"; s="{FT.SECRETS["stripe-live"]}";'
        f' h="{FT.SECRETS["github-token"]}"; sl="{FT.SECRETS["slack"]}";',
        f'fetch("/api/h?authorization={FT.SECRETS["bearer"]}"); z="{FT.TOKEN}@mail.example.test";',
        f'fetch("/api/users/{EMAIL}"); isEnabled("{EMAIL}"); t("{EMAIL}"); a={{path:"/u/{EMAIL}"}};',
        "fetch('/api/i'); var pem = `" + PEM + "`; fetch('/api/j');",
    ]
    lines += ['var one = "x"; fetch("/api/k"); var pem2 = "' + PEM.replace("\n", "\\n") + '";']
    return "\n".join(lines) + "\n"


def planted_har():
    cookie = [{"name": "session", "value": SESSION}]
    body = {"email": EMAIL, "password": PASSWORD, "note": OPAQUE, EMAIL: {"inner": 1}, "pem": PEM,
            "tokens": TOKENS}
    entry = FT.har_entry(
        "POST", f"https://user:{PASSWORD}@app.example.test/api/session/{EMAIL}/x;jsessionid={SESSION}"
                f"?q={OPAQUE}&{EMAIL}=1&token={TOKENS[0]}#{SESSION}", 200,
        req_headers={"Authorization": "Bearer " + OPAQUE, "Cookie": "session=" + SESSION, "X-Email": EMAIL},
        req_body=body, req_cookies=cookie, resp_cookies=cookie, resp_mime="application/json",
        resp_headers=[("Set-Cookie", "session=" + SESSION), ("Location", "https://x.test/?t=" + OPAQUE)],
        resp_body=body)
    other = FT.har_entry("POST", "https://app.example.test/api/form", 200,
                         req_body=f"email={EMAIL}&password={PASSWORD}", req_mime="application/x-www-form-urlencoded",
                         resp_mime=f"text/plain; charset={OPAQUE}", resp_body=OPAQUE + " " + PEM)
    third = FT.har_entry("GET", "https://app.example.test/api/b64", 200, resp_mime="application/json",
                         resp_body=body, resp_b64=True)
    for e in (entry, other, third):
        e.update(comment=PASSWORD, serverIPAddress=OPAQUE, _initiator={"url": SESSION})
        e["response"]["redirectURL"] = "https://x.test/?" + SESSION
    return {"log": {"version": "1.2", "pages": [{"title": EMAIL}], "comment": PASSWORD,
                    "entries": [entry, other, third]}}


def planted_map():
    return {"version": 3, "file": OPAQUE + ".js", "sourceRoot": "/home/" + SESSION, "names": [PASSWORD, EMAIL],
            "mappings": SESSION, "sources": ["webpack:///./src/a.ts", "/home/" + SESSION + "/b.ts",
                                             f"webpack:///./src/{EMAIL}/c.ts",
                                             f"https://u:{PASSWORD}@cdn.test/d.ts?t={SESSION}"],
            "sourcesContent": [planted_js(), PEM, f'const a = "{EMAIL}";']}


def planted_html():
    return ("<!doctype html>\n"
            f'<div data-reactroot data-user="{EMAIL}"><meta name="csrf" content="{SESSION}">'
            f'<input value="{OPAQUE}">\n'
            f'<a href="https://u:{PASSWORD}@x.test/?t={SESSION}">{EMAIL}</a>\n'
            f'<script id="__NEXT_DATA__" type="application/json">{{"page":"/p/{EMAIL}","props":'
            f'{{"email":"{EMAIL}","password":"{PASSWORD}"}}}}</script>\n'
            "<script>\n" + planted_js() + "</script>\n")


class PrivacyTest(Project):
    def assertClean(self, text):
        for value in PLANTED:
            for form in {value, json.dumps(value)[1:-1]}:
                self.assertNotIn(form, text, f"planted value stored: {value[:12]}")

    def test_no_planted_value_reaches_a_stored_file(self):
        sources = {"a.har": json.dumps(planted_har()), "a.map": json.dumps(planted_map()), "a.js": planted_js(),
                   "c.js": planted_js().replace("\n", " "), "a.html": planted_html()}
        for name, text in sources.items():
            with self.subTest(name=name):
                _, records = self.study(self.put(name, text))
                self.assertTrue(records)
                self.assertClean(self.stored())
        # positive controls: the search sees the planted values, and excerpts are among what it reads
        for value in (EMAIL, PASSWORD, SESSION, PEM_LINES[0]):
            self.assertIn(value, sources["a.html"] + sources["a.har"])
        self.assertIn("VISIBLE_MARKER_7q", self.stored())
        with self.assertRaises(AssertionError):
            self.assertClean(self.stored() + PASSWORD)

    def test_a_folder_of_planted_files_from_every_offset_of_a_key(self):
        for i, rel in enumerate(("site/a.js", "site/a.map", "site/a.html", "site/a.har")):
            self.put(rel, (planted_js(), json.dumps(planted_map()), planted_html(), json.dumps(planted_har()))[i])
        for n, line in enumerate(PEM.split("\n")):
            self.put(f"site/k{n}.js", PEM.replace(line, line + ' ; fetch("/api/pem")', 1))
        _, records = self.study(self.tmp / "in" / "site")
        self.assertTrue(any(r["kind"] == "secret.embedded" for r in records))
        self.assertClean(self.stored())

    def test_nothing_machine_specific_is_stored(self):
        site = self.tmp / "in" / "site"
        FT.make_site(site)
        FT.make_har(site / "a.har")
        (site / "bad.har").write_text("{", encoding="utf-8")
        (site / "bin.js").write_bytes(b"\x00\x01")
        self.study(site)
        self.study(site / "a.har")
        text = self.stored()
        machine = machine_strings(self.tmp, self.root, site)
        self.assertEqual(leaks(text, machine), [])
        self.assertTrue(leaks(text + str(site), machine))

    def test_the_same_bytes_give_the_same_evidence(self):
        files = {"b/z.js": planted_js(), "a.html": planted_html(), "m.map": json.dumps(planted_map()),
                 "h.har": json.dumps(planted_har())}
        out = []
        for name, order in (("one", sorted(files)), ("two", sorted(files, reverse=True))):
            for rel in order:
                self.put(f"{name}/site/{rel}", files[rel])
            root = self.project(name)
            self.study(self.tmp / "in" / name / "site", root=root, sid="S-same")
            out.append((root / ".blueprint/studies/S-same/evidence.jsonl").read_bytes())
        self.assertEqual(out[0], out[1])


# ------------------------------------------------------------------------------------------------ hostile inputs

FIVE_MIB = 5 * 2 ** 20
# every regex of web.py and jsscan.py: name -> (literal prefix, filler of its class, terminator)
REGEX_CASES = {
    "jsscan._PATH_KEY": [("path:", " ", '"'), ('path:"', "a", '"'), ("path", " ", ":")],
    "jsscan._JSX_ROUTE": [("<Route", " ", 'path="/"'), ("<Route path=", " ", '"'), ('<Route path="', "a", '"')],
    "jsscan._MANIFEST": [("__BUILD_MANIFEST", " ", "=")],
    "jsscan._MANIFEST_KEY": [('"/', "a", '":'), ('"/"', " ", ":")],
    "jsscan._NEXT_ASSIGN": [("__NEXT_DATA__", " ", "={"), ("__NEXT_DATA__={", "a", "}")],
    "jsscan._NEXT_PAGE": [('"page"', " ", ':"/"'), ('"page":"/', "a", '"')],
    "jsscan._FETCH": [("fetch(", " ", '"'), ('fetch("/', "a", '"'), ('fetch("/a",', " ", ")")],
    "jsscan._VERB_CALL": [(".get(", " ", '"'), ('.post("/', "a", '"')],
    "jsscan._XHR": [(".open(", " ", '"'), ('.open("GET",', " ", '"'), ('.open("GET","/', "a", '"')],
    "jsscan._METHOD": [("method:", " ", '"'), ('method:"', "a", '"')],
    "jsscan._ABSOLUTE": [('"https://', "a", '"')],
    "jsscan._FLAG_CALL": [("isEnabled(", " ", '"'), ('variation("', "a", '"')],
    "jsscan._FLAG_LIB": [("from", " ", '"'), ('require("', "a", '"'), ("import(", " ", '"')],
    "jsscan._FLAGS_DOT": [("flags.", "a", "!")],
    "jsscan._T_CALL": [("t(", " ", '"'), ('t("', "a.", '"')],
    "jsscan._FORMAT_MESSAGE": [("formatMessage({", " ", "}"), ('formatMessage({id:"', "a", '"')],
    "jsscan._INTERPOLATION": [("${", "a", "}")],
    "jsscan._ENDPOINT": [('"/api/', "a", '"'), ('"http://', "a", '"')],
    "jsscan._QUERY_HEAD": [("?a=", "a", "&"), ("?", "a", "=")],
    "jsscan._SECRET_NAME": [("token", "a", "="), ("password=", "a", '"'), ('pwd="', "a", '"'), ("secret", " ", ":")],
    "jsscan._HTML_VALUE": [("value", " ", "="), ('content="', "a", '"'), ("value=", "a", "&")],
    "web._AUTH_PATH": [("logi", "a", "n")],
    "web._SCRIPT_OPEN": [("<script", "a", ">"), ("<script>", "a", "</script>"), ("<script ", " ", ">")],
    "web._SCRIPT_CLOSE": [("</script", "a", ">")],
    "web._SCRIPT_TYPE": [("type", " ", "="), ("type=", "a", '"')],
}
# shapes that would make a hand-written loop quadratic
HAND_CASES = ["a@", "@" + "a" * 3 + ".bc", "://", "://" + "a" * 2000, "?a=", "token=", 'token="', "password:'", "<script>",
              "<script", "${", "path:'", "fetch(\"", "fetch(`/a`,", "__NEXT_DATA__={", "__BUILD_MANIFEST=\"/\":", "a@" + "b.cd",
              '"https://', "t(\"a.", "\n", "\"", "{path:\"/a\"}", "t(\"a.b\");\n"]


def compiled():
    return {f"{module.__name__.rsplit('.', 1)[-1]}.{name}": value for module in (web, jsscan)
            for name, value in vars(module).items() if isinstance(value, re.Pattern)}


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
                    if name in ("web._AUTH_PATH", "web._SCRIPT_CLOSE", "web._SCRIPT_TYPE"):
                        rx.search(text)
                    elif name == "jsscan._INTERPOLATION":
                        rx.sub("", text)
                    else:
                        for _ in safety.finditer(rx, text):
                            pass
                    took = time.monotonic() - started
                    self.assertLess(took, self.BOUND, f"{name} {prefix!r} input {i}: {took:.1f} s")

    def test_whole_files_built_to_hurt(self):
        """The largest file the lane reads, as one line, through the whole lane."""
        for i, piece in enumerate(HAND_CASES):
            text = (piece * (FIVE_MIB // len(piece) + 1))[:FIVE_MIB]
            for suffix in (".js", ".html"):
                with self.subTest(piece=piece[:30], suffix=suffix):
                    path = self.put(f"{i}/a{suffix}", text)
                    started = time.monotonic()
                    study, _ = run_lane(path)
                    took = time.monotonic() - started
                    self.assertLess(took, 30.0, f"{took:.1f} s")  # many scans together; each within 10 s
                    self.assertNotIn("time-limit", study)

    def test_long_urls_and_names(self):
        url = "https://a.test/" + "a/" * 200000 + "?" + "x" * 200000
        entries = [{"request": {"method": "GET", "url": url, "queryString": [{"name": "@" * 100, "value": ""}]},
                    "response": {"content": {"mimeType": "a/" + "b" * 100000}}}]
        for name, doc in (("a.har", {"log": {"entries": entries}}),
                          ("a.map", {"sources": ["a/" * 500000, "@" * 500000, "a://" * 100000]})):
            started = time.monotonic()
            run_lane(self.put(name, json.dumps(doc)))
            self.assertLess(time.monotonic() - started, self.BOUND)


def run_lane(path):
    """The lane alone, with the engine's Target and Emitter and nothing written: (skip counts, records)."""
    budget = safety.Budget()
    target = engine.Target(path, budget)
    em = engine.Emitter("S-fuzz", target.name, budget, "tool:web@1")
    target.on_skip, target.on_note = em.skip, em.note
    web.run(target, em, {})
    records, coverage = em.finish()
    return coverage["skipped"], records


TOKENS_TO_INSERT = [b"{", b"}", b"[", b"]", b'"', b"'", b"`", b"\\", b",", b":", b"(", b")", b"@", b"?", b"=", b"://",
                    b"\x00", b"\xff", b"\n", b"null", b"true", b"-1", b"1e999", b"9" * 50, b"<script>", b"${",
                    b"\\ud800", b"[" * 3000, b"path:", b"fetch(", b"__NEXT_DATA__"]


def mutate(rng, data):
    data = bytearray(data)
    for _ in range(rng.randint(1, 6)):
        i = rng.randrange(len(data) + 1)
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


def seeds(folder):
    paths = {".har": FT.make_har(folder / "s.har")[0], ".map": FT.make_sourcemap(folder / "s.map")[0],
             ".js": FT.write_bundle(folder / "s.js")[0]}
    out = {suffix: p.read_bytes() for suffix, p in paths.items()}
    out[".html"] = planted_html().encode("utf-8")
    return out


class FuzzTest(Project):
    def test_1000_mutations_of_each_kind(self):
        folder = self.tmp / "in"
        for suffix, good in seeds(folder).items():
            rng = random.Random("w2-w" + suffix)
            path = folder / ("m" + suffix)
            for n in range(1000):
                path.write_bytes(mutate(rng, good))
                with self.subTest(suffix=suffix, n=n):
                    run_lane(path)

    def test_mutated_studies_are_written(self):
        for suffix, good in seeds(self.tmp / "in").items():
            rng = random.Random("written" + suffix)
            for n in range(15):
                study, _ = self.study(self.put("m" + suffix, mutate(rng, good)))
                self.assertEqual(evidence.load_info(self.root, study["id"])[1], 0, f"{suffix} {n}")


WRONG = [None, True, 0, -1, 1.5, "", "x", "://", [], [1], [[{}]], {}, {"a": {"b": [None]}}, "\ud800", "\x00", "a" * 3000,
         "DEEP"]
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
    """The field names web.py reads, taken from its source."""
    source = OWN_SOURCES[0].read_text(encoding="utf-8")
    return set(re.findall(r'\.get\("([A-Za-z]+)"', source)) | set(re.findall(r'"([A-Za-z]+)" not in doc', source))


class WrongTypeSweepTest(Project):
    def docs(self):
        e = FT.har_entry("POST", "https://a.test/login?q=1", req_body={"a": 1}, resp_mime="application/json",
                         resp_body={"b": [1]}, resp_headers=[("Set-Cookie", "a=b")], req_headers={"Authorization": "x"},
                         req_cookies=[{"name": "a", "value": "b"}], resp_cookies=[{"name": "a", "value": "b"}])
        e["response"]["content"]["encoding"] = "identity"
        har = {"log": {"version": "1.2", "entries": [e]}}
        smap = {"version": 3, "sources": ["webpack:///./a/b.js"], "sourcesContent": ['fetch("/api/x")'], "sections": []}
        next_data = {"page": "/p", "props": {}}
        return {"a.har": har, "a.map": smap, "n.html": next_data}

    def test_every_field_with_every_type(self):
        seen, count = set(), 0
        for name, doc in self.docs().items():
            for place in every_place(doc):
                seen.update(k for k in place if isinstance(k, str))
                for wrong in WRONG:
                    text = json.dumps(with_value(doc, place, wrong)).replace('"DEEP"', DEEP)
                    if name == "n.html":
                        text = f'<script id="__NEXT_DATA__">{text}</script>'
                    with self.subTest(file=name, place=place, wrong=str(wrong)[:10]):
                        run_lane(self.put(name, text))
                    count += 1
        self.assertEqual(keys_read() - seen, set())
        self.assertGreater(count, 800)

    def test_older_commands_are_as_on_a_clean_project(self):
        launcher = isolated_launcher(LANE_FILES)
        hostile = self.put("h/a.har", json.dumps(planted_har())).parent
        self.put("h/a.map", '{"sources":["' + "x" * 5000 + '"],"sourcesContent":[1,null,"t(\\"\\ud800.b\\")"]}')
        self.put("h/bad.har", DEEP)
        self.put("h/a.html", planted_html())
        results = []
        for name, studied in (("clean", False), ("dirty", True)):
            root = self.project(name)
            run = lambda *args, root=root: S.run_script(launcher, list(args) + ["--root", str(root)], root,
                                                        env=S.tool_env())
            run("render")
            if studied:
                done = run("study", "web", str(hostile), "--authorization", "I wrote this app myself")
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

    def test_cli_needs_a_statement_and_a_web_target(self):
        launcher = isolated_launcher(LANE_FILES)
        har = FT.make_har(self.tmp / "in" / "a.har")[0]

        def run(*args):
            return S.run_script(launcher, list(args) + ["--json", "--root", str(self.root)], self.root,
                                env=S.tool_env())
        done = run("study", "web", str(har))
        self.assertEqual((done.returncode, json.loads(done.stdout)["error"]["code"]), (3, "not-authorized"))
        done = run("study", "web", str(self.put("a.txt", "x")), "--own")
        self.assertEqual((done.returncode, json.loads(done.stdout)["error"]["code"]), (1, "target-unsupported"))
        self.assertIn(web.FORMATS, json.loads(done.stdout)["error"]["message"])
        done = run("study", "web", str(har), "--own")
        self.assertEqual(done.returncode, 0, done.stdout)


class SourceTest(unittest.TestCase):
    def test_the_modules_never_run_load_or_write_anything(self):
        for path in OWN_SOURCES:
            source = path.read_text(encoding="utf-8")
            for bad in ("subprocess", "ctypes", "importlib", "git_ls_files", "extractall", "write_", "os.path",
                        "import os"):
                self.assertNotIn(bad, source, f"{path.name}: {bad}")
            self.assertIsNone(re.search(r"(?<![\w.])(exec|eval|open|__import__)\(", source), path.name)
            ast.parse(source, feature_version=(3, 10))

    def test_jsscan_loads_without_the_web_lane(self):
        imports = [n for n in ast.walk(ast.parse(OWN_SOURCES[1].read_text(encoding="utf-8")))
                   if isinstance(n, ast.ImportFrom) and n.module.startswith("bp")]
        self.assertEqual([(n.module, sorted(a.name for a in n.names)) for n in imports],
                         [("bp.study", ["keys", "safety"])])


if __name__ == "__main__":
    unittest.main()
