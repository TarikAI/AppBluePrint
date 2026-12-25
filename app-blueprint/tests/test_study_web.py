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
        self.assertTrue(call["excerpt"].startswith('.get("/api/items"'), call["excerpt"])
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
        self.assertIn("2 HAR entries without an http or websocket URL were not recorded", study["coverage"]["notes"])
        self.assertIn("1 URLs could not be read safely and were left out", study["coverage"]["notes"])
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
        self.assertEqual([v for _, _, v in jsscan.endpoint_literals(text)],
                         ["https://h.test/x", "/api/u/{id}", "/v2/${x}"])
        masked = jsscan.mask(text + "\r\nz")
        self.assertEqual((len(masked), masked.count("\n")), (len(text) + 3, 1))
        self.assertNotIn(PASSWORD, masked)
        self.assertNotIn(EMAIL, masked)


def planted_js():
    """Code that holds every planted value next to a fact, so it would sit in that fact's excerpt."""
    q = '"'
    lines = [
        'fetch("/api/VISIBLE_MARKER_7q");',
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


def excerpts(records):
    return {(r["kind"], r["key"]): r["source"]["excerpt"] for r in records if r["kind"] != "secret.embedded"}


PERSON = "Jane " + "Roe"


class ExcerptTest(Project):
    """An excerpt holds matched expressions only (review round 1, M1 to M3)."""

    def of(self, name, text):
        _, records = self.study(self.put(f"{self.n}/{name}", text))
        return excerpts(records)

    def test_markers_are_the_token_alone(self):
        for tail, token, name in (('<script id="__NEXT_DATA__">{"n":"' + PERSON + '"}</script>', "__NEXT_DATA__", "next"),
                                  ('<script>window.__NUXT__={n:"' + PERSON + '"}</script>', "__NUXT__", "nuxt"),
                                  ('<div data-reactroot=""><h1>' + PERSON + '</h1></div>', "data-reactroot", "react"),
                                  ('<app-root ng-version="17"><b>' + PERSON + '</b>', "ng-version", "angular"),
                                  ('<div __SVELTEKIT x="' + PERSON + '">', "__SVELTEKIT", "sveltekit")):
            with self.subTest(token=token):
                self.assertEqual(self.of("a.html", tail), {("web.framework", name): token})
                self.assertNotIn(PERSON, self.stored())

    def test_each_kind_shows_its_match_only(self):
        ui = "Your basket " + "is empty"
        cases = [
            ('login("x","' + PERSON + '");t("cart.title","' + ui + '");', "web.i18n-key", 't("cart.title"'),
            ('i.formatMessage({id:"a.hi",defaultMessage:"' + ui + '"})', "web.i18n-key", 'formatMessage({id:"a.hi"'),
            ('x.$t("a.b",{defaultValue:"' + ui + '"})', "web.i18n-key", '$t("a.b"'),
            ('i18n.t("a.b")', "web.i18n-key", 'i18n.t("a.b"'),
            ('this.$i18n.t("a.b")', "web.i18n-key", '$i18n.t("a.b"'),
            ('r={path:"/a",title:"' + PERSON + '"}', "web.route", 'path:"/a"'),
            ('<Route title="' + PERSON + '" path="/a" x="' + PERSON + '"/>', "web.route", '<Route path="/a"'),
            ('__NEXT_DATA__={"n":"' + PERSON + '","page":"/a","m":1}', "web.route", '"page":"/a"'),
            ('__BUILD_MANIFEST={"/a":["' + PERSON + '"]}', "web.route", '"/a":'),
            ('fetch("/api/a",{body:"' + PERSON + '",method:"PUT",x:1})', "web.api-call", 'fetch("/api/a" method:"PUT"'),
            ('c.post("/api/a",{name:"' + PERSON + '"})', "web.api-call", '.post("/api/a"'),
            ('x.open("GET","/api/a",u,"' + PERSON + '")', "web.api-call", '.open("GET","/api/a"'),
            ('u="https://h.test/api/a";n="' + PERSON + '"', "web.api-call", '"https://h.test/api/a"'),
            ('isEnabled("f",{user:"' + PERSON + '"})', "web.flag", 'isEnabled("f"'),
            ('require("unleash");flags.beta="' + PERSON + '"', "web.flag", "flags.beta"),
        ]
        for code, kind, excerpt in cases:
            with self.subTest(code=code[:40]):
                got = self.of("a.js", code)
                self.assertEqual([v for (k, _), v in got.items() if k == kind][:1], [excerpt])
                for text in (PERSON, ui):
                    self.assertNotIn(text, self.stored())

    def test_matches_on_one_line_share_an_excerpt_and_lines_stay(self):
        code = 'fetch("/api/a");secret_thing("' + PERSON + '");t("a.b");\n  fetch("/api/c")'
        got = self.of("a.js", code)
        self.assertEqual(got[("web.api-call", "ANY /api/a")], 'fetch("/api/a" t("a.b"')
        self.assertEqual(got[("web.i18n-key", "a.b")], 't("a.b"')
        self.assertEqual(got[("web.api-call", "ANY /api/c")], 'fetch("/api/c"')

    def test_urls_hide_query_fragment_parameters_and_expressions(self):
        def stars(n):
            return "*" * n
        cases = {'fetch("/api/a?AbC123tok#x")': f'fetch("/api/a?{stars(11)}"',
                 'fetch("/api/a#AbC123tok")': f'fetch("/api/a#{stars(9)}"',
                 'fetch("/api/a;sid=ZZ9/b;v")': f'fetch("/api/a;{stars(7)}/b;v"',
                 'fetch(`/api/${a.b}/x`)': 'fetch(`/api/${a.b}/x`',
                 'fetch(`/api/${k||7777}/x`)': f'fetch(`/api/${{{stars(10)}`',
                 'fetch(`/api/${a?.b}/x`)': 'fetch(`/api/${a?.b}/x`',
                 'r={path:"/p?tok=1"}': f'path:"/p?{stars(5)}"'}
        for code, excerpt in cases.items():
            with self.subTest(code=code):
                self.assertEqual(list(self.of("a.js", code).values()), [excerpt])

    def test_the_copy_of_given_spans(self):
        text = 'u = "' + PERSON + '";\r\nf("/api/x?t=Ab12#frag", "' + PERSON + '")\n'
        a = text.index('"/api'); b = text.index('",', a) + 1
        copy = jsscan.excerpt_copy(text, [(a, b)])
        self.assertEqual((len(copy), [len(x) for x in copy.split("\n")]), (len(text), [len(x) for x in text.split("\n")]))
        self.assertEqual(copy.strip(), '"/api/x?' + "*" * 11 + '"')
        self.assertEqual(copy.index('"/api'), a)
        self.assertEqual(jsscan.excerpt_copy(text, []), "")
        self.assertEqual(jsscan.excerpt_copy("abc", [(-5, 99)]), "abc")
        self.assertEqual(jsscan.excerpt_copy('k="' + FT.SECRETS["aws-key"] + '"', [(0, 99)]).count("*"), 20)
        self.assertEqual(jsscan.excerpt_copy("abcdef", [(0, 3), (1, 5)], hide=[(1, 2)]), "a*cde ")

    def test_a_lane_that_records_endpoint_literals(self):
        mail = "jane" "@" "b.co"
        secret = "Hunter" + "Two77"
        text = (f'login("{PERSON}","{secret}");a="https://u:{secret}@h.test/api/a;sid={secret}?k={secret}#{secret}";'
                f'b="{mail}";c=\'/api/u/{mail}/o\';phone="+1 555 0100"\n  d=`/v2/x`;pin="4711"')
        found = list(jsscan.endpoint_literals(text))
        self.assertEqual([v for _, _, v in found], ["https://h.test/api/a", "/api/u/{id}/o", "/v2/x"])
        for offset, end, _ in found:
            self.assertEqual(text[offset], text[end - 1])
        path = self.put("x.js", text)
        budget = safety.Budget()
        em = engine.Emitter("S-own", "x.js", budget, "tool:t@1")
        em.text(".", jsscan.excerpt_copy(text, [(offset, end) for offset, end, _ in found]))
        for offset, _, literal in found:
            em.emit("web.api-call", literal, "c", path=".", digest=engine.proof_digest_bytes(path.read_bytes()),
                    col=offset, data={})
        records, _ = em.finish()
        shown = [r["source"]["excerpt"] for r in records]
        self.assertEqual(len(shown), 3)
        for excerpt in shown:
            for value in (PERSON, secret, mail, "555", "4711"):
                self.assertNotIn(value, excerpt)
        self.assertIn('`/v2/x`', shown)

    def test_one_record_per_framework_of_a_page(self):
        _, records = self.study(self.put("a.html", '<script>window.__NUXT__={}</script>'))
        self.assertEqual([(r["key"], r["source"]["line"]) for r in records], [("nuxt", 1)])


class GuardTest(Project):
    def test_parts_of_a_path_an_excerpt_hides(self):
        _, records = self.study(self.put("a.js", 'o.post("/api/b#AbC123tok");a="https://a.test/api/c?QqRr99tok";'
                                                 'fetch("/api/a%3Bsid=ZZTOP");o.get("/api/d%3bv1;k%3Dsecretv/e");\n'
                                                 'fetch("/api/f;v1%3Bsid=QQTOP")'))
        shown = excerpts(records)
        self.assertEqual(len(shown), 5)
        for value in ("AbC123tok", "QqRr99tok", "ZZTOP", "secretv", "QQTOP"):
            self.assertNotIn(value, self.stored())
        self.assertIn('fetch("/api/a%3B*********"', shown["web.api-call", "ANY /api/a"])

    def test_offsets_inside_a_literal_that_is_hidden_in_parts(self):
        for name, text in (("name.js", "fetch(`/api/${abcdefgh};sid=SEKRETVAL/w`)"),
                           ("mark.js", 'fetch("/api/a;sid=SEKRETVAL%3Bv1/w")')):
            with self.subTest(name=name):
                _, records = self.study(self.put(name, text))
                self.assertEqual([r["kind"] for r in records], ["web.api-call"])
                self.assertNotIn("SEKRETVAL", self.stored())

    def test_the_offset_of_a_manifest_key(self):
        _, records = self.study(self.put("m.js", 'self.__BUILD_MANIFEST={"/p#SEKRETX":[s]}'))
        self.assertEqual(excerpts(records), {("web.route", "/p"): '"/p#' + "*" * 7 + '":'})

    def test_the_page_of_next_data_without_query_and_fragment(self):
        _, records = self.study(self.put("n.html", '<script id="__NEXT_DATA__">{"page":"/p?tok#SEKRET"}</script>'))
        self.assertEqual([r["key"] for r in records if r["kind"] == "web.route"], ["/p"])
        for value in ("tok#", "SEKRET"):
            self.assertNotIn(value, self.stored())

    def test_lists_under_one_id_key_keep_an_item_type(self):
        _, got = self.har([FT.har_entry("GET", "https://a.test/x", resp_mime="application/json",
                                        resp_body={"1": [], "2": [3]})])
        self.assertEqual(got["web.payload-shape"]["GET a.test/x response"]["data"]["shape"]["{id}"],
                         self.shape_of([3]))

    def shape_of(self, value):
        return web.keys.json_shape_info(value)[0]

    def test_a_mask_covers_a_user_part_that_may_reach_into_the_path(self):
        self.assertNotIn("TAILX", jsscan.mask("x://u:p" "@" "ss.test/TAILX" "@" "h"))

    def test_drive_marks_and_backslash_paths(self):
        self.assertIsNone(web._segments("webpack:///C|/x/y.js"))
        self.assertIsNone(web._segments("a/C|/y.js"))
        self.assertIsNone(web._segments("C|janeroe/a.js"))
        got = self.js('a={filepath:"a\\b"};')
        self.assertEqual(got, {})
        study, _ = self.har([])
        study, _ = self.study(self.put("w.js", 'a={filepath:"a\\b"};'))
        self.assertNotIn("name a file", " ".join(study["coverage"]["notes"]))

    def test_dotted_query_names_and_indexes(self):
        stay = ["include_ext_alt_text", "include_profile_interstitial_type", "code_challenge_method",
                "sort_by_created_at_desc", "filters.0.name", "page.1", "a.2024.b"]
        drop = ["42", "a.12345", "deadbeefdeadbeef", "x.123e4567-e89b-12d3-a456-426614174000",
                "Zk3mQ9xTaLpWvNcRbHdYfGs1", "f.jane" "@" "b.co"]
        e = FT.har_entry("GET", "https://a.test/x")
        e["request"]["queryString"] = [{"name": n, "value": "1"} for n in stay + drop]
        study, records = self.study(self.put("q.har", json.dumps({"log": {"entries": [e]}})))
        self.assertEqual(by_kind(records)["web.endpoint"]["GET a.test/x"]["data"]["queryParams"], sorted(stay))
        self.assertIn(f"{len(drop)} query parameters that are a value written as a name were not recorded",
                      study["coverage"]["notes"])

    def test_no_canary_in_a_part_an_excerpt_hides(self):
        rng = random.Random(20261224)
        planted = []

        def canary():
            planted.append(f"Zq{len(planted)}canaryQz")
            return planted[-1]

        def path(q):  # q: a quote that does not end the literal around it
            base = rng.choice(["/api/u", "/v2/u", "/u/p"])
            if rng.random() < 0.7:
                base += rng.choice([lambda: f"/${{a||{q}{canary()}{q}}}",
                                    lambda: f"/${{login({q}bob{q},{q}{canary()}{q})}}/z",
                                    lambda: f"/${{x ? {q}{canary()}{q} : y}}"])()
            tail = rng.choice([lambda: f"?{canary()}", lambda: f"?k={canary()}", lambda: f"#{canary()}",
                               lambda: f";sid={canary()}", lambda: f"%3Bsid={canary()}",
                               lambda: f";v%3Dq;t%3D{canary()}/w", lambda: f";a=1;b={canary()}?c={canary()}"])
            return base + tail()

        forms = ["path:{t}", "<Route path={t}>", "fetch({t})", "o.post({t})", 'x.open("GET",{t})', "a={t};",
                 "self.__BUILD_MANIFEST={{{d}:[s]}}", '__NEXT_DATA__ = {{"page":{d}}}', 't("a.b",{t})',
                 'isEnabled("f", {t})', 'fetch({t},{{method:"PUT"}})']
        texts = []
        for _ in range(400):
            parts = []
            for _ in range(rng.randint(1, 4)):
                quote = rng.choice("\"'`")
                other = "'" if quote != "'" else '"'
                literal = path(other)
                if rng.random() < 0.2:
                    literal = "https://h.test" + literal
                text = rng.choice(forms)
                double = '"' + path("'").replace("\\", "") + '"'
                parts.append(text.format(t=quote + literal + quote, d=double))
            texts.append(rng.choice([";", "\n", " "]).join(parts))
        for i, text in enumerate(texts):
            self.put(f"fz/{i}.js", text)
        self.put("fz/all.html", "".join(f"<script>{t}</script>" for t in texts[:100]))
        _, records = self.study(self.tmp / "in" / "fz")
        self.assertGreater(len(records), 500)
        self.assertGreater(len({r["kind"] for r in records}), 1)
        stored = self.stored()
        self.assertEqual([c for c in planted if c in stored], [])
    """One test for each guard that protects privacy or a rule of the contract."""

    js = BehaviourTest.js
    har = BehaviourTest.har

    def assertMasked(self, text, *values):
        out = jsscan.mask(text)
        self.assertEqual((len(out), out.count("\n")), (len(text), text.count("\n")))
        for value in values:
            self.assertNotIn(value, out, out)

    def test_every_name_of_a_credential(self):
        for name in ("password", "passwd", "pwd", "secret", "token", "api_key", "apikey", "api-key", "Authorization",
                     "Cookie", "credential", "session", "private_key", "privatekey", "client_id", "clientid"):
            with self.subTest(name=name):
                self.assertMasked(name + ':"v4lu3X9"', "v4lu3X9")
                self.assertMasked(name + "=v4lu3X9&b", "v4lu3X9")
        self.assertIn("v4lu3X9", jsscan.mask("password,v4lu3X9"))  # only after '=' is a bare word a value
        for attribute in ("value", "content"):
            self.assertNotIn("v4lu3X9", jsscan.mask(attribute + "=v4lu3X9", html=True))
            self.assertIn("v4lu3X9", jsscan.mask(attribute + "=v4lu3X9"))

    def test_quotes_escapes_concatenations_and_lists(self):
        bs = "\\"
        self.assertMasked('password:"ab' + bs + '"cdTAIL"', "cdTAIL")
        self.assertMasked("s=\"{" + bs + '"password' + bs + '":' + bs + '"hunTAIL' + bs + '"}";', "hunTAIL")
        self.assertMasked('s="{' + bs + '"password' + bs + '":' + bs + '"a' + bs * 3 + '"bTAIL' + bs + '"}"', "bTAIL")
        self.assertMasked('password:"ab' + bs * 2 + '";x="KEEP"', "ab")
        self.assertIn("KEEP", jsscan.mask('password:"ab' + bs * 2 + '";x="KEEP"'))
        self.assertMasked('Authorization:"Basic "+"Ym9iOnB3",n=1', "Ym9iOnB3")
        self.assertMasked('h="Basic "+btoa("bob:TAIL16");', "TAIL16")
        self.assertMasked('h="Bearer "+ "TAILB" + x + "TAILC";', "TAILB", "TAILC")
        self.assertMasked('h={"Cookie":["sid=TAIL24","b=TAIL25"]}', "TAIL24", "TAIL25")
        self.assertIn("KEEP", jsscan.mask('h={"Cookie":["sid=1"],a:"KEEP"}'))
        # an unterminated literal is covered; the next line is not
        self.assertMasked('password="abcTAIL', "abcTAIL")
        self.assertIn("NEXT", jsscan.mask('password="abc\nNEXT"'))
        self.assertEqual(jsscan.mask('token="' + "v" * 5000 + '"').count("*"), 4095)
        self.assertEqual(jsscan.mask("token=" + "v" * 100).count("*"), 100)
        self.assertEqual(jsscan.mask("?a=" + "v" * 5000).count("*"), 4096)

    def test_what_is_masked_ends_where_the_value_ends(self):
        bs = "\\"
        self.assertIn("KEEP", jsscan.mask("s=\"{" + bs + '"password' + bs + '":' + bs + '"x' + bs + '",' + bs
                                          + '"n' + bs + '":' + bs + '"KEEP' + bs + '"}";'))
        self.assertMasked('token:"ab"+"TAILQ"+"TAILR";', "TAILQ", "TAILR")

    def test_a_secret_inside_a_match_is_covered_before_the_engine_sees_it(self):
        _, records = self.study(self.put("a.js", 'isEnabled("' + FT.SECRETS["aws-key"] + '")'))
        flag = [r for r in records if r["kind"] == "web.flag"][0]
        self.assertEqual(flag["source"]["excerpt"], 'isEnabled("' + "*" * len(FT.SECRETS["aws-key"]) + '"')

    def test_secrets_touched_by_a_mask_are_covered_whole(self):
        tail = "0123456789abcdef"
        self.assertMasked("token=!a" "@" "b.co!" + "bearer " + tail, tail)
        pem = 'token="' + PEM + '"'
        self.assertMasked(pem, PEM_LINES[0], PEM_LINES[1])

    def assertOnlyUrlPassword(self, got, *hidden):
        """No record but, at most, the one that counts the passwords in URLs; it shows none of them."""
        got = dict(got)
        secrets = got.pop("secret.embedded", {})
        self.assertLessEqual(set(secrets), {"url-password@."})
        for record in secrets.values():
            self.assertEqual((record["kind"], list(record["data"]), type(record["data"]["count"]), record["limitations"],
                              record["source"]["path"], record["source"]["excerpt"]),
                             ("secret.embedded", ["count"], int, [], ".", None))
            self.assertEqual(record["claim"], "A credential-like string (url-password) is embedded in ..")
            shown = json.dumps(record, ensure_ascii=False)
            for part in re.findall(r"\w{3,}", " ".join(hidden)):  # every piece; one of digits only may be in a hash
                if not part.isdigit():
                    self.assertNotIn(part, shown)
        self.assertEqual(got, {})

    def test_user_parts(self):
        self.assertMasked("x://q" "@" "h.test", "q" "@")
        self.assertMasked("x://us:p" "@" "ssTAIL" "@" "h.test/a", "ssTAIL")
        for url in ("https://ad:S3cr#et1" "@" "db.test/x", "https://ad:S3c?ret" "@" "h/x", "https://ad:S3/cr" "@" "h/x",
                    "https://ad:123456/TAIL" "@" "h.test/", "https://ad:0/TAIL" "@" "h.test/",
                    "https://ad:/TAIL" "@" "h.test/", "https://ad:S3/api/TAIL" "@" "h.test/",
                    "https://ad:pw:12/TAIL" "@" "h.test/", "https://u:p" "@" "ss.test/api/TAIL" "@" "h/x",
                    "https://ad:12#TAIL" "@" "h.test/", "https://ad:12?TAIL" "@" "h.test/"):
            with self.subTest(url=url):
                self.assertMasked(url, url[8:url.rindex("@")])
                self.assertEqual(list(jsscan.endpoint_literals(f'a="{url}"')), [])
                got = self.js(f'a="{url}";fetch("{url}");')
                self.assertOnlyUrlPassword(got, url[8:url.rindex("@")])
        self.assertEqual([v for _, _, v in jsscan.endpoint_literals(
            'a="https://u:p' '@' 'ssw' '@' 'h.test/x";b="https://api.x.test/u/jane' '@' 'x.com";'
            'c="http://' '@' '/x";d="https://h.test/a;k=1#f"')],
            ["https://h.test/x", "https://api.x.test/u/{id}", "https://h.test/a"])
        self.assertEqual(jsscan.endpoint_literals("a='/api/u/a" "@" "b.cd;k=1?q'").__next__()[2], "/api/u/{id}")
        study, got = self.har([FT.har_entry("GET", "https://u:p" "@" "ss.test/api/TAIL" "@" "h/x"),
                               FT.har_entry("GET", "https://ad:12#TAIL" "@" "h.test/"),
                               FT.har_entry("GET", "https://ad:S3#TAIL" "@" "h.test/"),
                               FT.har_entry("GET", "https://ad:S3cr"), FT.har_entry("GET", "data:x,y")])
        self.assertOnlyUrlPassword(got, "TAIL", "S3cr")
        self.assertIn("4 URLs could not be read safely and were left out", study["coverage"]["notes"])
        self.assertIn("1 HAR entries without an http or websocket URL were not recorded", study["coverage"]["notes"])

    def test_ports_and_one_label_hosts_with_a_later_at_sign(self):
        at = "@"
        urls = [f"http://localhost:5173/{at}vite/client", f"http://localhost:3000/node_modules/{at}scope/p/i.js",
                f"https://api.test:8443/users?email=a{at}x.com", f"http://intranet/users/x?e=a{at}b.cd",
                "https://[::1]:8080/y", "https://h.test:65535/z", f"https://unpkg.com/{at}scope/pkg{at}1.2.3/x.js",
                f"https://h/users/{at}me", f"https://u:p{at}h.test/plain"]
        study, got = self.har([FT.har_entry("GET", u) for u in urls])
        self.assertEqual(set(got["web.endpoint"]), {
            f"GET localhost:5173/{at}vite/client", f"GET localhost:3000/node_modules/{at}scope/p/i.js",
            "GET api.test:8443/users", "GET intranet/users/x", "GET [::1]:8080/y", "GET h.test:65535/z",
            f"GET unpkg.com/{at}scope/pkg{at}1.2.3/x.js", f"GET h/users/{at}me", "GET h.test/plain"})
        self.assertNotIn("could not be read", " ".join(study["coverage"]["notes"]))
        self.assertEqual(jsscan.mask(f'"{urls[0]}"'), f'"{urls[0]}"')
        self.assertEqual([v for _, _, v in jsscan.endpoint_literals(f'a="https://ad.min?TAIL{at}h/x"')],
                         ["https://ad.min"])

    def test_an_address_that_is_no_host_and_port(self):
        for url in ("https://admin:S3cret", "https://admin:65536", "https://admin:", "https://a:b:80/x",
                    "https://admin:{S3cr#x", "https://us!er/x", "https://a;b=c/x"):
            with self.subTest(url=url):
                self.assertEqual(list(jsscan.endpoint_literals(f'a="{url}"')), [])
        got = [v for _, _, v in jsscan.endpoint_literals('a=`https://api.test:${port}/a`;b="https://api.test:{p}/b"')]
        self.assertEqual(got, ["https://api.test:${port}/a", "https://api.test:{p}/b"])

    def test_email_addresses_however_written(self):
        forms = ["jane" "@" "example.com", "jane%40example.com", "jane%2540example.com", "jane\\u0040example.com",
                 "jane\\x40example.com", "jane&#64;example.com", "jane&#x40;example.com", "jane&commat;example.com",
                 "jane%40example%2Ecom", "jane" "@" "example.com-2024", "jane" "@" "example.xn--p1ai", "jane" "@" "b.co",
                 "jane" "@" "example.com.", "jöne" "@" "example.com"]
        for form in forms:
            with self.subTest(form=form):
                self.assertEqual(jsscan.hide_emails(f"/{form}/").rstrip("./"), "/<email>")
                self.assertMasked(f"x {form} y", form.rstrip(".")[-8:])
                self.assertEqual(jsscan.path_of("/u/" + form), "/u/{id}")
        for plain in ("react@18.2.0", "%40types%2Fnode", "a@@b", "@scope/pkg", "a@b"):
            self.assertEqual(jsscan.hide_emails(plain), plain)

    def test_path_parameters_are_dropped(self):
        for path, out in (("/a;JSESSIONID=1/x", "/a/x"), ("/a;sid=S/x", "/a/x"), ("/a%3Btoken=T", "/a"),
                          ("/a%3bsid%3Dz;v", "/a;v"), ("/a;v/b", "/a;v/b")):
            self.assertEqual(jsscan.path_of(path), out, path)
        got = self.js('fetch("/api/a;sid=ZZ");r={path:"/p;token=ZZ"}')
        self.assertEqual((set(got["web.api-call"]), set(got["web.route"])), ({"ANY /api/a"}, {"/p"}))

    def test_file_paths_are_not_routes(self):
        bs = "\\"
        paths = ["C:/Users/" "janeroe/p/a.ts", "/C:/p/a.ts", "C|/p/a.ts", "file:/home/" "x", "FILE:x",
                 "/Users/" "janeroe/dev/app/Home.tsx", "/Users/" "janeroe/dev"]
        code = "".join(f'a={{path:"{p}"}};' for p in paths) + 'b={path:"C:' + bs * 2 + 'x"};'
        study, records = self.study(self.put("a.js", code))
        self.assertEqual(records, [])
        self.assertEqual(study["coverage"]["notes"], [web.LEFT_OUT[0].format(len(paths) + 1)])
        routes = ["/home/" "janeroe", "/Users/" ":id/edit", "/Users/" "{id}/edit", "/Users/" "janeroe", "/api/Users/" "a/b", "/c:d"]
        got = self.js("".join(f'a={{path:"{p}"}};' for p in routes))
        self.assertEqual(len(got["web.route"]), 5, sorted(got["web.route"]))  # the two parameter forms are one route
        study, records = self.study(self.put("n.html",
                                             '<script id="__NEXT_DATA__">{"page":"/Users/' 'janeroe/x"}</script>'))
        self.assertEqual([r["kind"] for r in records], ["web.framework"])
        self.assertIn(web.LEFT_OUT[0].format(1), study["coverage"]["notes"])
        study, _ = self.study(self.put("b.html", '<script id="__NEXT_DATA__">{"page":"/x' + bs * 2 + 'y"}</script>'))
        self.assertIn(web.LEFT_OUT[0].format(1), study["coverage"]["notes"])

    def test_frameworks_from_paths_outside_the_project(self):
        doc = {"sources": ["../../node_modules/react/i.js", "/srv/node_modules/vue/i.js",
                           "C:\\x\\node_modules\\svelte\\i.js", "../node_modules/next/dist/c.js",
                           "file:///x/@angular/core.js"]}
        _, records = self.study(self.put("a.map", json.dumps(doc)))
        self.assertEqual({r["key"] for r in records if r["kind"] == "web.framework"},
                         {"react", "vue", "svelte", "next", "angular"})

    def test_source_folders_that_would_name_a_person(self):
        doc = {"sources": ["C:janeroe/a.js", "webpack:///C:/janeroe/a.js", "a/C:/janeroe/b.js",
                           "webpack:///C|/Users/" "janeroe/a.js", "C|/janeroe/a.js", "users/janeroe/p/a.js",
                           "HOME/janeroe/p/a.js", "https://ad:S3#janeroe" "@" "h.test/a.js"]}
        _, records = self.study(self.put("a.map", json.dumps(doc)))
        self.assertEqual({r["key"]: r["data"]["sources"] for r in records}, {"(outside)": 8})

    def test_identifiers_as_json_keys_are_one_entry(self):
        body = {"1002003004": {"a": 1}, "9f8e7d6c5b4a39281706f5e4d3c2b1a0": {"b": "x"},
                "123e4567-e89b-12d3-a456-426614174000": {"a": "later"}, "jane@example.com-1": {"c": True},
                "jane_roe": 1, "list": [{"a%40b.cd": 1, "42": 2}]}
        e = FT.har_entry("GET", "https://a.test/x", resp_mime="application/json", resp_body=body)
        _, got = self.har([e])
        shape = got["web.payload-shape"]["GET a.test/x response"]["data"]["shape"]
        self.assertEqual(shape, {"{id}": {"a": "number", "b": "string", "c": "boolean"}, "jane_roe": "number",
                                 "list": [{"{id}": "number"}]})

    def test_long_field_names_stay_as_keys(self):
        stay = ["notificationPreferences", "two_factor_authentication_enabled", "shippingAddressPostalCode",
                "a-very-long-field-name-of-words", "deadbeefcafe", "abcdefabcdefabc"]
        ids = ["a8f3c2d19b7e4f60", "deadbeefdeadbeef", "123e4567-e89b-12d3-a456-426614174000",
               "abcdefab-cdef-abcd-efab-cdefabcdefab", "Zk3mQ9xTaLpWvNcRbHdYfGs1", "42", "jane" "@" "b.co"]
        body = dict({k: True for k in stay}, **{k: 1 for k in ids})
        _, got = self.har([FT.har_entry("GET", "https://a.test/x", resp_mime="application/json", resp_body=body)])
        shape = got["web.payload-shape"]["GET a.test/x response"]["data"]["shape"]
        self.assertEqual(sorted(shape), sorted(stay + ["{id}"]))

    def test_query_values_written_as_names(self):
        token = "dGVzdHRva2VudGVzdHRva2Vu"
        bare = [{"name": token + "==", "value": "x"}, {"name": token, "value": "="}, {"name": token},
                {"name": "a.b/" + token, "value": ""}, {"name": token + "%3D%3D", "value": ""},
                {"name": "no-value"}, {"name": "debug", "value": ""}, {"name": "n" * 101, "value": "1"}]
        e = FT.har_entry("GET", "https://a.test/x?debug&flag=&b+c")
        e["request"]["queryString"] = bare + [{"name": "flag", "value": ""}, {"name": "b c", "value": ""},
                                              {"name": "q.page", "value": "1"}]
        study, records = self.study(self.put("q.har", json.dumps({"log": {"entries": [e]}})))
        got = by_kind(records)
        self.assertEqual(got["web.endpoint"]["GET a.test/x"]["data"]["queryParams"], ["flag", "q.page"])
        self.assertIn(web.LEFT_OUT[1].format(9), study["coverage"]["notes"])
        self.assertNotIn(token, self.stored())

    def test_sign_in_words_are_read_before_templating(self):
        _, got = self.har([FT.har_entry("POST", "https://a.test/api/two-factor-authentication"),
                           FT.har_entry("GET", "https://a.test/x;jsessionid=1")])
        self.assertEqual(set(got["web.auth-step"]), {"POST a.test/api/{id}"})

    def test_hosts_order_cookies_and_entries(self):
        def page(url):
            return FT.har_entry("GET", url, resp_mime="text/html", resp_body="<p>")
        _, got = self.har([page("https://z.test/"), page("https://z.test/b"), page("https://a.test/")])
        self.assertEqual(set(got["web.host"]), {"a.test"})
        a = FT.har_entry("GET", "https://a.test/login")
        b = FT.har_entry("GET", "https://a.test/token")
        a["startedDateTime"], b["startedDateTime"] = "2026-01-01T10:00:00+02:00", "2026-01-01T09:00:00Z"
        first = FT.har_entry("GET", "https://a.test/token", resp_headers=[("Set-Cookie", "a=1")])
        first["startedDateTime"] = "2026-01-01T11:00:00Z"
        odd = FT.har_entry("GET", "https://a.test/s")
        odd["response"]["status"] = True
        study, got = self.har([a, first, b, odd, {"request": 1}, {"request": {}, "response": {}},
                               FT.har_entry("GET", "https://" + "h" * 256 + ".test/")])
        self.assertEqual({k: v["data"]["order"] for k, v in got["web.auth-step"].items()},
                         {"GET a.test/login": 1, "GET a.test/token": 2})
        self.assertTrue(got["web.auth-step"]["GET a.test/token"]["data"]["sets-cookie"])
        self.assertEqual(got["web.endpoint"]["GET a.test/s"]["data"]["statuses"], [])
        self.assertEqual(study["coverage"]["skipped"], {"malformed": 2})
        self.assertEqual(len(got["web.endpoint"]), 3)

    def test_mime_types_and_shape_keys_in_lists(self):
        e = [FT.har_entry("GET", f"https://a.test/{'abcd'[i]}", resp_mime=m, resp_body="x")
             for i, m in enumerate(("te<xt/x", "text/x y", "text/" + "a" * 100, "téxt/x"))]
        _, got = self.har(e)
        self.assertEqual([v["data"]["responseTypes"] for v in got["web.endpoint"].values()], [[]] * 4)

    def test_bounds_of_names_keys_paths_and_calls(self):
        got = self.js('t("a.' + "b" * 149 + '");isEnabled("' + "f" * 101 + '");xisEnabled("no");\n'
                      'r={path:"/' + "p/" * 150 + '"};fetch("/api/' + "a/" * 150 + '");x.open("FOO","/api/x");\n'
                      '<Route x="' + "y" * 400 + '" path="/far"/>;fetch("https://' + "h" * 256 + '.test/api/h");\n'
                      'fetch("/api/m",{a:"' + "z" * 300 + '",method:"PUT"});fetch("/api/n#frag/x");\n')
        self.assertNotIn("web.i18n-key", got)
        self.assertNotIn("web.flag", got)
        self.assertNotIn("web.route", got)
        self.assertEqual({k: v["data"]["host"] for k, v in got["web.api-call"].items()},
                         {"PUT /api/m": None, "ANY /api/n": None, "ANY /api/h": None})

    def test_next_data_page_and_a_block_too_deep(self):
        for page in ('"/' + "a" * 201 + '"', '"/a b"', "1"):
            _, records = self.study(self.put("n.html", f'<script id="__NEXT_DATA__">{{"page":{page}}}</script>'))
            self.assertEqual([r["kind"] for r in records], ["web.framework"], page)
        deep = "[" * 100000 + "]" * 100000
        study, records = self.study(self.put("d.html", f'<script id="__NEXT_DATA__">{deep}</script>'
                                                       '<script>fetch("/api/after")</script>'))
        self.assertIn("ANY /api/after", {r["key"] for r in records})
        self.assertEqual(study["coverage"]["skipped"], {})

    def test_the_lengths_and_small_cases_the_scans_keep(self):
        at = "@"
        self.assertMasked("x://u:" + "p" * 100 + at + "h", "ppp")
        self.assertMasked("x://us:p" + at + "ssTAIL" + at + "h/a", "ssTAIL")
        self.assertEqual(jsscan.mask("?a=Z&"), "?a=*&")
        self.assertEqual([v for _, _, v in jsscan.endpoint_literals('a="/api/x?k=QQ";b="/api/y#QQ"')], ["/api/x", "/api/y"])
        got = self.js('fetch("/api/a#' + "x" * 400 + '");fetch("/api/b?' + "y" * 3000 + '");')
        self.assertEqual(set(got["web.api-call"]), {"ANY /api/a"})  # a literal is at most 2048 characters (6.2 rule 7)

    def test_query_names_with_an_address_or_too_long(self):
        e = FT.har_entry("GET", "https://a.test/x")
        e["request"]["queryString"] = [{"name": "jane" "@" "b.co", "value": "1"}, {"name": "n n" * 40, "value": "1"}]
        _, records = self.study(self.put("q.har", json.dumps({"log": {"entries": [e]}})))
        self.assertEqual(by_kind(records)["web.endpoint"]["GET a.test/x"]["data"]["queryParams"], [])

    def test_each_record_found_looks_at_the_time(self):
        real, calls = safety.Budget.check_time, []
        with mock.patch.object(safety.Budget, "check_time", lambda self: calls.append(1) or real(self)):
            run_lane(self.put("m.js", "".join(f't("a.k{i}");' for i in range(300))))
        self.assertGreaterEqual(len(calls), 600)  # once when found, once when emitted
        entries = [FT.har_entry("GET", f"https://a.test/p{i}") for i in range(300)]
        del calls[:]
        with mock.patch.object(safety.Budget, "check_time", lambda self: calls.append(1) or real(self)):
            run_lane(self.put("m.har", json.dumps({"log": {"entries": entries}})))
        self.assertGreaterEqual(len(calls), 600)  # each entry, each record

    def test_a_port_out_of_range_is_not_a_url(self):
        _, got = self.har([FT.har_entry("GET", "https://a.test:99999/x")])
        self.assertEqual(got, {})

    def test_hermes_says_it_is_not_decoded(self):
        _, records = self.study(self.put("h.js", jsscan.HERMES_MAGIC + b"\x00x"))
        self.assertEqual([r["limitations"] for r in records], [[jsscan.HERMES_NOTE]])

    def test_the_time_limit_is_looked_at_in_every_loop(self):
        entries = [FT.har_entry("GET", "https://a.test/x") for _ in range(600)]
        files = {"a.har": json.dumps({"log": {"entries": entries}}),
                 "a.map": json.dumps({"sources": ["a/b.js"] * 2560})}
        counts = {}
        for name, text in files.items():
            real, calls = safety.Budget.check_time, []
            with mock.patch.object(safety.Budget, "check_time", lambda self: calls.append(1) or real(self)):
                run_lane(self.put(name, text))
            counts[name] = len(calls)
        self.assertGreaterEqual(counts["a.har"], 601)  # each entry and the record
        self.assertGreaterEqual(counts["a.map"], 11)  # each 256 sources and the record

    def test_a_file_the_time_limit_stopped_is_noted(self):
        path = self.put("s.js", 'var k="' + FT.SECRETS["aws-key"] + '";' + 't("a.b");\n' * 30000)
        ticks = iter(range(10 ** 9))
        study, records = self.study(path, clock=lambda: next(ticks), time_limit=15)
        self.assertEqual((study["coverage"]["stoppedBy"], records), ("time-limit", []))
        self.assertIn(web.STOPPED, study["coverage"]["notes"])

# ------------------------------------------------------------------------------------------------ hostile inputs

FIVE_MIB = 5 * 2 ** 20
# every regex of web.py and jsscan.py: name -> (literal prefix, filler of its class, terminator)
REGEX_CASES = {
    "jsscan._PATH_BACKSLASH": [("path:", " ", '"'), ('path:"', "a", "\\")],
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
    "jsscan._AT": [("%", "25", "40"), ("&#", "0", "64;"), ("@", "a", "."), ("\\", "u", "0040")],
    "jsscan._SCHEME": [("Basic", " ", '"'), ('Bearer "', " ", "+")],
    "jsscan._QUERY_HEAD": [("?a=", "a", "&"), ("?", "a", "=")],
    "jsscan._SECRET_NAME": [("token", "a", "="), ("password=", "a", '"'), ('pwd="', "a", '"'), ("secret", " ", ":")],
    "jsscan._HTML_VALUE": [("value", " ", "="), ('content="', "a", '"'), ("value=", "a", "&")],
    "web._AUTH_PATH": [("logi", "a", "n")],
    "web._SCRIPT_OPEN": [("<script", "a", ">"), ("<script>", "a", "</script>"), ("<script ", " ", ">")],
    "web._SCRIPT_CLOSE": [("</script", "a", ">")],
    "web._SCRIPT_TYPE": [("type", " ", "="), ("type=", "a", '"')],
}
# shapes that would make a hand-written loop quadratic
HAND_CASES = ["a@", "a%40", "a%40b.cd", "token:[", '"Basic "+', 'token="x"+', 'password:\\"', "://a:1#@", "path:\"/a;x=", 
              "@" + "a" * 3 + ".bc", "://", "://" + "a" * 2000, "?a=", "token=", 'token="', "password:'", "<script>",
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
            fact = 'fetch("/api/z");\n'  # without a fact there is no excerpt copy, so no masking
            text = (fact + piece * (FIVE_MIB // len(piece) + 1))[:FIVE_MIB]
            for suffix in (".js", ".html"):
                with self.subTest(piece=piece[:30], suffix=suffix):
                    path = self.put(f"{i}/a{suffix}", text)
                    started = time.monotonic()
                    study, _ = run_lane(path)
                    took = time.monotonic() - started
                    self.assertLess(took, 30.0, f"{took:.1f} s")  # many scans together; each within 10 s
                    self.assertNotIn("time-limit", study)

    def test_a_long_literal_passed_many_times(self):
        text = '"/api/' + "a/" * 100000 + '?x"'
        started = time.monotonic()
        copy = jsscan.excerpt_copy(text, [(0, len(text))] * 800, hide=[(1, 2)] * 800)
        self.assertLess(time.monotonic() - started, self.BOUND)
        self.assertEqual((len(copy), copy[:6], copy[-3:]), (len(text), '"*api/', '?*"'))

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
