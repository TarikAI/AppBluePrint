"""W2-S: the source lane (contract 6.4) and `study trace`: every kind from the repo fixture, the import graph, the
readers of each language on text that tries to fool them, the project root with and without git, limits, leaks,
determinism, a damaged graph.json, and the time of every regular expression and scanner on its worst input.
"""
import contextlib
import functools
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import support as S

import fixtures_archives as FA
import fixtures_text as FT
import test_evidence as TE
import test_study_core as TC
from bp import core, data as data_scan, evidence, plan
from bp.core import BlueprintError
from bp.study import engine, safety, source, trace

SID = "S-repo"
OWN_SOURCES = (S.PACKAGE / "study" / "source.py", S.PACKAGE / "study" / "trace.py")
GIT = shutil.which("git")
NL = chr(10)


class Base(TC.TempProject):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()

    def lane(self, files=None, target=None, sid=SID, **kw):
        """Study a folder of {path: text}; self.recs, self.graph and self.cov hold what was stored."""
        for rel, text in (files or {}).items():
            self.put(rel, text, target or self.repo)
        kw.setdefault("own", True)
        study = self.study(target=target or self.repo, lanes=[source], study_id=sid, replace=True, **kw)
        self.recs = evidence.load(self.root, sid)
        self.cov = study["coverage"]
        path = evidence.study_dir(self.root, sid) / "graph.json"
        self.graph = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        return self.recs

    def keys(self, kind, path=None):
        return sorted(r["key"] for r in self.recs if r["kind"] == kind and path in (None, r["source"]["path"]))

    def one(self, kind, key):
        found = [r for r in self.recs if r["kind"] == kind and r["key"] == key]
        self.assertEqual(len(found), 1, (kind, key))
        return found[0]

    def trace(self, seed, depth=3, sid=SID):
        return trace.trace(self.root, seed, sid, depth)[0]

    def fails(self, error, fn, *args, **kw):
        with self.assertRaises(BlueprintError) as caught:
            fn(*args, **kw)
        self.assertEqual(caught.exception.error, error, caught.exception.message)
        return caught.exception

    def note(self, text):
        self.assertTrue(any(text in n for n in self.cov["notes"]), (text, self.cov["notes"]))


def scan(text, family="js"):
    return source._scan(text, family)


def specs(fn, text, family):
    return [x[1] for x in fn(scan(text, family))]


def named(seed, slug):
    """The file a trace of seed is stored in."""
    return f"{slug}-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:8]}.json"


js = functools.partial(specs, source.js_imports, family="js")
py = functools.partial(specs, source.py_imports, family="python")
go = functools.partial(specs, source.go_imports, family="go")
rust = functools.partial(specs, source.rust_imports, family="rust")


# ------------------------------------------------------------------------------------------------ the fixture

class FixtureTest(Base):
    def test_every_record_of_the_repo_fixture_and_no_other(self):
        _, facts = FT.make_repo(self.repo)
        self.lane()
        want = {(path, kind, key): data for path, kinds in facts["records_by_path"].items()
                for kind, found in kinds.items() for key, data in found.items()}
        want.update({(None, kind, key): data for kind in ("source.language", "source.framework")
                     for key, data in facts["kinds"][kind].items()})
        got = {(r["source"]["path"], r["kind"], r["key"]): r["data"] for r in self.recs}
        self.assertEqual(len(got), len(self.recs))
        self.assertEqual(got, want)
        self.assertEqual({r["kind"] for r in self.recs}, set(source.KINDS))
        self.assertEqual(self.graph["files"], facts["files"])
        self.assertEqual(self.graph["tests"], sorted(facts["graph"]["tests"]))
        for part in ("imports", "unresolved", "routes"):
            self.assertEqual(self.graph[part], {k: sorted(v) for k, v in facts["graph"][part].items()}, part)
        self.assertFalse(set(facts["no_route_files"]) & set(self.graph["routes"]))
        self.assertEqual(self.cov["filesSeen"], len(facts["files"]))
        self.assertEqual(self.cov["filesSkipped"], 0)
        self.assertFalse(self.cov["truncated"])
        for r in self.recs:
            self.assertEqual((r["basis"], r["coverage"], r["limitations"]), ("observed", "complete", []))
            self.assertEqual(r["source"]["digest"] is None, r["source"]["path"] is None)

    def test_records_name_the_line_they_were_read_from(self):
        FT.make_repo(self.repo)
        self.lane()
        for kind, key, line, excerpt in (
                ("source.route", "GET /health", 10, 'app.get("/health"'),
                ("source.route", "DELETE /flask/items/{item_id}", 13,
                 '@app.route("/flask/items/<int:item_id>", methods=["DELETE"]'),
                ("source.env", "STRICT_VALIDATION", 2, None),
                ("source.entry", "services/rust/src/main.rs", 6, "fn main("),
                ("source.table", "notes", 1, 'model Note { ... @@map("notes")')):
            src = self.one(kind, key)["source"]
            self.assertEqual(src["line"], line, key)
            if excerpt:
                self.assertEqual(src["excerpt"], excerpt)

    def test_malformed_repository(self):
        _, facts = FT.make_repo(self.repo, "malformed")
        self.lane()
        self.assertEqual(self.cov["skipped"], {"binary": 1, "malformed": 2})
        for rel in facts["skips"]:
            self.note(rel)
        for rel in facts["no_skip_files"]:
            self.assertFalse(any(rel in n for n in self.cov["notes"]))
        self.assertEqual(self.graph["imports"], facts["graph"]["imports"])
        for key in facts["kinds"]["source.route"]:
            self.one("source.route", key)
        bad = self.one("source.route", "GET /after-bad-bytes")
        self.assertEqual((bad["coverage"], bad["limitations"]), ("partial", [safety.UTF8_NOTE]))
        self.assertIn("/end-of-line", self.one("source.route", "GET /end-of-line")["source"]["excerpt"])

    def test_empty_repository_and_empty_folder(self):
        self.lane()
        self.assertEqual((self.recs, self.graph["files"]), ([], []))
        FT.make_repo(self.repo, "empty")
        self.lane()
        self.assertEqual((self.recs, self.graph["files"]), ([], ["README.md"]))

    def test_a_file_is_not_a_target_of_this_lane(self):
        p = self.put("a.js", "x", self.tmp)
        self.fails("target-unsupported", self.study, target=p, lanes=[source], own=True)


# ------------------------------------------------------------------------------------------------ reading text

class ScannerTest(unittest.TestCase):
    def test_comments_are_blanked_and_nothing_moves(self):
        for family, text, gone, kept in (
                ("js", "a /* x\ny */ b // z\nc", "xyz", "abc"), ("python", "a # x\nb", "x", "ab"),
                ("rust", "a /* x /* y */ z */ b", "xyz", "ab"), ("go", "a // x\nb /* y */", "xy", "ab"),
                ("php", "a # x\n#[b] // y", "xy", "ab"), ("sql", "a -- x\nb /* y */", "xy", "ab"),
                ("c", "a /* x /* y */ b", "xy", "ab"), ("nested", "a /* x /* y */ z */ b", "xyz", "ab")):
            code = scan(text, family).code
            self.assertEqual(len(code), len(text), family)
            self.assertEqual([i for i, c in enumerate(code) if c == "\n"], [i for i, c in enumerate(text) if c == "\n"])
            self.assertFalse(set(gone) & set(code), (family, code))
            self.assertTrue(set(kept) <= set(code), (family, code))

    def test_a_comment_mark_in_a_string_is_text(self):
        for family, text in (("js", 'a("//x"); b("/*"); c'), ("js", "`//${d /* no */}`; c"), ("python", "a('#'); c"),
                             ("go", "a(`//`); c"), ("rust", 'r#"//"#; \'"\'; c'), ("sql", "'--'; c"),
                             ("js", "/[/*]/.test(x); c"), ("js", "x = a\n  .replace(/\\/\\//g, 1); c"),
                             ("python", '"""\n# " \' \n"""; c')):
            self.assertTrue(scan(text, family).code.rstrip().endswith("c"), text)

    def test_strings_are_known(self):
        for family, text, inside in (("js", "a 'S' b", "S"), ("js", "`S${b}S`", "S"), ("js", "a = /S/", "S"),
                                     ("python", "'''\nS\n'''", "S"), ("rust", 'r"S\\"; b', "S"), ("sql", "'S''S'", "S"),
                                     ("go", "`\nS\n` b", "S")):
            src = scan(text, family)
            for i, c in enumerate(text):
                self.assertEqual(src.in_string(i), c in inside, (text, i)) if c in "Sb" else None

    def test_a_backslash_before_three_quotes(self):
        for quotes in ("\'" * 3, '"' * 3):
            self.assertEqual(py(f"x = {quotes}a\\{quotes}\nimport no\n{quotes}\nimport yes"), ["yes"])
            self.assertEqual(py(f"x = {quotes}a\\\\{quotes}\nimport yes"), ["yes"])

    def test_a_stray_quote_ends_with_its_line(self):
        for family in ("js", "python", "go"):
            src = scan("don't\nx 'S'", family)
            self.assertFalse(src.in_string(6))
            self.assertTrue(src.in_string(9))
            self.assertFalse(src.unclosed)

    def test_an_unclosed_block_is_said(self):
        for family, text in (("js", "a /* b"), ("js", "a `b"), ("python", "a '''b"), ("go", "a `b"), ("rust", 'r#"b"'),
                             ("rust", 'a "b'), ("sql", "a /* b"), ("nested", "/* /* */")):
            self.assertTrue(scan(text, family).unclosed, text)
        for family, text in (("js", "a /* b */ `c`"), ("rust", "fn a<'x>(b: &'x str) {}"), ("python", "''''a'''")):
            self.assertFalse(scan(text, family).unclosed, text)

    def test_code_after_an_unclosed_template_is_still_read(self):
        self.assertEqual(js("<p>it`s</p>\nimport a from './a'\n// import b from './b'"), ["./a"])

    def test_a_regular_expression_with_a_quote_after_a_condition(self):
        for quote in "'\"`":
            text = f"if (x) /[{quote}]/.test(y);\nimport 'a';\nif (x) /{quote}/g.exec(y)\nq(`z`); import 'b'"
            self.assertEqual(js(text), ["a", "b"], quote)
        self.assertEqual(js("x = (a) / b / c.test(d); import 'a'; y = (a) / 'x'.length; import 'b'"), ["a", "b"])

    def test_division_and_jsx_are_not_regular_expressions(self):
        for text in ("a = b / 2; import('x') / 3", "a = (b) / 2; import('x') / 3", "<a></a>; import('x'); </b>",
                     "<br/>; import('x'); '/'", "x.return / 1; import('x'); 1 / 2", "'a' / 2; import('x'); 1 / 2",
                     "a /* c */ / 2; import('x'); 1 / 2", "`a` / 2; import('x'); 1 / 2", "`${a}` / 2; import('x'); 1 / 2",
                     "/a/ / 2; import('x'); 1 / 2", "a = /[ b\nimport('x'); c ]/"):
            self.assertEqual(js(text), ["x"], text)
        for text in ("return /import('x')/", "a = /[/]import('x')/", "x => /import('x')/", "/import('x')/",
                     "a = // c\n /import('x')/", "/* c */ /import('x')/", "`${/import('x')/}`", "`${a}${/import('x')/}`"):
            self.assertEqual(js(text), [], text)


class ImportsTest(unittest.TestCase):
    def test_javascript(self):
        for text, want in (
                ("import a from 'x'", ["x"]), ('import a, { b as c } from "x"', ["x"]), ("import * as a from 'x'", ["x"]),
                ("import type { A } from './t'", ["./t"]), ("import {\n a,\n // no\n b\n} from 'x'", ["x"]),
                ("import 'x'", ["x"]), ('import"x"', ["x"]), ("export * from 'x'", ["x"]), ("export {a} from'x'", ["x"]),
                ("import('x')", ["x"]), ("import( /* chunk */ `x` )", ["x"]), ("require('x').y", ["x"]),
                ("const {...a} = {...require('x')}", ["x"]), ("import('x', { with: {} })", ["x"]),
                ("a.require('x')", []), ("$import('x')", []), ("$require('x')", []), ("import(`x${1}`)", []),
                ("require('x' + y)", []), ("import(name)", []), ("export const a = 'x'", []), ("export 'x'", []),
                ("// import a from 'x'", []), ("/* require('x') */", []), ("'import(\"x\")'", []),
                ("import afrom 'x'", []), ("import { from } from 'x'", ["x"]), ("import from from 'x'", ["x"]),
                ("import ''", []), ("import.meta.env; x = 'y'", []), ("import a from 'x\ny'", []),
                ("export function f() {}\nimport a from 'x'", ["x"])):
            self.assertEqual(js(text), want, text)

    def test_python(self):
        for text, want in (
                ("import a", ["a"]), ("import a.b as c, d", ["a.b", "d"]), ("import a, \\\n  b", ["a", "b"]),
                ("from a.b import c", ["a.b"]), ("from .x import y", [".x"]), ("from . import y", ["."]),
                ("from ... import y", ["..."]), ("from .import y", ["."]), ("from ..a.b import (\n c,\n)", ["..a.b"]),
                ("if a: import b", ["b"]), ("a = 1; import b", ["b"]), ("    import b", ["b"]),
                ("# import a", []), ("'''\nimport a\n'''", []), ("yield from a.b", []), ("raise X from import_", []),
                ("ximport a", []), ("import_a = 1", []), ("import assets", ["assets"]), ("import .a", []),
                ("import a # b, c", ["a"])):
            self.assertEqual(py(text), want, text)

    def test_go_and_rust(self):
        for text, want in (
                ('import "fmt"', ["fmt"]), ('import f "fmt"', ["fmt"]), ('import . "fmt"', ["fmt"]),
                ('import (\n\t"a"\n\t_ "b" // c\n\t// "no"\n\tx "d"; "e"\n)\n"f"', ["a", "b", "d", "e"]), ("import ()", []),
                ('// import "a"', []), ('x := `\nimport "a"\n`', []), ("import `a`", ["a"])):
            self.assertEqual(go(text), want, text)
        for text, want in (("mod a;", ["mod a"]), ("pub(crate) mod a ;", ["mod a"]), ("mod a { }", []),
                           ("// mod a;", []), ('"mod a;"', []), ("amod b;", [])):
            self.assertEqual(rust(text), want, text)


class ResolveTest(Base):
    def imports(self, files, of):
        self.lane(files)
        return self.graph["imports"].get(of, []), self.graph["unresolved"].get(of, [])

    def test_javascript_extensions_and_folders(self):
        self.lane({"src/a.js": "import './b'; import './c.js'; import './d'; import '..'; import './e/'; import './no';"
                               "import './b.ts'; import '../../out'; import './e'; import '/src/b.ts'",
                   "src/b.ts": "", "src/b.js": "", "src/c.js": "", "src/d/index.tsx": "", "index.js": "",
                   "src/e.js": "", "src/e/index.js": "", "out.js": ""})
        self.assertEqual(self.graph["imports"], {"src/a.js": ["index.js", "src/b.ts", "src/c.js", "src/d/index.tsx",
                                                              "src/e.js", "src/e/index.js"]})
        self.assertEqual(self.graph["unresolved"], {"src/a.js": ["../../out", "./no", "/src/b.ts"]})

    def test_tsconfig_aliases(self):
        config = ('{ // comment\n "compilerOptions": { "baseUrl": "./src", /* x */ "paths": {"@/*": ["*"], '
                  '"@/deep/*": ["other/*", "deep2/*"], "~*": ["*"], "exact": ["b"], "x*y*": ["b"], "*.gen": ["gen/*"],'
                  ' "bad": 5, "no/*": [5, "../../up/*"],},}, }')
        files = {"web/tsconfig.json": config, "web/src/b.ts": "", "web/src/deep2/c.ts": "", "web/src/gen/g.ts": "",
                 "web/src/a.ts": "import '@/b'; import '@/deep/c'; import '~b'; import 'exact'; import 'g.gen';"
                                 "import 'no/x'; import '@/none'",
                 "a.ts": "import '@/b'", "b.ts": ""}
        self.assertEqual(self.imports(files, "web/src/a.ts"),
                         (["web/src/b.ts", "web/src/deep2/c.ts", "web/src/gen/g.ts"], ["@/none", "exact", "no/x"]))
        self.assertEqual(self.graph["unresolved"]["a.ts"], ["@/b"])
        self.assertEqual(self.cov["skipped"], {})

    def test_an_alias_whose_two_ends_overlap_in_the_specifier(self):
        self.lane({"tsconfig.json": '{"compilerOptions": {"paths": {"aba*ba": ["src/x"]}}}', "src/x.ts": "", "a.ts": "import 'aba'",
                   "b.ts": "import 'ababa'"})
        self.assertEqual((self.graph["imports"], self.graph["unresolved"]), ({"b.ts": ["src/x.ts"]}, {"a.ts": ["aba"]}))

    def test_a_tsconfig_of_the_wrong_shape(self):
        for text in ("[]", "5", '{"compilerOptions": 5}', '{"compilerOptions": {"paths": [1], "baseUrl": 3}}',
                     '{"compilerOptions": {"baseUrl": "../../..", "paths": {"@/*": ["*"]}}}'):
            self.assertEqual(self.imports({"tsconfig.json": text, "a.ts": "import '@/b'", "b.ts": ""}, "a.ts"),
                             ([], ["@/b"]), text)
        with mock.patch.object(source, "ALIAS_MAX", 1):
            self.imports({"tsconfig.json": '{"compilerOptions": {"paths": {"a/*": ["*"], "@/*": ["*"]}}}'}, "a.ts")
        self.note("only the first 1 path aliases")

    def test_python(self):
        self.lane({"pkg/sub/a.py": "from . import x\nfrom .b import x\nfrom ..c import x\nimport top\nimport pkg.c\n"
                                   "from .... import x\nfrom ..nope import x\nimport b\nfrom .. import x",
                   "pkg/sub/__init__.py": "", "pkg/__init__.py": "", "pkg/sub/b.py": "", "pkg/c.py": "",
                   "top/__init__.py": ""})
        self.assertEqual(self.graph["imports"]["pkg/sub/a.py"],
                         ["pkg/__init__.py", "pkg/c.py", "pkg/sub/__init__.py", "pkg/sub/b.py", "top/__init__.py"])
        self.assertEqual(self.graph["unresolved"]["pkg/sub/a.py"], ["....", "..nope", "b"])

    def test_go_uses_the_nearest_module(self):
        self.lane({"go.mod": "module example.test/a // x\n", "in/go.mod": "module example.test/b\n",
                   "main.go": 'package main\nimport ("example.test/a/lib"; "example.test/ab"; "example.test/b/x")',
                   "lib/l2.go": "", "lib/l1.go": "", "lib/l_test.go": "", "b/b.go": "", "in/x/x.go": "",
                   "in/m.go": 'import "example.test/b/x"\nimport "example.test/b"'})
        self.assertEqual(self.graph["imports"], {"main.go": ["lib/l1.go", "lib/l2.go"], "in/m.go": ["in/m.go", "in/x/x.go"]})
        self.assertEqual(self.graph["unresolved"], {"main.go": ["example.test/ab", "example.test/b/x"]})

    def test_rust(self):
        self.assertEqual(self.imports({"src/lib.rs": "mod a;\nmod b;\nmod c;", "src/a.rs": "", "src/b/mod.rs": ""},
                                      "src/lib.rs"), (["src/a.rs", "src/b/mod.rs"], ["mod c"]))


class RoutesTest(Base):
    def routes(self, files):
        self.lane(files)
        return self.graph["routes"]

    def test_express_and_fastify(self):
        found = source.js_routes(scan(
            "app.get('/a', h); app.get('name'); app.get('/set'); app.use(mw); router.post(\n '/b', h);\n"
            "usersRouter.put(`/c`, h); server.delete('/d', h); fastify.get<{ P: A }>('/e', h); app\n .patch('/f', h);"
            "axios.get('/no', h); client.get('/no', h); // app.get('/no', h)\n x = \"app.get('/no', h)\";"
            "app.all('*', h); app.get(`/no${1}`, h); app.use('', h); app.get('no', h); app.head('/g',h)"))
        self.assertEqual([x[1:3] for x in found], [
            ("get", "/a"), ("post", "/b"), ("put", "/c"), ("delete", "/d"), ("get", "/e"), ("patch", "/f"), ("all", "*"),
            ("use", ""), ("head", "/g")])

    def test_flask_fastapi_and_django(self):
        text = NL.join((
            '@app.route("/a")', '@bp.route("/b", methods=("GET", \'post\',))', '@app.route("/c", methods=M)',
            '@app.route("/d", methods=["GET", X])', '@app.route(rule="/e", strict=f(1), methods=["PUT"])',
            '@api.router.get(', '    path="/f",', ')', '# @app.get("/no")', '"""', '@app.get("/no")', '"""', 'x = 1 @app.get("/no")',
            '@app.get(f"/no")', '@app.get("/no" + x)', '@app.get("no")', '@app.get("")', '@app.route("/g", my_methods=["PUT"])',
            'path("no/", x)', ""))
        self.assertEqual(self.routes({"m.py": text})["m.py"], sorted([
            "GET /a", "GET /b", "POST /b", "ANY /c", "ANY /d", "PUT /e", "GET /f", "GET /", "GET /g"]))
        django = 'from django.urls import path\nu = [path("a/<int:x>/", v), re_path("no", v), os.path("no", v), path(v)]'
        self.assertEqual(self.routes({"m.py": django})["m.py"], ["ANY /a/{x}"])
        self.assertEqual(self.routes({"m.py": "", "x/urls.py": 'path("b", v)'}), {"x/urls.py": ["ANY /b"]})

    def test_axum(self):
        text = ('r.route("/a", get(h).post(f(1)).delete(x)).route("/b", routing::put(h)).route("/c", svc)\n'
                '// .route("/no", get(h))\n.route("no", get(h)).route("/d")')
        self.assertEqual(self.routes({"m.rs": text})["m.rs"], ["ANY /c", "DELETE /a", "GET /a", "POST /a", "PUT /b"])

    def test_rails(self):
        text = 'get "/a", to: "x"\n  post("/b")\nget :no\nx.get "/no"\n# get "/no"\nget "/#{no}"\ndelete \'c\''
        self.assertEqual(self.routes({"config/routes.rb": text, "spec.rb": text}),
                         {"config/routes.rb": ["DELETE /c", "GET /a", "POST /b"]})
        self.assertEqual(self.routes({"engine.rb": 'X.routes.draw do\n get "/e"\nend', "config/routes/api.rb": "get '/f'",
                                      "config/routes.rb": ""}), {"engine.rb": ["GET /e"], "config/routes/api.rb": ["GET /f"]})

    def test_next_file_routes_need_next(self):
        files = {"web/package.json": '{"dependencies": {"next": "1"}}', "web/src/app/a/page.tsx": "",
                 "web/src/app/layout.tsx": "", "web/src/app/a/layout.tsx": "", "web/src/app/b/route.js":
                 "export const GET = 1;\n// export const PUT = 1\nexport async function POST() {}\nexport const get = 1",
                 "web/pages/index.js": "", "web/pages/a/index.js": "", "web/pages/api.js": "", "web/pages/_error.js": "",
                 "web/pages/x.test.js": "", "web/pages/t.d.ts": "", "web/pages/a/_app.js": "", "web/pages/style.css": "",
                 "web/src/app/(.)photo/page.tsx": "", "web/src/app/_p/page.tsx": "",
                 "plain/package.json": "{}", "plain/pages/no.js": "", "plain/app/page.js": "", "plain/app/layout.js": ""}
        self.assertEqual(self.routes(files), {
            "web/src/app/a/page.tsx": ["GET /a"], "web/src/app/b/route.js": ["GET /b", "POST /b"],
            "web/pages/index.js": ["GET /"], "web/pages/a/index.js": ["GET /a"], "web/pages/api.js": ["ANY /api"],
            "web/pages/a/_app.js": ["GET /a/_app"]})
        self.assertEqual(self.keys("source.entry"), ["web/src/app/layout.tsx"])
        self.note("intercepting")
        shutil.rmtree(self.repo)
        self.assertEqual(self.routes({"package.json": "{", "pages/a.js": ""}), {"pages/a.js": ["GET /a"]})

    def test_a_route_written_twice_in_a_file_is_one_record(self):
        self.lane({"a.js": "app.get('/x', h);\napp.get('/x', h)", "b.js": "\napp.get('/x', h)"})
        self.assertEqual([(r["source"]["path"], r["source"]["line"]) for r in sorted(
            self.recs, key=lambda r: str(r["source"]["path"])) if r["kind"] == "source.route"], [("a.js", 1), ("b.js", 2)])


class ManifestTest(Base):
    def frameworks(self, name, text):
        self.lane({name: text})
        return self.keys("source.framework")

    def test_only_dependencies_count(self):
        for name, text, want in (
                ("package.json", '{"name": "react", "peerDependencies": {"vue": "1"}, "devDependencies": {"expo": "1"}}', ["expo"]),
                ("package.json", '{"dependencies": ["react"], "devDependencies": 5}', []), ("package.json", "[]", []),
                ("requirements-dev.txt", "# flask\nDjango >= 4\nflask-login\nfastapi[all]==1", ["django", "fastapi"]),
                ("pyproject.toml", '[project]\nname = "flask"\nkeywords = ["django"]\ndependencies = [\n "fastapi>=1", # "flask"\n]',
                 ["fastapi"]),
                ("pyproject.toml", '[tool.poetry.dependencies]\nflask = "^2"\n[tool.x]\ndjango = 1', ["flask"]),
                ("pyproject.toml", '[project.optional-dependencies]\nweb = ["Django"]\n[project.scripts]\na = "flask"', ["django"]),
                ("Cargo.toml", '[package]\nname = "axum"\n[dev-dependencies]\nactix-web = "4"\n[dependencies.tauri]\nversion = "1"\n'
                 '# axum = "1"', ["actix-web", "tauri"]),
                ("go.mod", "module github.com/gin-gonic/gin\nrequire github.com/labstack/echo/v4 v4.1.0\n"
                 "replace github.com/go-chi/chi => ../chi", ["echo"]),
                ("Gemfile", "# gem 'rails'\ngem 'rails-i18n'", []), ("Gemfile", "gem('rails', '7')", ["rails"]),
                ("pubspec.yaml", "# flutter:\nname: my_flutter", []), ("pubspec.yaml", "dependencies:\n  flutter:\n", ["flutter"]),
                ("build.gradle.kts", '// "com.android.application"', []),
                ("build.gradle.kts", 'id("com.android.application")', ["android"])):
            shutil.rmtree(self.repo)
            self.assertEqual(self.frameworks(name, text), want, (name, text))

    def test_every_framework_id_is_a_canonical_one(self):
        from bp.study import keys
        ids = set(source.NPM_FRAMEWORKS.values()) | set(source.PY_FRAMEWORKS) | set(source.RUST_FRAMEWORKS) \
            | set(source.GO_FRAMEWORKS.values()) | {"rails", "flutter", "android"}
        self.assertLessEqual(ids, set(keys.FRAMEWORKS))

    def test_entry_files_of_package_json(self):
        self.lane({"p/package.json": '{"main": "lib", "bin": "./cli.js", "scripts": {"start": "node --x \'srv.js\' cli.js"}}',
                   "p/lib/index.js": "", "p/cli.js": "", "p/srv.js": "", "srv.js": "",
                   "q/package.json": '{"main": "dist/no.js", "bin": {"a": "tool", "b": 5}, "scripts": {"start": "/srv.js"}}',
                   "q/tool": "x", "r/package.json": '{"main": "a.js", "bin": "a.js"}', "r/a.js": "",
                   "s/package.json": '{"main": 5, "bin": 7, "scripts": 6}'})
        self.assertEqual({r["key"]: r["data"]["via"] for r in self.recs if r["kind"] == "source.entry"},
                         {"p/lib/index.js": "main", "p/cli.js": "bin", "p/srv.js": "scripts.start", "r/a.js": "main"})
        self.note("2 entry file(s) named by a package.json")

    def test_main_functions(self):
        self.lane({"a.py": "if __name__ == '__main__':\n  x()", "b.py": "# if __name__ == '__main__':",
                   "c.py": "s = '''\nif __name__ == \"__main__\":\n'''", "d.py": "if (__name__ == '__main__'): x()",
                   "a.rs": "async fn main() {}", "b.rs": "// fn main()", "c.rs": "fn main_loop() {}",
                   "a.go": "func main() {}", "b.go": "func mainly() {}"})
        self.assertEqual(self.keys("source.entry"), ["a.go", "a.py", "a.rs", "d.py"])
        self.assertIn("__main__", self.one("source.entry", "a.py")["source"]["excerpt"])

    def test_android_manifest(self):
        ns = 'xmlns:android="http://schemas.android.com/apk/res/android"'
        flt = ('<intent-filter><action android:name="android.intent.action.MAIN"/>'
               '<category android:name="android.intent.category.%s"/></intent-filter>')
        app = "".join(f'<{tag} android:name="{name}">{flt % cat}</{tag}>' for tag, name, cat in (
            ("activity", ".Main", "LAUNCHER"), ("activity", "Short", "LAUNCHER"), ("activity-alias", "b.Full", "LAUNCHER"),
            ("activity", ".Tv", "LEANBACK_LAUNCHER"), ("service", ".S", "LAUNCHER")))
        text = f'<manifest {ns} package="a.b"><application>{app}</application></manifest>'
        self.lane({"x/AndroidManifest.xml": text})
        self.assertEqual(self.keys("source.entry"), [f"x/AndroidManifest.xml#{n}" for n in ("a.b.Main", "a.b.Short", "b.Full")])
        for bad, why in (('<!DOCTYPE x [<!ENTITY a "b">]>' + text, "DOCTYPE or ENTITY refused"), (text[:-5], "parsed")):
            self.lane({"x/AndroidManifest.xml": bad})
            self.assertEqual((self.keys("source.entry"), self.cov["skipped"]), ([], {"malformed": 1}))
            self.note(why)

    def test_an_entity_without_a_doctype_is_refused(self):
        with self.assertRaisesRegex(safety.Skip, ""):
            source.launchers("<manifest><!-- <!ENTITY a 'b'> --></manifest>")

    def test_deep_json_is_a_skip(self):
        self.lane({"package.json": '{"a":' * 100000, "tsconfig.json": "[" * 100000, "a.js": "app.get('/x', h)"})
        self.assertEqual(self.cov["skipped"], {"depth": 2})
        self.one("source.route", "GET /x")


class TablesTest(Base):
    def test_schema_files_and_uses(self):
        self.lane({"db/1.sql": "-- create table no (a int)\nCREATE TABLE a (x int);\ncreate table if not exists s.\"b\" (x int);\n"
                               "DROP TABLE a;\nCREATE VIEW v AS SELECT 1;",
                   "p.prisma": "// model No {\n// }\n\nmodel  User {\n\n  id Int\n}\nmodel Odd {\n  @@map(\"odd name\")\n}\nmodel Open {",
                   "a.js": "// select * from b\nq('update b set x = 1'); prisma.user.findMany()", "b.py": "from b import x\nimport b",
                   "c.py": "q('select 1 from v')", "d.md": "select * from b", "e.js": "import x from 'b'",
                   "f.ts": "db.from('odd name').insert(1)", "g.js": "x.Bx"})
        self.assertEqual({(r["source"]["path"], r["key"], r["source"]["line"]): r["data"]["access"] for r in self.recs
                          if r["kind"] == "source.table"},
                         {("db/1.sql", "b", 3): None, ("db/1.sql", "v", 5): None, ("p.prisma", "user", 4): None,
                          ("p.prisma", "odd name", 8): None, ("a.js", "b", None): "write", ("a.js", "user", None): "read",
                          ("c.py", "v", None): "read", ("f.ts", "odd name", None): "write"})
        self.assertEqual([r["limitations"] for r in self.recs if r["source"]["path"] == "p.prisma"], [[source.UNCLOSED]] * 2)
        self.note("p.prisma: input ends inside")

    def test_schema_order_does_not_matter(self):
        self.lane({"a.js": "q('delete from zz')", "z.sql": "create table zz (a int)"})
        self.assertEqual([r["data"]["access"] for r in self.recs if r["kind"] == "source.table"].count("write"), 1)

    def test_env(self):
        self.lane({"a.js": "process.env.A_B; process.env['C']; process.env.lower; // process.env.NO\nprocess.env.A_B",
                   "a.json": '{"x": "process.env.JSON"}', "a.md": "process.env.MD"})
        self.assertEqual(self.keys("source.env"), ["A_B", "C"])


class FilesTest(Base):
    def test_which_files_are_read(self):
        read = ["a.js", "a.json", "a.toml", "a.yaml", "a.yml", "a.gradle", "a.kts", "a.xml", "a.html", "a.md", "a.vue",
                "Gemfile", "go.mod", "requirements.txt", "requirements-x.txt", "build.gradle.x", "pubspec.yaml", "A.JS"]
        for rel in read:
            self.assertTrue(source._wanted("d/" + rel), rel)
        for rel in ("a.txt", "a.lock", "Makefile", ".js", "a.png", "js", "xrequirements.txt", "GEMFILE"):
            self.assertFalse(source._wanted("d/" + rel), rel)
        self.lane({"a.txt": FT.SECRETS["aws-key"], "a.md": "x"})
        self.assertEqual((self.cov["filesSeen"], self.cov["filesScanned"], self.recs), (2, 1, []))

    def test_what_a_test_file_is(self):
        for rel in ("tests/a.js", "x/test/a.py", "__tests__/a.ts", "spec/a.rb", "a.test.ts", "a.spec.mjs", "test_a.py", "a_test.go",
                    "a_test.py"):
            self.assertTrue(source.is_test(rel), rel)
        for rel in ("contest/a.js", "a.tests.ts", "tests/a.json", "tests.js", "testa.py", "a_test.js", "mytest_a.py", "tests/README.md"):
            self.assertFalse(source.is_test(rel), rel)

    def test_languages_count_every_file(self):
        self.lane({"a.js": "x" * 10, "b.mjs": b"\0" * 5, "c.py": ""})
        self.assertEqual(self.one("source.language", "JavaScript")["data"], {"files": 2, "bytes": 15})
        self.assertEqual(self.one("source.language", "Python")["data"], {"files": 1, "bytes": 0})
        self.note("b.mjs was not read: binary")

    def test_unread_and_unknown_languages_are_said(self):
        self.lane({"a.vue": "<script>import a from './b'</script>", "b.rb": ""})
        self.note("the import graph holds no imports of these languages: Ruby, Vue")

    def test_an_unclosed_file_is_partial(self):
        self.lane({"a.js": "app.get('/a', h)\n/* app.get('/b', h)"})
        r = self.one("source.route", "GET /a")
        self.assertEqual((r["coverage"], r["limitations"]), ("partial", [source.UNCLOSED]))
        self.note("a.js: input ends inside an unclosed block")

    def test_secrets_are_counted_and_never_stored(self):
        key = FT.SECRETS["aws-key"]
        self.lane({"a.js": f"k('{key}'); k('{key}'); app.get('/{key}', h); import './{key}'", "b.md": key})
        self.assertEqual(self.one("secret.embedded", "aws-key" + "@a.js")["data"], {"count": 4})
        self.one("secret.embedded", "aws-key" + "@b.md")
        self.assertEqual(self.graph["routes"], {"a.js": ["GET /<secret:aws-key>"]})
        self.assertNotIn(key, "".join(TC.project_text(self.root).values()))

    def test_a_secret_in_a_comment_counts(self):
        key = FT.SECRETS["aws-key"]
        self.lane({"a.js": f"// {key}\n/* {key} */", "b.py": f"# {key}"})
        self.assertEqual({r["key"]: r["data"]["count"] for r in self.recs if r["kind"] == "secret.embedded"},
                         {"aws-key" + "@a.js": 2, "aws-key" + "@b.py": 1})


# ------------------------------------------------------------------------------------------------ limits

class Clock:
    """A clock that passes the time limit after n looks."""

    def __init__(self, n):
        self.left = n

    def __call__(self):
        self.left -= 1
        return 0 if self.left > 0 else 1e9


class LimitsTest(Base):
    FILES = {f"f{i}.js": f"import './f{i + 1}'\napp.get('/r{i}', h)" for i in range(6)}

    def test_the_file_limit_keeps_what_was_found(self):
        with mock.patch.dict(safety.LIMITS, files=3):
            self.lane(self.FILES)
        self.assertEqual((self.cov["stoppedBy"], len(self.graph["files"]), len(self.graph["routes"])), ("file-limit", 3, 3))
        self.note("the listing of the folder was not finished")
        lang = self.one("source.language", "JavaScript")
        self.assertEqual((lang["coverage"], lang["data"]["files"], len(lang["limitations"])), ("partial", 3, 1))

    def test_the_byte_limit_hands_over_the_graph_so_far(self):
        with mock.patch.dict(safety.LIMITS, totalBytes=85):
            self.lane(dict(self.FILES, **{"package.json": '{"dependencies":{"react":1}}'}))
        self.assertEqual(self.cov["stoppedBy"], "byte-limit")
        self.assertEqual(len(self.graph["files"]), 7)
        self.assertEqual(list(self.graph["routes"]), ["f0.js"])
        self.assertEqual(self.graph["imports"], {"f0.js": ["f1.js"]})
        self.note("covers the 2 files that were read to the end; 5 more were listed and not read")
        self.assertEqual(self.one("source.framework", "react")["coverage"], "partial")
        self.assertEqual(self.one("source.language", "JavaScript")["coverage"], "complete")

    def test_the_time_limit_at_any_moment_stores_a_graph(self):
        for n in range(2, 60, 3):
            self.lane(self.FILES, clock=Clock(n))
            self.assertIsNotNone(self.graph, n)
            if self.cov["stoppedBy"]:
                self.assertEqual(self.cov["stoppedBy"], "time-limit")
                self.assertTrue(any("the import graph covers" in x for x in self.cov["notes"]), n)

    def test_the_graph_and_the_records_agree_wherever_the_time_limit_stops(self):
        key = FT.SECRETS["aws-key"]
        lines = [f"app.get('/r{i}', h); process.env.V{i}" + (f" // {key}" if i % 2 else "") for i in range(12)]
        files = {"a.js": "\n".join(lines), "b.test.js": f"import './a'; app.put('/b', h) // {key}", "c.js": "app.get('/c', h)\n" * 3,
                 "package.json": '{"dependencies": {"next": "1"}}', "pages/p.js": f"app.get('/p', h) // {key}"}
        seen = set()
        for n in range(2, 400):
            self.lane(files, clock=Clock(n))
            graph = self.graph
            self.assertIsNotNone(graph, n)          # a manifest is judged after the stop: that looks at no clock
            routes = {(path, k) for path, ks in graph["routes"].items() for k in ks}
            self.assertEqual({(r["source"]["path"], r["key"]) for r in self.recs if r["kind"] == "source.route"}, routes, n)
            self.assertEqual(self.keys("source.test"), graph["tests"], n)
            seen.add(len(routes))
            if self.cov["stoppedBy"] is None:
                break
        self.assertIsNone(self.cov["stoppedBy"])
        self.assertEqual(seen, set(range(16)), len(seen))      # at every route, at the start, and between the files

    def test_what_is_held_back_is_bounded(self):
        key = FT.SECRETS["aws-key"]
        text = "".join(f"process.env.K{i} // {key}\n" for i in range(5)) + "".join(f"process.env.K{i}\n" for i in range(5))
        with mock.patch.object(source, "HELD_MAX", 3):
            self.lane({"a.js": text})
        self.assertEqual({r["key"]: (r["source"]["line"], r["source"]["excerpt"]) for r in self.recs if r["kind"] == "source.env"},
                         {"K0": (6, "process.env.K0"), "K1": (7, "process.env.K1"), "K2": (8, "process.env.K2"), "K3": (4, None), "K4": (5, None)})
        self.note("2 excerpts were left out: the line holds a credential-like string")
        with mock.patch.object(source, "HELD_MAX", 1):      # one that is held stays so: a second bad place does not store it
            self.lane({"a.js": f"process.env.A // {key}\nprocess.env.A // {key}\nprocess.env.B // {self.root.as_posix()}\nprocess.env.A"})
        self.assertEqual({r["key"]: r["source"]["line"] for r in self.recs if r["kind"] == "source.env"}, {"A": 4, "B": 3})
        self.note("1 excerpt named a folder of this machine and was left out")

    def test_time_is_checked_within_one_file(self):
        calls, real = [], safety.Budget.check_time
        with mock.patch.object(safety.Budget, "check_time", lambda b: calls.append(1) or real(b)):
            self.lane({"a.js": "".join(f"app.get('/r{i}', h)\n" for i in range(500))})
        self.assertGreater(len(calls), 500)

    def test_the_time_limit_ends_every_long_loop(self):
        """The clock jumps at the first turn of a loop: there is no second one."""
        now, turns = [0], []

        def turn(fn=lambda *a, **kw: None):
            def spy(*a, **kw):
                now[0] = 1e9
                turns.append(1)
                return fn(*a, **kw)
            return spy
        emit = engine.Emitter.emit

        def emit_env(em, kind, *a, **kw):
            return (turn(emit) if kind == "source.env" else emit)(em, kind, *a, **kw)
        many = range(400)
        sql = "".join(f"create table t{i} (a int);" for i in range(9))
        for what, owner, name, spy, files in (
                ("env", engine.Emitter, "emit", emit_env, {"a.js": "\n".join(f"process.env.K{i}" for i in many)}),
                ("imports", source._Study, "resolve", turn(lambda *a: []), {"a.js": "\n".join(f"import 'k{i}'" for i in many)}),
                ("uses", data_scan, "code_refs", turn(), {"a.sql": sql, "b.js": " ".join(f"t{i}" for i in range(9))}),
                ("schema", source._Study, "local", turn(lambda *a: True), {"a.sql": sql}),
                ("routes", source.keys, "route_key", turn(lambda m, p: "GET " + p),
                 {"a.js": "\n".join(f"app.get('/k{i}', h)" for i in many)}),
                ("entries", source._Study, "resolve_js", turn(lambda *a: []),
                 {"package.json": json.dumps({"bin": {str(i): f"k{i}.js" for i in many}})})):
            now[0] = 0
            turns.clear()
            shutil.rmtree(self.repo)
            self.repo.mkdir()
            with mock.patch.object(owner, name, spy):
                self.lane(files, clock=lambda: now[0])
            self.assertEqual((what, len(turns), self.cov["stoppedBy"]), (what, 1, "time-limit"))

    def test_files_the_plan_ignores_cost_time_too(self):
        seen = []

        def kept(path):
            seen.append(path)
            return False
        with mock.patch.object(source.core, "git_ls_files", lambda root: [f"n/{i}.js" for i in range(500)]), \
                mock.patch.object(source, "_ignore_filter", lambda root: (kept, frozenset())):
            self.lane(target=self.root, clock=Clock(50))
        self.assertEqual(self.cov["stoppedBy"], "time-limit")
        self.assertLess(len(seen), 50)

    def test_the_readers_are_given_the_clock_of_the_study(self):
        calls, real = [], safety.Budget.check_time
        with mock.patch.object(safety.Budget, "check_time", lambda b: calls.append(1) or real(b)):
            self.lane({"a.js": "x.get('no route');" * 256 * 100})
        self.assertGreater(len(calls), 100)

    def test_every_reader_looks_at_the_time(self):
        n = 2000
        for fn, family, text in (
                (source.js_imports, "js", "import 'a';" * n), (source.py_imports, "python", "import a\n" * n),
                (source.py_imports, "python", "import a" + ",a" * n), (source.go_imports, "go", 'import "a"\n' * n),
                (source.go_imports, "go", 'import (' + '"a"\n' * n), (source.rust_imports, "rust", "mod a;" * n),
                (source.js_routes, "js", "app.get('/a', h);" * n), (lambda s: source.py_routes(s, "a.py"), "python", "@a.get('/a')\n" * n),
                (lambda s: source.py_routes(s, "urls.py"), "python", "path('a', b)\n" * n),
                (source.rust_routes, "rust", '.route("/a", get(b))' * n),
                (lambda s: source.ruby_routes(s, "config/routes.rb"), "hash", "get '/a'\n" * n),
                (source.next_exports, "js", "export const GET;" * n), (source.prisma_tables, "c", "model A {\n}\n" * n),
                (source.sql_tables, "sql", "create table a (b int);" * n), (source.cargo_frameworks, "hash", "a = 1\n" * n),
                (lambda s: source.python_frameworks("pyproject.toml", s), "hash", "a = 1\n" * n),
                (lambda s: source.python_frameworks("requirements.txt", s), None, "a\n" * n),
                (lambda s: source.line_frameworks("Gemfile", s), None, "a\n" * n),
                (lambda s: s.close_of(0), "js", "()" * n)):
            src, looks = source._scan(text, family), []
            src.check = lambda looks=looks: looks.append(1)
            fn(src)
            self.assertGreaterEqual(len(looks), n // 256, text[:20])
        looks, ns = [], 'xmlns:android="http://schemas.android.com/apk/res/android"'
        source.launchers(f"<manifest {ns}><application>" + "<activity/>" * n + "</application></manifest>", lambda: looks.append(1))
        self.assertEqual(len(looks), n)
        for family in list(source._FAMILIES) + ["js"]:
            looks = []
            source._scan("'a' /* */ # \n -- \n" * 40000, family, lambda looks=looks: looks.append(1))
            self.assertGreater(len(looks), 8, family)

    def test_long_loops_over_a_manifest_look_at_the_time(self):
        ns = 'xmlns:android="http://schemas.android.com/apk/res/android"'
        for name, text, at_least, call in (("package.json", "", 19, lambda f: f.package_json({"scripts": {"start": "x " * 5000}}, "")),
                                 ("tsconfig.json", "", 19, lambda f: f.tsconfig({"compilerOptions": {"paths": {f"{i}": [] for i in range(5000)}}}, "")),
                                 ("AndroidManifest.xml", f"<manifest {ns}><application>{'<activity/>' * 500}</application></manifest>", 500, lambda f: f.manifest()),
                                 ("a.py", "import a\n" * 5000, 55, lambda f: f.imports())):  # the reader, and what is done with it
            em = engine.Emitter(SID, ".", safety.Budget(), "tool:source@0")
            study = source._Study(types.SimpleNamespace(path=self.repo, folders=()), em, {"projectRoot": self.root})
            f = source._File(study, name, name, text, 0, None)
            looks = []
            f.src.check = lambda looks=looks: looks.append(1)
            call(f)
            self.assertGreaterEqual(len(looks), at_least, name)

    def test_a_route_with_many_methods_is_not_multiplied(self):
        path = "/" + "p" * 2000
        for names, want in ((["m" * i for i in range(1, 17)], 16), (["m" * i for i in range(1, 18)], 1), (["m" * 20], 1), (["m" * 21], 1)):
            got = source.py_routes(scan(f"@a.route('{path}', methods={names})", "python"), "a.py")
            self.assertEqual(len(got), want)
            self.assertEqual({x[1] for x in got}, {"ANY"} if len(names) == 17 or len(names[0]) == 21 else set(names))

    def test_a_graph_larger_than_its_file_is_dropped_while_it_grows(self):
        go = {"go.mod": "module m.test/a", **{f"p/f{i:02}.go": "" for i in range(40)}, **{f"q/g{i:02}.go": 'import "m.test/a/p"' for i in range(40)}}
        files, sizes, real = {**go, "z.js": "app.get('/z', h); import 'z'"}, [], source._Study.keep

        def keep(study, part, rel, items):
            real(study, part, rel, items)
            sizes.append(sum(len(x) for v in study.imports.values() for x in v))
        for cap, stored in ((40 * 40 * 11 + 10_000, True), (4000, False)):
            sizes.clear()
            with mock.patch.dict(safety.LIMITS, laneFileBytes=cap), mock.patch.object(source._Study, "keep", keep):
                if stored:
                    with mock.patch.dict(safety.LIMITS, laneFileBytes=10 * cap):
                        self.lane(files)
                    self.assertEqual(sum(map(len, self.graph["imports"].values())), 1600)
                    continue
                self.lane(files)
            self.assertIsNone(self.graph)
            self.assertLessEqual(max(sizes), cap)
            self.assertEqual(sizes[-1], 0)
            self.note("graph.json is larger than 0 MiB and was not stored")
            self.one("source.route", "GET /z")
            with mock.patch.dict(safety.LIMITS, laneFileBytes=4000):
                self.lane({"many.js": "app.get('/again', h)\n" * 1000}, target=self.root / "small")
            self.assertEqual(self.graph["routes"], {"many.js": ["GET /again"]})
            with mock.patch.dict(safety.LIMITS, laneFileBytes=cap):
                self.lane()
            self.assertIn("larger than 32 MiB and was not stored", self.fails("target-unsupported", self.trace, "z.js").message
                          .replace("than 0", "than 32"))

    def test_what_was_checked_is_forgotten_in_time(self):
        study = source._Study(types.SimpleNamespace(path=self.repo, folders=()), engine.Emitter(SID, ".", safety.Budget(), "tool:source@0"),
                              {"projectRoot": self.root})
        with mock.patch.object(source, "LOCAL_MAX", 10):
            for i in range(25):
                self.assertFalse(study.local(f"/a/{i}", "x"))
        self.assertEqual(len(study._local), 5)

    def test_a_folder_of_the_config_is_not_multiplied(self):
        def aliases(base):
            self.lane({"tsconfig.json": json.dumps({"compilerOptions": {"baseUrl": base, "paths": {"@/*": ["src/*"]}}}), "src/x.ts": "",
                       "a.test.ts": "import '@/x'"})
            return self.graph["imports"].get("a.test.ts", [])
        self.assertEqual(aliases("./" * 1024), ["src/x.ts"])
        self.assertEqual(self.one("source.test", "a.test.ts")["coverage"], "complete")
        self.assertEqual(aliases("./" * 1024 + "."), [])
        self.note("tsconfig.json: its baseUrl is too long, so its path aliases were not read")
        self.assertEqual(self.one("source.test", "a.test.ts")["coverage"], "partial")

    def test_the_bounds_on_class_names(self):
        def names(package, name, filters=1):
            flt = ('<intent-filter><action android:name="android.intent.action.MAIN"/><category android:name="android.intent.category.LAUNCHER"/>'
                   '</intent-filter>')
            return source.launchers('<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="%s"><application><activity '
                                    'android:name="%s">%s</activity></application></manifest>' % (package, name, flt * filters))
        self.assertEqual(names("a.b", ".C", 3), (["a.b.C"], 0))
        self.assertEqual(names("p" * 500, ".C"), (["p" * 500 + ".C"], 0))
        self.assertEqual(names("p" * 501, ".C"), ([], 1))
        self.assertEqual(names("p" * 501, "x.C"), (["x.C"], 0))
        for bad in ("", "n" * 501, "x@y", "/a/b", "a b"):
            self.assertEqual(names("a.b", bad), ([], 1), bad)

    def test_a_record_that_may_lack_something_is_partial(self):
        react = '{"dependencies": {"react": 1}}'
        bad = {"b/package.json": "{", "b/requirements.txt": "x" * (5 * 1024 * 1024 + 1), "b/pyproject.toml": "a = '\'\'\'\n",
               "b/Cargo.toml": b"\xff", "b/build.gradle": "/* x"}
        for rel, text in bad.items():
            shutil.rmtree(self.repo)
            self.repo.mkdir()
            if isinstance(text, bytes):
                (self.repo / "b").mkdir()
                (self.repo / rel).write_bytes(text)
                text = None
            self.lane({"package.json": react, **({rel: text} if text else {})})
            rec = self.one("source.framework", "react")
            self.assertEqual(rec["coverage"], "partial", rel)
            self.assertEqual(rec["limitations"], ["1 manifests were not read, or not to the end"], rel)
        self.lane({"b/build.gradle": "", "b/Cargo.toml": "", "c.json": "{", "d.js": "/* x"})
        self.assertEqual(self.one("source.framework", "react")["coverage"], "complete")
        for config, whole in (('{"compilerOptions": {"paths": {"@/*": ["s/*"]}}}', True), ("{", False), ("x" * (5 * 1024 * 1024 + 1), False),
                              (json.dumps({"compilerOptions": {"paths": {"@/*": ["s/*"] * 21}}}), False)):
            shutil.rmtree(self.repo)
            self.lane({"tsconfig.json": config, "a/b.test.ts": "import '@/x'", "a/b_test.py": ""})
            rec = self.one("source.test", "a/b.test.ts")
            self.assertEqual((rec["coverage"], rec["limitations"]), ("complete", []) if whole else
                             ("partial", ["the path aliases of its tsconfig.json were not all read"]), config[:40])
            self.assertEqual(self.one("source.test", "a/b_test.py")["coverage"], "complete")

    def test_entries_the_listing_skipped_are_said(self):
        self.put("package.json", '{"dependencies": {"react": 1}}', self.repo)
        real = engine.Target.files

        def files(target, prune=()):
            yield from real(target, prune)
            target.on_skip("x.js", "symlink", None)
        with mock.patch.object(engine.Target, "files", files):
            self.lane({"a.js": ""})
        for kind, key in (("source.language", "JavaScript"), ("source.framework", "react")):
            rec = self.one(kind, key)
            self.assertEqual((rec["coverage"], rec["limitations"]), ("partial", ["1 entries of the folder were skipped when it was listed"]))

    def test_the_bounds_on_names(self):
        for fn, text in ((js, "import '%s'"), (js, "import('%s')"), (py, "import %s"), (py, "from %s import b"), (go, 'import "%s"')):
            self.assertEqual([len(x) for x in fn(text % ("a" * 2048))], [2048], text)
            self.assertEqual(fn(text % ("a" * 2049)), [], text)
        routes = lambda fn, text, family, *a: [x[1:3] for x in fn(scan(text, family), *a)]  # noqa: E731
        for pad, want in ((512, 1), (513, 0)):  # the type arguments of app.get<...>(
            self.assertEqual(len(routes(source.js_routes, f"app.get<{'T' * (pad - 2)}>('/x', h)", "js")), want, pad)
        for blanks, want in ((255, 1), (256, 1), (257, 0)):
            self.assertEqual(len(routes(source.js_routes, f"app{' ' * blanks}.get('/x', h)", "js")), want, blanks)
        self.assertEqual(source._receiver("a" * 100 + ".", 100), ("a" * 64, 36))
        for size, want in ((200, 1), (201, 0)):
            self.assertEqual(len(routes(source.py_routes, f"@{'a' * size}.get('/x')", "python", "a.py")), want, size)
        for size, want in ((100, "a" * 100), (101, None)):
            self.assertEqual(source._requirement("a" * size), want)
        # methods= is looked for in the first 4,096 characters after the path; behind that nothing is claimed
        for gap, want in ((0, "PUT"), (1, "ANY")):
            pad = "," + "a" * (4096 - 1 - len(",methods") + gap) + ","
            text = f"@app.route('/x'{pad}methods=['PUT'])"
            self.assertEqual(text.index("methods") + 7 - text.index("'/x'") - 4, 4096 + gap)
            self.assertEqual(routes(source.py_routes, text, "python", "a.py"), [(want, "/x")], gap)

    def test_the_bounds_on_aliases(self):
        def seen(paths):
            self.lane({"tsconfig.json": json.dumps({"compilerOptions": {"paths": paths}}), "src/x.ts": "",
                       "a.ts": "import '@/x'; import 'k999/x'; import 'k1000/x'; import '" + "p" * 2047 + "x'"})
            return self.graph["imports"].get("a.ts", [])
        self.assertEqual(seen({"@/*": ["no/*"] * 19 + ["src/*"]}), ["src/x.ts"])
        self.assertEqual(seen({"@/*": ["no/*"] * 20 + ["src/*"]}), [])
        self.assertEqual(seen({"@/*": ["./" * 1021 + "src/*" + "/"]}), ["src/x.ts"])   # 2,048 characters
        self.assertEqual(seen({"@/*": ["./" * 1022 + "src/*"]}), [])                   # 2,049
        self.assertEqual(seen({"p" * 2047 + "*": ["src/*"]}), ["src/x.ts"])
        self.assertEqual(seen({"p" * 2047 + "x*": ["src/x*"]}), [])                    # 2,049, and the import has its 2,048
        self.note("tsconfig.json: a path alias is too long, or has more than 20 paths, and was not read to the end")
        self.assertEqual(seen({f"k{i}/*": ["src/*"] for i in range(1000)}), ["src/x.ts"])
        self.assertFalse([n for n in self.cov["notes"] if "path aliases" in n])
        self.assertEqual(seen({f"k{i}/*": ["src/*"] for i in range(1000, -1, -1)} | {"@/*": ["src/*"]}), ["src/x.ts"])
        self.note("only the first 1000 path aliases were read")

    def test_a_table_name_no_database_takes_is_left_out(self):
        self.lane({"a.prisma": f'model A {{\n  @@map("{"a" * 2049}")\n}}\nmodel B {{\n  @@map("{"b" * 2048}")\n}}\nmodel {"C" * 2049} {{\n'
                               '  @@map("c")\n}'})
        self.assertEqual([k[:1] for k in self.keys("source.table")], ["b"])
        self.note("a.prisma: table names longer than 2048 characters were left out")

    def test_a_file_over_the_text_limit_is_a_skip(self):
        self.lane({"big.js": "x" * (5 * 1024 * 1024 + 1), "a.js": "import './big'"})
        self.assertEqual(self.cov["skipped"], {"too-large": 1})
        self.note("big.js was not read: too-large")
        self.assertEqual(self.graph["imports"], {"a.js": ["big.js"]})

    def test_a_file_that_goes_away(self):
        real = engine.Target.read

        def read(target, rel, cap):
            (self.repo / "f1.js").unlink(missing_ok=True)
            return real(target, rel, cap)
        with mock.patch.object(engine.Target, "read", read):
            self.lane(self.FILES)
        self.assertEqual(self.cov["skipped"], {"error": 1})
        self.assertEqual(len(self.graph["routes"]), 5)


# ------------------------------------------------------------------------------------------------ the project root

class ProjectRootTest(Base):
    def setUp(self):
        super().setUp()  # neither the user's git configuration nor the machine's: a global excludesFile hides files
        env = mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)

    def git(self, *args):
        subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=none", *args], cwd=self.root, check=True,
                       capture_output=True)

    def fill(self):
        self.put(".blueprint/blueprint.json", json.dumps({
            "version": 2, "app": {"name": "T"}, "ignore": ["old/"], "files": [{"path": "dist/kept.js"}, {"path": ".blueprint/x.js"}],
            "patterns": [{"glob": "old/ours/*.js"}]}))
        for rel in ("a.js", "old/b.js", "dist/kept.js", "dist/gone.js", "node_modules/x/i.js", "old/ours/v.js",
                    "old/theirs/v.js", ".blueprint/x.js", "skipped.js"):
            self.put(rel, f"app.get('/{rel}', h)")

    def test_without_git(self):
        self.fill()
        with mock.patch.object(source.core, "git_ls_files", lambda root: None):
            self.lane(target=self.root)
        self.assertEqual(self.graph["files"], ["a.js", "dist/kept.js", "old/ours/v.js", "skipped.js"])
        self.assertEqual(sorted(self.graph["routes"]), self.graph["files"])

    @unittest.skipUnless(GIT, "git is not installed")
    def test_inside_git(self):
        self.fill()
        self.put(".gitignore", "skipped.js\n")
        self.git("init", "-q")
        calls = []
        real = core.git_ls_files
        with mock.patch.object(source.core, "git_ls_files", lambda root: calls.append(root) or real(root)):
            self.lane(target=self.root)
        self.assertEqual(calls, [self.root])
        self.assertEqual(self.graph["files"], [".gitignore", "a.js", "dist/kept.js", "old/ours/v.js"])
        self.assertEqual(self.cov["filesSeen"], 4)

    @unittest.skipUnless(GIT, "git is not installed")
    def test_a_tracked_blueprint_folder_is_not_read(self):
        self.fill()
        self.git("init", "-q")
        self.git("add", "-A", "-f")
        self.assertIn(".blueprint/x.js", core.git_ls_files(self.root))
        self.lane(target=self.root)
        self.assertFalse([f for f in self.graph["files"] if f.startswith(".blueprint/")])
        self.assertIn("a.js", self.graph["files"])
        (self.root / "a.js").unlink()
        self.lane(target=self.root)
        self.note(source.GIT_GONE)
        self.assertNotIn("a.js", self.graph["files"])
        self.assertEqual(self.one("source.language", "JavaScript")["coverage"], "complete")  # the folder does not hold it
        self.assertEqual(self.cov["skipped"], {"error": 1})

    @unittest.skipUnless(GIT, "git is not installed")
    def test_version_control_folders_are_never_read(self):
        self.put(".svn/pristine/x.js", "app.get('/svn', h)")
        self.put(".hg/store/y.js", "app.get('/hg', h)")
        self.put("a.js", "app.get('/a', h)")
        self.git("init", "-q")
        self.assertIn(".svn/pristine/x.js", core.git_ls_files(self.root))
        for listed in (core.git_ls_files(self.root), ["a.js", "sub/.git/z.js", ".git", ".hg/store/y.js"], None):
            with mock.patch.object(source.core, "git_ls_files", lambda root, listed=listed: listed):
                self.lane(target=self.root)
            self.assertEqual((self.graph["files"], self.graph["routes"]), (["a.js"], {"a.js": ["GET /a"]}))
            self.note(safety.VCS_NOTE)
            self.assertEqual(self.cov["filesSkipped"], 0)

    def test_git_that_lists_nothing(self):
        self.fill()
        with mock.patch.object(source.core, "git_ls_files", lambda root: []):
            self.lane(target=self.root)
        self.assertIn("a.js", self.graph["files"])
        self.note(source.GIT_EMPTY)

    def test_odd_git_entries(self):
        self.put("sub/a.js", "")
        key = FT.SECRETS["aws-key"]
        self.put(f"{key}.js", "app.get('/x', h)")
        names = ["../out.js", "sub", f"{key}.js"]
        with mock.patch.object(source.core, "git_ls_files", lambda root: names):
            self.lane(target=self.root)
        self.assertEqual(self.graph["files"], ["<secret:aws-key>.js"])
        self.assertEqual(self.keys("source.route", "<secret:aws-key>.js"), ["GET /x"])
        self.assertEqual(sum(self.cov["skipped"].values()), 2)
        with mock.patch.object(source.core, "git_ls_files", lambda root: ["sub/a.js"] * 3), \
                mock.patch.dict(safety.LIMITS, files=2):
            self.lane(target=self.root)
        self.assertEqual(self.cov["stoppedBy"], "file-limit")

    def test_ignored_folders_do_not_use_up_the_limit(self):
        for i in range(30):
            self.put(f"node_modules/p{i}/i.js", "")
            self.put(f"pkg/a/dist/{i}.js", "")
        self.put("src/app.js", "app.get('/x', h)")
        self.put("dist/kept.js", "")
        plan_file = self.root / ".blueprint/blueprint.json"
        for files, want in (([], ["src/app.js"]), ([{"path": "dist/kept.js"}], ["dist/kept.js", "src/app.js"])):
            plan_file.write_text(json.dumps({"version": 2, "app": {"name": "T"}, "files": files}), encoding="utf-8")
            with mock.patch.object(source.core, "git_ls_files", lambda root: None), mock.patch.dict(safety.LIMITS, files=35):
                self.lane(target=self.root)
            self.assertEqual((self.graph["files"], self.cov["stoppedBy"]), (want, None))
            self.note(f"{1 if files else 3} folders that the plan's ignore rules drop (node_modules and the like) were not listed")

    def test_which_folder_names_are_never_entered(self):
        (self.root / ".blueprint/blueprint.json").write_text(json.dumps({
            "version": 2, "app": {"name": "T"}, "ignore": ["old/", "gone", "/top/", "a/b/", "x*/", "*.log", "ours/"],
            "files": [{"path": "build/x.js"}], "patterns": [{"glob": "lib/ours/*.js"}]}), encoding="utf-8")
        kept, prune = source._ignore_filter(self.root)
        self.assertTrue({"old", "gone", "node_modules", "dist"} <= prune)
        self.assertFalse({"build", "ours", "top", "a", "b", "a/b", "x*", "*.log", ".claude", ".git", ".blueprint", ""} & prune)
        for name in prune:
            self.assertFalse(kept(f"{name}/x.js") or kept(f"a1/{name}/lib/ours/x.js"), name)

    def test_the_graph_is_sorted_whatever_git_says(self):
        for name in ("b.js", "a.js", "a/b.js"):
            self.put(name, "")
        with mock.patch.object(source.core, "git_ls_files", lambda root: ["b.js", "a/b.js", "a.js"]):
            self.lane(target=self.root)
        self.assertEqual(self.graph["files"], ["a.js", "a/b.js", "b.js"])

    def test_two_paths_with_a_secret_stay_two(self):
        names = [f"{FT.SECRETS['aws-key'][:-1]}{c}.txt" for c in "AB"]
        for name in names:
            self.put(name, "")
        for listed in (None, names):
            with mock.patch.object(source.core, "git_ls_files", lambda root, listed=listed: listed):
                self.lane(target=self.root)
            self.assertEqual(self.graph["files"], ["<secret:aws-key>.txt", "<secret:aws-key>~2.txt"])

    def test_keys_that_hold_a_path_use_the_stored_path(self):
        names = [f"{FT.SECRETS['aws-key'][:-1]}{c}.js" for c in "AB"]
        self.lane({f"tests/{n}": "" for n in names} | {"tests/z.js": "".join(f"import './{n}';" for n in names)})
        shown = ["tests/<secret:aws-key>.js", "tests/<secret:aws-key>~2.js"]
        self.assertEqual(self.keys("source.test"), shown + ["tests/z.js"])
        self.assertEqual(self.one("source.test", "tests/z.js")["data"], {"imports": shown})
        self.assertEqual(self.graph["imports"], {"tests/z.js": shown})

    def test_another_folder_never_asks_git(self):
        with mock.patch.object(source.core, "git_ls_files", side_effect=AssertionError):
            self.lane({"node_modules/a.js": ""})
        self.assertEqual(self.graph["files"], ["node_modules/a.js"])

    def test_the_filter_is_the_one_of_status(self):
        from bp import status
        self.fill()
        with mock.patch.object(source.core, "git_ls_files", lambda root: None):
            self.lane(target=self.root)
        with mock.patch.object(status.subprocess, "run", side_effect=OSError):
            files = status.repo_files(self.root, plan.load_plan(self.root))
        self.assertEqual(self.graph["files"], [f for f in files if not f.startswith(".blueprint/")])


# ------------------------------------------------------------------------------------------------ leaks, determinism

class LeakTest(Base):
    def test_machine_paths_in_the_target_are_left_out(self):
        here = self.repo.as_posix()
        self.lane({"a.js": f"import '{here}/b.js'; import '{here}/c.js'; import '/src/main.js'; import '/opt/other-machine/x.js'\n"
                           f"app.get('/r:{here}/b.js', h)\napp.get('/ok', h)\n",
                   "b.js": "", "AndroidManifest.xml":
                   '<manifest xmlns:android="http://schemas.android.com/apk/res/android"><application>'
                   '<activity android:name="'
                   f'{here}/A"><intent-filter><action android:name="android.intent.action.MAIN"/><category android:name='
                   '"android.intent.category.LAUNCHER"/></intent-filter></activity></application></manifest>', "s.prisma": f'model A {{\n  @@map("{here}")\n}}\n'})
        self.assertEqual(self.graph["unresolved"], {"a.js": ["/opt/other-machine/x.js", "/src/main.js"]})
        self.assertEqual(self.graph["routes"], {"a.js": ["GET /ok"]})
        self.note("2 import specifiers name a path on this machine and were left out")
        self.note("1 route paths name a path on this machine and were left out")
        self.note("1 table names name a path on this machine and were left out")
        self.note("AndroidManifest.xml: 1 launcher activities without a class name were left out")
        self.assertEqual((self.keys("source.table"), self.keys("source.entry")), ([], []))
        self.assertEqual(self.one("source.route", "GET /ok")["source"]["excerpt"], "app.get('/ok'")
        stored = "".join(TC.project_text(self.root).values())
        machine = TC.machine_strings(self.tmp)
        self.assertFalse([m for m in machine if m in stored])
        self.assertTrue([m for m in machine if m in json.dumps({"x": here})])  # positive control

    def test_nothing_of_the_machine_or_a_secret_is_stored(self):
        for name in ("a repo", "ünï code"):
            repo = self.tmp / name
            _, facts = FT.make_repo(repo)
            self.lane(target=repo)
            for seed in facts["seeds"].values():
                with contextlib.suppress(BlueprintError):
                    trace.trace(self.root, seed, SID)
            for rel, text in TC.project_text(self.root).items():
                if rel.endswith("blueprint.json"):
                    continue
                self.assertFalse([m for m in TC.machine_strings(self.tmp) if m in text], rel)
                for never in facts["never_stored"]:
                    self.assertNotIn(never, text, rel)
        planted = json.dumps({"p": str(self.tmp), "q": facts["never_stored"][0]})
        self.assertTrue([m for m in TC.machine_strings(self.tmp) if json.dumps(m)[1:-1] in planted])
        self.assertIn(facts["never_stored"][0], planted)

    def test_no_part_of_a_private_key_is_stored(self):
        body = ["Fixture" + str(i) * 41 + "Ab+/" for i in range(4)] + ["Short0" + "==" ]
        head, tail = FT.SECRETS["private-key"].split("\n")[0], FT.SECRETS["private-key"].split("\n")[-1]
        for at in (0, 7, 30, 99):
            lines = [x[:at] + f" process.env.K{i} " + x[at:] for i, x in enumerate([head[:-5] + "-----"] + body + [tail])]
            lines = [head, *lines[1:-1], tail + " process.env.LAST"]
            self.lane({"k.js": "\n".join(lines), "k.md": "\n".join([head, *body, tail])})
            self.assertIn("K2", self.keys("source.env"))
            stored = "".join(TC.project_text(self.root).values())
            for part in body:
                for i in range(0, len(part) - 6, 5):
                    self.assertNotIn(part[i:i + 7], stored, (at, part))
        self.assertIn(body[0][5:12], "\n".join(lines))  # positive control

    LOGIN = "fixturelogin"
    HOMES = "/c/home" if os.name == "nt" else "/home"  # a folder on a drive is known with its drive only

    def person(self, tail):
        """A path in this user's home folder (a made-up one, which is not on the disk)."""
        home = os.path.abspath("/".join(("C:" if os.name == "nt" else "", "home", self.LOGIN)))
        env = mock.patch.dict(os.environ, HOME=home, USERPROFILE=home)
        env.start()
        self.addCleanup(env.stop)
        return home.replace("\\", "/") + "/" + tail

    def stored(self):
        return "".join(TC.project_text(self.root).values())

    def test_a_long_secret_does_not_hide_a_path_behind_it(self):
        jwt = "eyJ" + "a" * 1200 + ".eyJ" + "b" * 40 + "." + "c" * 40
        for secret in (jwt, "Bearer " + "t" * 1500):
            for path in (self.person("work/private.txt"), self.root.as_posix() + "/private.txt"):
                self.lane({"a.py": f"os.environ['A'] {secret} {path}", "b.py": f"os.environ['B'] {secret} docs/a.txt"})
                self.assertIsNone(self.one("source.env", "A")["source"]["excerpt"])
                self.assertIsNone(self.one("source.env", "B")["source"]["excerpt"])
                self.assertNotIn(path, self.stored())
                self.note("1 excerpt named a folder of this machine and was left out")
                self.note("1 excerpt was left out: the line holds a credential-like string")

    def test_a_path_anywhere_on_the_line(self):
        path = self.person("work/private.txt")
        self.lane({f"a{n}.py": f"os.environ['K{n}'] {'a' * n} {path}" for n in range(105, 145)})
        self.assertEqual([r["source"]["excerpt"] for r in self.recs if r["kind"] == "source.env"], [None] * 40)
        self.assertNotIn(path[:path.index(self.LOGIN) + 1], self.stored())

    def test_the_whole_line_counts_and_no_other(self):
        path = self.person("work/private.txt")
        far = "x" * 120
        self.lane({"a.py": f"{path} {far} os.environ['BEFORE']\n{far} os.environ['AFTER'] {path}\n{path} os.environ['NEAR']\n"
                           f"os.environ['NEXT']\n{path}\nos.environ['COMMENT'] # {path}\nos.environ['TEXT'], '{path}'"})
        got = {r["key"]: r["source"]["excerpt"] for r in self.recs if r["kind"] == "source.env"}
        self.assertEqual(got, {"BEFORE": None, "AFTER": None, "NEAR": None, "NEXT": "os.environ['NEXT'", "COMMENT": None, "TEXT": None})
        self.assertNotIn(path, self.stored())

    def test_a_route_that_names_a_path_once_it_is_a_key(self):
        self.person("")
        me, up = self.LOGIN, self.HOMES
        self.lane({"a.js": f"app.get('{up}/(g)/{me}/(g)/proj', h)\napp.get('{up}//////{me}//////proj', h)\napp.get('/ok', h)\n"
                           f"app.get('/file?of={up}/{me}/proj', h)",
                   f"app{up}/(g)/{me}/(g)/proj/page.tsx": "", "app/homes/(g)/other/page.tsx": ""})
        self.assertEqual(self.keys("source.route"), ["GET /homes/other", "GET /ok"])
        self.assertEqual(sorted(k for v in self.graph["routes"].values() for k in v), ["GET /homes/other", "GET /ok"])
        self.note("4 route paths name a path on this machine and were left out")

    def test_a_table_name_is_checked_before_it_is_lower_cased(self):
        with mock.patch.object(evidence, "known_folders", lambda root, folders=(): ("/Home/Some",)), \
                mock.patch.object(evidence, "names_folder", lambda text, forms, cut=False: forms[0] in text):
            self.lane({"s.prisma": 'model A {\n  @@map("/Home/Some/x")\n}\nmodel B {\n}'})
        self.assertEqual(self.keys("source.table"), ["b"])

    def test_every_secret_in_every_place_a_name_stands(self):
        body = "FIXTURENOTAKEYBODY0123"
        secrets = dict(FT.SECRETS, **{"private-key": FT.SECRETS["private-key"].split("\n")[0] + body})
        secrets = list(secrets.items()) + [("google-api-key", "AIza" + "Sy-FixtureNot_ARealKey-abcdefghijklm"[:35]),
                                           ("google-api-key", "AIza" + "FixtureNotARealKeyOnlyLettersAbcdefgh"[:35])]
        self.assertEqual({n for n, _ in secrets}, set(safety.SECRET_PATTERNS) - {"url-password"})  # the next test
        for name, secret in secrets:
            sole = body if name == "private-key" else FT.TOKEN if name == "bearer" else secret
            pieces = [sole[i:i + 10].lower() for i in range(0, len(sole) - 9)]
            files = {
                "a.sql": f'create table "{secret}" (id int);\ncreate table s."{secret}" (id int);\ncreate table t1 (a int);\n'
                         f'alter table t1 rename to "{secret}";\ncreate view x_{secret} as select 1;\ncreate table t2 (a int);',
                "b.prisma": f'model A {{\n  @@map("{secret}")\n}}\nmodel M{secret} {{\n}}\nmodel Last {{\n}}',
                "c.js": f"app.get('/{secret}', h); app.get('/:{secret}', h); app.get('/a/[{secret}]/b', h); app.get('/{{{secret}}}', h)\n"
                        f"import '{secret}'; import './x/{secret}'; process.env.{secret}",
                "d.py": f'@app.route("/<{secret}>", methods=["{secret}"])\n' f'@app.route("/d", methods=["{secret}"])\ndef {secret}(): pass\n'
                        f'import {secret}', "e.rs": f'mod {secret};\n.route("/:{secret}", get(a))',
                "AndroidManifest.xml": '<manifest xmlns:android="http://schemas.android.com/apk/res/android"><application>'
                f'<activity android:name=".{secret}"><intent-filter><action android:name="android.intent.action.MAIN"/><category '
                'android:name="android.intent.category.LAUNCHER"/></intent-filter></activity></application></manifest>'}
            self.lane(files)
            with contextlib.suppress(BlueprintError):
                self.trace(secret)
            with contextlib.suppress(BlueprintError):
                self.trace(f"GET /:{secret}")
            text = self.stored().lower() + " ".join(TC.project_text(self.root)).lower()
            self.assertEqual([p for p in pieces if p in text], [], name)
            self.assertTrue(all(p in files["b.prisma"].lower() for p in pieces))  # positive control
            shown = f"<secret:{name}>"
            self.assertIn(shown, self.keys("source.table", "b.prisma"))
            self.assertIn("last", self.keys("source.table", "b.prisma"))
            self.assertEqual(self.one("source.table", "t2")["source"]["line"], 6)
            if name != "bearer":  # a blank ends a name in SQL
                self.assertIn(shown, self.keys("source.table", "a.sql"))
            self.assertIn(f"GET /{shown}", self.keys("source.route", "c.js"))
            self.assertIn("ANY /d", self.keys("source.route", "d.py"))

    def test_the_password_of_a_url_in_a_name(self):
        word = "Fixture-Pass" + "Word"
        url = "post" + "gres://bob:" + word + "@" + "h.test"
        self.lane({"a.prisma": f'model A {{\n  @@map("{url}")\n}}', "a.js": f"app.get('/go/{url}/x', h); import '{url}/m.js'; import 'a'",
                   "b.prisma": 'model A {\n  @@map("%s")\n}' % url.replace(word, FT.SECRETS["aws-key"])})
        self.assertNotIn(word.lower(), self.stored().lower())
        self.assertEqual(self.keys("source.table", "a.prisma"), [url.replace(word, "<secret:url-password>")])
        self.assertEqual(self.keys("source.table", "b.prisma"), [url.replace(word, "<secret:aws-key>")])
        clean = url.replace("bob:" + word + "@", "")
        self.assertEqual(self.keys("source.route"), ["GET /go/" + clean.replace("//", "/") + "/x"])
        self.assertEqual(self.graph["unresolved"], {"a.js": ["a", clean + "/m.js"]})
        key = "url-password" + "@" + "a.js"
        self.assertEqual(self.keys("secret.embedded", "a.js"), [key])
        self.assertEqual(self.one("secret.embedded", key)["data"], {"count": 2})
        self.assertEqual([n for n in self.cov["notes"] if "left out" in n], ["3 excerpts were left out: the line holds a credential-like string"])

    def test_what_an_address_is_stored_as(self):
        at, mail = "@", "bob.smith" + "@" + "corp.test"
        for name, want in (
                ("./a", "./a"), ("react", "react"), ("@scope/pkg/x", "@scope/pkg/x"), ("#internal/x", "#internal/x"), ("node:fs", "node:fs"),
                ("https://h.test/x.js", "https://h.test/x.js"), ("https://h.test/oak@v10.6.0/mod.ts", "https://h.test/oak@v10.6.0/mod.ts"),
                ("https://tok" + at + "h.test/x.js", "https://h.test/x.js"), ("https://u:p" + at + "h.test:81/x", "https://h.test:81/x"),
                ("//u:p" + at + "h.test/x", "//h.test/x"), ("//h.test/x", "//h.test/x"), ("raw!https://u:p" + at + "h.test/x", "raw!https://h.test/x"),
                ("https://a.test/https://tok" + at + "b.test/x", "https://a.test/https://b.test/x"),
                ("https://h.test/x.js?token=abc#t=1", "https://h.test/x.js"), ("https://h.test/#t=1", "https://h.test/"),
                ("./a.svg?token=abc", "./a.svg"), ("./a.svg#t=1", "./a.svg"), ("./a;sid=1/b", "./a/b"),
                (f"./{mail}/x", "./{id}/x"), (f"https://h.test/{mail}", "https://h.test/{id}"), ("file:///srv/x.js", "file:///srv/x.js"), ("file://C:/a/@b/c", "file://C:/a/@b/c"), ("ftp://C:/w@h/c", None),
                ("/go/bob:w§h.test/x", "/go/{id}/x"), ("https://h.test/x:80", "https://h.test/x:80"),
                ("virtual://a b/c", "virtual://a b/c"), ("https://u:p/w" + at + "h.test/x", None), ("https://u:1?p" + at + "h.test/x", None),
                ("//u:p/w" + at + "h.test/x", None), ("", ""),
                # names that hold an at sign and no address
                *((x, x) for x in ("npm:chalk@5.0.0", "https://esm.sh/react@18.2.0", "https://deno.land/std@0.200.0/x.ts", "jsr:@std/path", "jsr:@std/path@1/x",
                                   "@/x", "npm:@s/p@1", "https://esm.sh/npm:a@1/x", "chalk@5.0.0", "chalk@^5", "chalk@v5/x", "chalk@latest/x", "chalk@Next", "@s/p@canary",
                                   "raw:@s/p", "virtual:a/b", "webpack://(app)/@foo/x", "file:///x/@y", "/:a@:b", "./a@b/c", "/@fs/x", "a!b!./c", "!!raw!./c", "-!./c")),
                # a user part without a scheme goes when the host is certain, else the text is left out
                ("bob:w§localhost/x", "localhost/x"), ("bob§localhost/x", "localhost/x"), ("bob:w§h.test:81/x", "h.test:81/x"), ("bob:w§10.0.0.1/x", "10.0.0.1/x"),
                ("w@LOCALHOST", "LOCALHOST"), ("raw!bob:w@localhost/x", "raw!localhost/x"), ("npm:w@localhost/x", "localhost/x"), ("b:w!z@localhost/x", "localhost/x"),
                *((x, None) for x in ("bob:w§h.test/x", "bob:p/w§localhost/x", "bob:p/§h.test/x", "bob:p/w§h.test:81/x", "w§intranet/x", "w§h.test/x", "bob:w%40localhost/x",
                                      "bob:w§300.0.0.1/x", "bob:w§10.0.0.\u00b2/x", "w§localhost/a§b/c", "file://bob:w/x", "bob:w§1.0.0.1.1/x", "w§localhost/a§b.test", "/go/bob:w§local/x", "https://h.test/bob:w§local/x", "https://bob:w/x", "https://bob:w/x§h.test", "https://bob:w%40h.test/x",
                                      "raw:§s/p§w/x", "git§h.test:org/x", "x:y:w§h.test/x",
                                      # left out rather than given another name
                                      "pkg§next.js/x", "std§v1.co/x", "npm:pkg§next.js/x", "§s/pkg§next.js/x")),
                # name=value
                ("https://h.test/x&token=w", "https://h.test/x"), ("https://h.test/x&dev", "https://h.test/x&dev"), ("/a&b=c&d", "/a"),
                ("https://h.test/token=w/x", None), ("x!token=w!./c", None),
                # data:
                ("data:text/javascript;base64,QUJD", "data:text/javascript"), ("DATA:,x", "DATA:"), ("data:w", "data:"), ("data:text/w", "data:"), ("data:w/x,y", "data:"),
                ("x!data:text/plain,w", "x!data:text/plain"), ("raw:data:,w", "raw:data:"), ("raw:DATA:image/svg+xml;utf8,w", "raw:DATA:image/svg+xml"),
                ("data:text/home/w;base64,x", "data:text"), ("data:text/,x", "data:text"), ("data:text/w,x", "data:text"), ("raw:data:Image/w1;a=b,x", "raw:data:Image"), ("data:text,x", "data:"),
                ("data:text/png,x", "data:text"), ("data:application/wasm;base64,x", "data:application/wasm"), ("data:/plain,x", "data:"), ("data:font/woff2,x", "data:font/woff2"),
                # the picture for a denser screen, which reads as an e-mail address
                *((x, x) for x in ("./gone§2x.png", "a/b.c_d-e§1.5x.webp", "https://h.test/i§3x.PNG", "/img/a§2x.svg", "gone§10x.jpg", "./a§2x.js", "./a§2x")),
                ("./a§2x.test", "./{id}"), ("./a§b2x.png", "./{id}"), ("./a§2.png", "./{id}"), ("./a§2y.png", "./{id}"), ("./a§2x.png/b", "./a§2x.png/b"), ("./a§b§2x.png", "./{id}"),
                ("./a§123x.png", "./{id}"), ("./a%40b.test§2x.png", "./{id}"), ("./a§.5x.png", "./{id}"), ("./a§1.x.png", "./{id}"), ("./a§1.5.2x.png", "./{id}"), ("bob:w§2x.png", None), ("data:Text/HTML,x", "data:Text/HTML"),
                ("https://h.test/data:text/plain,w", None), ("/data:id", "/data:id"), ("metadata:w", "metadata:w"), ("metadata:w,x", "metadata:w,x"), ("raw:data:w", "raw:data:"), ("bob:w@localhost/x!data:,x", "localhost/x!data:"),
                ("https://u:p/w@h!data:,x", None), ("a?b=w!./c", "a"), ("a/{id}/b", "a/{id}/b"), ("@localhost/x", "@localhost/x"), ("@w@localhost/x", "localhost/x"), ("b:w@data:,x", None), ("./x?u=data:,w", "./x")):
            self.assertEqual(source._clean(name.replace("§", at)), want and want.replace("§", at), name)   # no address in this file

    def test_no_address_token_or_mail_of_the_target_is_stored(self):
        at = "@"
        never = ("tokvalue1", "tokvalue2", "tokvalue3", "tokvalue4", "tokvalue5", "tokvalue6", "bob.smith", "alice.jones")
        self.lane({"a.js": f"import 'https://h.test/a.js?k={never[0]}'; import 'https://{never[1]}{at}h.test/b.js'; import './{never[6]}{at}corp.test/c'\n"
                           f"import 'https://u:{never[2]}/x{at}h.test/d.js'; app.get('https://x', h)\n"
                           f"app.get('/cb;s={never[3]}/{never[6]}{at}corp.test', h)\napp.get('//u:p/{never[4]}{at}h.test', h)\n"
                           f"const db = process.env.DB_PASSWORD || '{never[5]}'; // {never[7]}{at}corp.test\n",
                   "s.prisma": f'model A {{\n  @@map("{never[6]}{at}corp.test")\n}}\nmodel B {{\n}}'})
        self.assertEqual(self.graph["unresolved"], {"a.js": ["./{id}/c", "https://h.test/a.js", "https://h.test/b.js"]})
        self.assertEqual(self.graph["routes"], {"a.js": ["GET /cb/{id}"]})
        self.assertEqual(self.keys("source.table"), ["b"])
        self.assertEqual("process.env.DB_PASSWORD", self.one("source.env", "DB_PASSWORD")["source"]["excerpt"])
        for what in ("import specifiers", "route paths", "table names"):
            self.note(f"1 {what} hold an address that could not be taken out and were left out")
        self.assertEqual([x for x in never if x in self.stored()], [])
        self.assertTrue(all(x in (self.repo / "a.js").read_text("utf-8") for x in never))  # positive control

    def test_what_an_excerpt_shows(self):
        """Only the matched expression: what stands beside it is never stored, whatever the language makes of it."""
        at, word = "@", "hunter2pw"
        env = {
            "a.js": ("a('x', process.env.A || 'W', `y${b}z`) // W", "process.env.A"),
            "b.tsx": ("<p>don't {process.env['A'] || 'W'}</p>; if (x) /W/.source", "process.env['A'"),
            "c.ts": ("const password = import.meta.env.A || 'W", "import.meta.env.A"),
            "a.py": ("x = f\"{os.environ['A']}\" + 'W'", "os.environ['A'"), "b.py": ("x = os.getenv('A', 'W')", "getenv('A'"),
            "a.rs": ('let x = env::var("A").unwrap_or("W");', 'env::var("A"'), "a.go": ('x := os.Getenv("A") + `W`; getenv("A")', 'getenv("A"'),
            "a.rb": ("x = ENV['A'] || %q(W) || `W` || /W/", "ENV['A'"), "a.php": ("$x = getenv('A') ?: `W`;", "getenv('A'"),
            "a.java": ('x = System.getenv("A") + "W";', 'getenv("A"'), "a.cs": ('x = @"C:\\" + getenv("A") + "W";', 'getenv("A"'),
            "a.kt": ('val x = System.getenv("A") ?: "W"', 'getenv("A"'), "a.swift": ('let x = #"a"b"# + getenv("A") + "W"', 'getenv("A"'),
            "a.dart": ("x = r'\\' + getenv('A') + 'W';", "getenv('A'"), "a.scala": ('val x = getenv("A") + "W"', 'getenv("A"'),
            "a.ex": ('x = getenv("A") <> ~s(W)', 'getenv("A"'), "a.exs": ('x = getenv("A") <> ~s(W)', 'getenv("A"'),
            "a.vue": ("const key = import.meta.env.A || 'W' // was: W", None), "a.svelte": ("const key = import.meta.env.A || 'W'", None)}
        self.assertEqual({Path(n).suffix for n in env} | {".jsx", ".mjs", ".cjs", ".sql", ".prisma"}, data_scan.SCAN_EXT)
        self.lane({name: text.replace("W", word) for name, (text, _) in env.items()})
        got = {r["source"]["path"]: r["source"]["excerpt"] for r in self.recs if r["kind"] == "source.env"}
        self.assertEqual(got, {name: want for name, (_, want) in env.items()})
        self.assertNotIn(word, self.stored())
        self.assertFalse([n for n in self.cov["notes"] if "excerpt" in n])
        self.lane({"s.sql": f"create /* {word} */ table if not exists s.\"MyNotes\" (a text default $${word}$$, b text default E'it\\'s {word}');\n",
                   "p.prisma": f'model A {{ // {word}\n  id Int @default("{word}")\n  @@map("Odd")\n}}\nview B {{\n}}\n    model C {{\n}}'})
        self.assertEqual({r["key"]: r["source"]["excerpt"] for r in self.recs if r["kind"] == "source.table"},
                         {"mynotes": 'create table if not exists s."MyNotes"', "odd": 'model A { ... @@map("Odd")', "b": "view B {", "c": "model C {"})
        self.assertNotIn(word, self.stored())
        routes = {
            "a.js": (f"this.app\n  .get(\n  '/x;s={word}/y?{word}', auth('{word}'), h)", "GET /x/y", "app .get( '/x/y'"),
            "b.js": (f"fastify.post<{{ P: '{word}' }}>(`/t`, h)", "POST /t", "fastify.post ... `/t`"),
            "a.py": (f"{at}app.route('/z', x='{word}', methods=['PUT'])", "PUT /z", "@app.route('/z' ... methods=['PUT']"),
            "b.py": (f"{at}app.route(rule=r'/w', methods=('POST', \"PUT\"))", "PUT /w", "@app.route(rule=r'/w', methods=('POST', \"PUT\")"),
            "c.py": (f"{at}api.get(\"/v\", tags=['{word}'])", "GET /v", '@api.get("/v"'),
            "urls.py": (f"u = [path('d/<int:a>', v, '{word}')]", "ANY /d/{a}", "path('d/<int:a>'"),
            "a.rs": (f'r.route("/r", get(f("{word}")).post(g))', "POST /r", '.route("/r" ... .post('), "b.rs": ('.route("/q", put(h))', "PUT /q", '.route("/q", put('),
            "c.rs": ('.route("/s", svc)', "ANY /s", '.route("/s"'),
            "config/routes.rb": (f"get('/b', to: '{word}')", "GET /b", "get('/b'"),
            "web/app/n/route.ts": (f"export async function PUT() {{ '{word}' }}", "PUT /n", "export async function PUT")}
        self.lane({"web/package.json": '{"dependencies": {"next": "1"}}', **{name: text for name, (text, _, _) in routes.items()}})
        for name, (_, key, want) in routes.items():
            self.assertEqual(self.one("source.route", key)["source"]["excerpt"], want, name)
        self.assertNotIn(word, self.stored())
        self.lane({"a.py": f"if __name__ == '__main__': f('{word}')", "a.go": f'package main\nfunc main() {{ "{word}" }}', "a.rs": f'fn main() {{ "{word}" }}'})
        self.assertEqual({r["key"]: r["source"]["excerpt"] for r in self.recs if r["kind"] == "source.entry"},
                         {"a.py": "if __name__ == '__main__'", "a.go": "func main(", "a.rs": "fn main("})

    def test_a_line_that_names_a_folder_or_holds_a_secret_gives_no_excerpt(self):
        """The line as it is in the file is judged, before anything is taken out of it or cut."""
        home, key, at = self.person("app/logs"), FT.SECRETS["aws-key"], "@"
        url = "post" + "gres://bob:" + "Fixture-Pass" + "Word" + at + "h.test/x"
        bad = {"a.tsx": f"export const Help = () => <p>{{process.env.A}} logs: {home}</p>", "b.ts": f"type X = {{ a: {home}/x }}; process.env.A",
               "c.js": f"f({home}/, process.env.A)", "d.js": f"process.env.A // {self.root.as_posix()}/x", "e.py": f"'{home}'; getenv('A')",
               "f.js": f"process.env.A;{' ' * 5000}{home}", "g.js": f"app\n .get('/ok',\nh); // {home}\nprocess.env.B",
               "h.js": f"app // {home}\n .get('/no', h)", "i.sql": f"create table t (a int); -- {home}", "j.prisma": f'model M {{\n  @@map("m2") // {home}\n}}',
               "k.py": f"@app.route('/p', x=1,\n methods=['PUT']) # {home}", "l.js": f"app\n .get( // {home}\n '/l', h)"}
        self.lane(bad)
        rows = {(r["source"]["path"], r["key"]): r["source"]["excerpt"] for r in self.recs if r["source"]["line"]}
        self.assertEqual({k: v for k, v in rows.items() if v}, {("g.js", "GET /ok"): "app .get('/ok'", ("g.js", "B"): "process.env.B"})
        self.assertEqual(len(rows), 13)
        self.note("11 excerpts named a folder of this machine and were left out")
        self.assertNotIn(self.LOGIN, self.stored())
        shutil.rmtree(self.repo)
        secret = {"a.js": f"process.env.A; f('{key}')", "b.js": f"process.env.A // {url}", "c.vue": f"process.env.A; '{key}'",
                  "d.js": "k = `" + FT.SECRETS["private-key"] + "`; process.env.A", "e.js": f"'{key}'\nprocess.env.A\n'{key}'"}
        self.lane(secret)
        self.assertEqual({r["source"]["path"]: r["source"]["excerpt"] for r in self.recs if r["kind"] == "source.env"},
                         {"a.js": None, "b.js": None, "c.vue": None, "d.js": None, "e.js": "process.env.A"})
        self.note("3 excerpts were left out: the line holds a credential-like string")
        shutil.rmtree(self.repo)
        self.lane({"a.js": f"process.env.A; f('{key}') // {home}", "b.js": f"app // {key}\n .get( // {home}\n'/b', h)", "c.py": f"@app.route('/c', # {key}\n methods=['PUT']) # {home}"})
        self.note("3 excerpts named a folder of this machine and were left out")
        self.assertFalse([n for n in self.cov["notes"] if "credential-like" in n])
        with mock.patch.dict(safety.LIMITS, evidencePerKind=1):        # only a record that is kept counts
            self.lane({"a.js": "".join(f"process.env.K{n}; f('{key}');" for n in range(3)), "b.js": "", "c.py": ""})
        self.note("1 excerpt was left out: the line holds a credential-like string")
        for limit in (*({"evidencePerKind": n} for n in range(2, 9)), {"evidence": 3}):       # counted as the engine cuts them, by their ids
            with mock.patch.dict(safety.LIMITS, limit):
                self.lane({"a.js": "\n".join(f"process.env.K{n}; {'' if n % 2 else key}" for n in range(9)), "b.js": "", "c.py": ""})
            bare = len([r for r in self.recs if r["kind"] == "source.env" and r["source"]["excerpt"] is None])
            said = [n for n in self.cov["notes"] if "credential-like" in n]
            self.assertEqual(said, [f"{bare} excerpt{'s were' if bare > 1 else ' was'} left out: the line holds a credential-like string"] if bare else [])

    def test_a_later_clean_place_gives_the_line_and_the_excerpt(self):
        key, home = FT.SECRETS["aws-key"], self.person("x")
        self.lane({"a.js": f"process.env.A // {key}\nprocess.env.A\nprocess.env['A']", "b.js": f"process.env.A // {home}\nprocess.env.A // {key}",
                   "c.py": f"if __name__ == '__main__': '{key}'\nif __name__ == '__main__': 1\nif __name__ == \"__main__\": 1", "d.js": f"app.get('/d', h) // {key}\n\napp.get('/d', h)",
                   "e.js": f"process.env.A\nprocess.env.A // {key}", "f.py": f"\"\"\"\nif __name__ == '__main__'\n\"\"\"\nif __name__ == '__main__': '{key}'",
                   "package.json": '{"dependencies": {"next": "1"}}', "app/g/route.js": f"export const GET = '{key}'\nexport const GET = 1", "app/g/page.js": "",
                   "pages/p.js": f"app.get('/p', h) // {key}"})
        self.assertEqual(sorted((r["source"]["path"], r["source"]["line"], r["source"]["excerpt"]) for r in self.recs if r["source"]["line"]), [
            ("a.js", 2, "process.env.A"), ("app/g/route.js", 2, "export const GET"), ("b.js", 1, None), ("c.py", 2, "if __name__ == '__main__'"), ("d.js", 3, "app.get('/d'"),
            ("e.js", 1, "process.env.A"), ("f.py", 4, None), ("pages/p.js", 1, None)])      # the route of the file has no line
        self.note("1 excerpt named a folder of this machine and was left out")
        self.note("2 excerpts were left out: the line holds a credential-like string")

    def test_an_expression_over_many_lines_gives_no_excerpt(self):
        for gap, want in ((62, "app.get( '/x'"), (63, "app.get( '/x'"), (64, None)):
            self.lane({"a.js": "app.get(" + "\n" * gap + "'/x', h)"})
            self.assertEqual(self.one("source.route", "GET /x")["source"]["excerpt"], want, gap)
            self.assertEqual([n for n in self.cov["notes"] if "excerpt" in n], [] if want else ["1 excerpt was left out: the expression spans more than 64 lines"])
        self.lane({"a.py": "@app.route(" + "\n" * 64 + f"'/x',\nmethods=['PUT']) # {FT.SECRETS['aws-key']}", "a.js": ""})
        self.note("1 excerpt was left out: the line holds a credential-like string")
        (self.repo / "a.py").unlink()
        # what lies between two parts of an expression is not followed, so it does not count
        self.lane({"a.prisma": "model A {\n" + "  // x\n" * 99 + '  @@map("a1")\n}'})
        self.assertEqual(self.one("source.table", "a1")["source"]["excerpt"], 'model A { @@map("a1")')

    def test_an_import_with_a_query_names_its_file(self):
        self.lane({"a.js": "import './b.svg?raw'; import './c?x=1'; import './no?x'", "b.svg": "", "c.js": ""})
        self.assertEqual((self.graph["imports"], self.graph["unresolved"]), ({"a.js": ["b.svg", "c.js"]}, {"a.js": ["./no"]}))

    def test_a_path_that_is_nowhere_on_the_disk_is_left_out_all_the_same(self):
        shallow = os.path.abspath("/t")  # else the temp folder these tests run in would cover the project root
        temp = mock.patch.dict(os.environ, TEMP=shallow, TMP=shallow)
        temp.start()
        self.addCleanup(temp.stop)
        temp = mock.patch.object(tempfile, "gettempdir", lambda: shallow)
        temp.start()
        self.addCleanup(temp.stop)
        for base in (self.person("gone")[:-5], self.root.as_posix(), str(self.root)):
            path = base.replace("\\", "/") + "/no-such/x"
            self.assertFalse(os.path.exists(path))
            self.lane({"a.js": f"import '{path}.js'; import 'file://{path}.js'; import 'raw!{path}?raw'; import 'ok'\n"
                               f"app.get('/r{path if path[0] == '/' else '/' + path}', h)\napp.get('/ok', h) // {base}",
                       "s.prisma": f'model A {{\n  @@map("{path}")\n}}\nmodel B {{\n}}'})
            self.assertEqual((self.graph["unresolved"], self.graph["routes"]), ({"a.js": ["ok"]}, {"a.js": ["GET /ok"]}))
            self.assertEqual(self.keys("source.table"), ["b"])
            for n, what in ((3, "import specifiers"), (1, "route paths"), (1, "table names")):
                self.note(f"{n} {what} name a path on this machine and were left out")
            self.assertFalse([n for n in self.cov["notes"] if "not stored" in n])  # the engine's guard had nothing to do

    def test_a_placeholder_that_ends_a_folder_name(self):
        self.person("")
        path = f"{self.HOMES}/{self.LOGIN}" + FT.SECRETS["aws-key"]
        self.lane({"a.js": f"import '{path}/x'; import 'ok'; app.get('{path}', h)"})
        self.assertEqual(self.graph, {"files": ["a.js"], "imports": {}, "routes": {}, "tests": [], "unresolved": {"a.js": ["ok"]}})

    def test_a_file_whose_own_path_names_a_folder_of_this_machine(self):
        """A path of the target is relative to it: it stays in the graph; only a record that says it is judged."""
        self.person("")
        plain, odd = f"backup{self.HOMES}/{self.LOGIN}", f".backup{self.HOMES}/{self.LOGIN}"
        self.lane({f"{plain}/x.js": "app.get('/x', h)", f"{plain}/package.json": '{"dependencies": {"react": 1}}',
                   f"{odd}/y.js": "app.get('/y', h)", f"{odd}/package.json": '{"dependencies": {"react": 1}}',
                   "a.test.js": f"import './{plain}/x'; import './{odd}/y'; import 'c'"})
        self.assertEqual(self.graph["files"], sorted(["a.test.js"] + [f"{d}/{n}" for d in (plain, odd) for n in ("package.json", "x.js" if d == plain else "y.js")]))
        self.assertEqual(self.graph["imports"], {"a.test.js": [f"{odd}/y.js", f"{plain}/x.js"]})
        self.assertEqual(self.graph["routes"], {f"{plain}/x.js": ["GET /x"], f"{odd}/y.js": ["GET /y"]})
        less = "1 paths that name a folder of this machine were left out"
        for kind, key, name, kept in (("source.framework", "react", "from", f"{plain}/package.json"), ("source.test", "a.test.js", "imports", f"{plain}/x.js")):
            rec = self.one(kind, key)
            self.assertEqual((rec["data"], rec["coverage"], rec["limitations"]), ({name: [kept]}, "partial", [less]))
        self.assertEqual(self.keys("source.route"), ["GET /x"])
        self.note("1 record that named a folder of this machine was not stored")
        self.assertEqual(self.cov["filesSkipped"], 0)

    def test_what_is_on_the_disk_changes_nothing(self):
        """Only the project and the studied folder count as known here, so a path in the temp folder can come and go."""
        there = self.tmp / "else where" / "x.js"
        files = {"a.js": f"import '{there.as_posix()}'; import '/etc/hosts'\napp.get('/etc/hosts', h)\napp.get('/users/public', h)\n"
                         f"app.get('/dev/null', h)\napp.get('/usr/bin/env', h)"}
        with mock.patch.object(evidence, "known_folders", lambda root, folders=(): evidence.folder_forms([root, *folders])), \
                mock.patch.object(evidence, "_USER_FOLDER", re.compile("(?!)")):  # the temp folder is in the user's home
            stored = []
            for _ in range(2):
                self.lane(files)
                stored.append([(evidence.study_dir(self.root, SID) / n).read_bytes() for n in ("evidence.jsonl", "graph.json")])
                there.parent.mkdir(exist_ok=True)
                there.write_text("")
        self.assertEqual(stored[0], stored[1])
        self.assertEqual(self.graph["unresolved"], {"a.js": sorted([there.as_posix(), "/etc/hosts"])})
        self.assertEqual(self.graph["routes"], {"a.js": ["GET /dev/null", "GET /etc/hosts", "GET /users/public", "GET /usr/bin/env"]})
        self.assertTrue(all(r["source"]["excerpt"] for r in self.recs if r["kind"] == "source.route"))
        for seed in ("GET /users/public", "/etc/hosts"):
            self.assertEqual([f["path"] for f in self.trace(seed)["files"]], ["a.js"])

    def test_nothing_here_asks_the_disk_about_a_text(self):
        for path in OWN_SOURCES:
            self.assertIsNone(re.search(r"exists\(|\.stat\(|_local_token", path.read_text("utf-8")), path.name)

    def test_a_folder_typed_through_a_link_is_known_both_ways(self):
        real, link = self.tmp / "real", self.tmp / "link"
        real.mkdir()
        if not FA._link(link, real, True):
            self.skipTest("no link can be made here")
        with mock.patch.object(evidence, "known_folders", lambda root, folders=(): evidence.folder_forms(folders)):
            self.lane({"a.js": "".join(f"import '{x.as_posix()}/app/y';" for x in (real, link)) + "import 'ok'"}, target=link / "app")
        self.assertEqual(self.graph["unresolved"], {"a.js": ["ok"]})

    def test_a_specifier_that_touches_a_secret_is_left_out(self):
        for secret in ("AIza" + "Sy-FixtureNot_ARealKey-abcdefghijklm"[:35], FT.SECRETS["slack"], FT.SECRETS["aws-key"]):
            self.lane({"a.py": f"import {secret}\nimport os, {secret}\nfrom {secret} import x\nimport json", "b.js": f"import './{secret}'; import 'react'",
                       "c.rs": f"mod {secret};\nmod other;"})
            self.assertEqual(self.graph["unresolved"], {"a.py": ["json", "os"], "b.js": ["react"], "c.rs": ["mod other"]})
            self.assertNotIn(secret[:7], self.stored())
            count = 5 if secret.isalnum() else 3  # a '-' ends the name: `from` and `mod` then have no form at all
            self.note(f"{count} import specifiers hold a credential-like string or a part of one and were left out")
        self.lane({"a.js": f"import './{secret}'; import 'a'", f"{secret}.js": ""})  # a file of the target keeps its edge
        self.assertEqual((self.graph["imports"]["a.js"], self.graph["unresolved"]["a.js"]), (["<secret:aws-key>.js"], ["a"]))

    def test_a_path_with_backslashes_only(self):
        self.person("")
        path = self.person("work/a.txt").replace("/", "\\")
        self.lane({"a.py": f"os.environ['A']  {path}", "s.prisma": f'model A {{\n  @@map("{path}")\n}}\nmodel B {{\n}}'})
        self.assertIsNone(self.one("source.env", "A")["source"]["excerpt"])
        self.assertEqual(self.keys("source.table"), ["b"])
        self.assertNotIn(self.LOGIN, self.stored())

    def test_a_studied_folder_at_the_top_of_the_disk_is_no_prefix(self):
        top = Path(os.path.abspath("/fixture-top"))  # every route below /fixture-top would be lost
        for folder, deep in ((top, False), (top / "deep" / "er", True)):
            study = source._Study(types.SimpleNamespace(path=folder, folders=(str(folder),)), engine.Emitter(SID, ".", safety.Budget(), "tool:source@0"),
                                  {"projectRoot": self.root})
            route = folder.as_posix().removeprefix(folder.drive) + "/x.js"
            self.assertIs(study.local(route, "x"), deep and not folder.drive)
            self.assertIs(study.local(folder.as_posix() + "/x.js", "x"), deep or bool(folder.drive))

    def test_the_letters_a_secret_is_masked_with_are_not_in_the_text(self):
        key = FT.SECRETS["aws-key"]
        masked, back = source._masked("\u4e00\u4e01 " + key + " b")
        self.assertEqual(masked, "\u4e00\u4e01 " + "\u4e02" * len(key) + " b")
        self.assertEqual(back(masked), "\u4e00\u4e01 <secret:aws-key> b")
        self.assertEqual(source._masked("Bearer\n" + "t" * 20)[0], "\u4e00" * 6 + "\n" + "\u4e00" * 20)

    def test_two_runs_give_the_same_bytes(self):
        FT.make_repo(self.repo)
        folder = evidence.study_dir(self.root, SID)

        def stored():
            self.lane()
            trace.trace(self.root, "GET /items", SID)
            shutil.copyfile(folder / "traces" / named("GET /items", "get-items"), folder / "t.json")
            shutil.rmtree(folder / "traces")
            return [(folder / n).read_bytes() for n in ("evidence.jsonl", "graph.json", "t.json")]
        first = stored()
        real = os.walk

        def backwards(*a, **kw):
            for base, dirs, files in real(*a, **kw):
                dirs.reverse()
                yield base, dirs, files[::-1]
        with mock.patch.object(safety.os, "walk", backwards):
            again = stored()
        self.assertEqual(first, again)
        self.assertNotIn(b"\r", first[1])

    def test_line_endings_do_not_change_the_facts(self):
        text = "import {\n a\n} from './b'\napp.get('/x', h)\n/* c\n */\nprocess.env.A\n"
        self.lane({"a.js": text, "b.js": ""})
        one = [(r["kind"], r["key"], r["source"]["line"], r["source"]["digest"]) for r in self.recs if r["source"]["path"]]
        self.lane({"a.js": text.replace("\n", "\r\n")})
        self.assertEqual(one, [(r["kind"], r["key"], r["source"]["line"], r["source"]["digest"]) for r in self.recs
                               if r["source"]["path"]])


# ------------------------------------------------------------------------------------------------ study trace

class TraceTest(Base):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"

    def fixture(self):
        _, facts = FT.make_repo(self.repo)
        self.lane()
        return facts

    def chain(self, n=9):
        """c0 -> c1 -> ... ; t.test.js -> helper.js -> c0."""
        files = {f"c{i}.js": f"import './c{i + 1}'\nprocess.env.E{i}\n" for i in range(n)}
        files[f"c{n}.js"] = ""
        files.update({"helper.js": "import './c3'", "t.test.js": "import './helper'; process.env.T", "far.test.js": "import './t.test'"})
        self.lane(files)

    def test_the_fixture_trace(self):
        facts = self.fixture()
        for seed, want in facts["trace"].items():
            got = self.trace(seed)
            self.assertEqual({k: got[k] for k in ("files", "env", "tables")}, {k: want[k] for k in ("files", "env", "tables")})
            self.assertEqual(got["seed"], seed)
            stored = json.loads((evidence.study_dir(self.root, SID) / "traces" / named(seed, core.slug(seed))).read_text("utf-8"))
            self.assertEqual(stored, got)
            self.assertEqual(set(stored), {"seed", "files", "env", "tables", "limitations"})

    def test_every_form_of_seed(self):
        facts = self.fixture()
        for form, seed in facts["seeds"].items():
            if facts["seed_files"][form]:
                got = [f["path"] for f in self.trace(seed)["files"] if f["role"] == "seed"]
                self.assertEqual(got, facts["seed_files"][form], form)
            else:
                e = self.fails("seed-not-found", self.trace, seed)
                self.assertEqual(e.code, 1)
        for seed, want in (("/items", ["src/routes/items.js"]), ("get /items/{x}", ["app/items/[id]/page.tsx", "src/routes/items.js"]),
                           ("GET /items/:id", ["app/items/[id]/page.tsx", "src/routes/items.js"]), ("GET /ping-any", ["src/server.js"]),
                           ("ANY /ping-any", ["src/server.js"]), ("./src/db.js", ["src/db.js"]), ("src\\db.js", ["src/db.js"]),
                           ("repo/src/db.js", ["src/db.js"]), ("GET /docs/{a*}", ["app/docs/[...slug]/page.tsx"])):
            self.assertEqual([f["path"] for f in self.trace(seed)["files"] if f["role"] == "seed"], want, seed)
        for seed in ("PUT /items", "GET /docs/{a}", "GET /item", "ANY /items", "validateIte("):
            self.fails("seed-not-found", self.trace, seed)

    def test_a_definition_wins_over_a_mention(self):
        self.lane({"a.js": "thing()", "b.js": "function thing() {}", "c.md": "function thing", "d.js": "function things() {}"})
        self.assertEqual([f["path"] for f in self.trace("thing")["files"]], ["b.js"])
        self.assertEqual([f["path"] for f in self.trace("hing()")["files"]], ["a.js", "b.js"])

    def test_depths_and_roles(self):
        self.chain()
        got = {f["path"]: (f["role"], f["depth"]) for f in self.trace("c3.js", 2)["files"]}
        self.assertEqual(got, {"c3.js": ("seed", 0), "c4.js": ("uses", 1), "c5.js": ("uses", 2), "c2.js": ("used-by", 1),
                               "helper.js": ("used-by", 1), "c1.js": ("used-by", 2), "t.test.js": ("test", 1),
                               "far.test.js": ("test", 2)})
        result = self.trace("c3.js", 2)
        self.assertEqual(result["env"], ["E1", "E2", "E3", "E4", "E5"])
        self.assertIn("imports deeper than 2 steps were not followed", result["limitations"])
        self.assertIn("files that use the seed over more than 2 steps were not followed", result["limitations"])
        self.assertEqual(sum(f["role"] == "uses" for f in self.trace("c3.js", 6)["files"]), 6)
        self.assertEqual(self.trace("c3.js", 6)["limitations"],
                         ["files that use the seed over more than 2 steps were not followed"])
        for bad in (0, 7, -1, True, None):
            self.assertEqual(self.fails("usage", self.trace, "c3.js", bad).code, 64)

    def test_a_test_that_is_the_seed_or_used_by_it_keeps_that_role(self):
        self.lane({"a.test.js": "import './b.test'", "b.test.js": "", "c.test.js": "import './a.test'"})
        self.assertEqual([(f["path"], f["role"]) for f in self.trace("a.test.js")["files"]],
                         [("a.test.js", "seed"), ("b.test.js", "uses"), ("c.test.js", "test")])

    def test_a_graph_whose_list_of_files_is_short(self):
        self.lane({"a.js": "import './b'", "b.js": "", "c.js": "app.get('/c', h)"})
        path = evidence.study_dir(self.root, SID) / "graph.json"
        path.write_text(json.dumps(dict(self.graph, files=[], tests=["t.js"])), encoding="utf-8")
        for seed in ("a.js", "b.js", "c.js", "t.js"):
            self.assertEqual(self.trace(seed)["files"][0], {"path": seed, "role": "seed", "depth": 0})

    def test_a_seed_that_is_no_unicode(self):
        self.lane({"a.js": "x\ufffd"})
        self.assertEqual(self.trace("x\udce9")["seed"], "x\ufffd")

    def test_a_test_two_imports_away(self):
        self.lane({"a.js": "", "h.js": "import './a'", "i.js": "import './h'", "j.js": "import './i'", "t.test.js": "import './j'",
                   "k.js": "import './j'", "u.test.js": "import './k'", "v.test.js": "import './u.test'"})
        got = {f["path"]: (f["role"], f["depth"]) for f in self.trace("a.js")["files"]}
        self.assertEqual(got, {"a.js": ("seed", 0), "h.js": ("used-by", 1), "i.js": ("used-by", 2), "t.test.js": ("test", 2)})

    def test_a_cycle_ends(self):
        self.lane({"a.js": "import './b'", "b.js": "import './a'"})
        self.assertEqual([(f["path"], f["role"]) for f in self.trace("a.js", 6)["files"]], [("a.js", "seed"), ("b.js", "uses")])

    def test_the_records(self):
        self.fixture()
        before = evidence.load(self.root, SID)
        self.trace("GET /items")
        new = [r for r in evidence.load(self.root, SID) if r["kind"] == "trace.file"]
        self.assertEqual(len(new), 9)
        route = [r["id"] for r in before if r["key"] == "GET /items"]
        by_path = {r["source"]["path"]: r for r in new}
        for path, r in by_path.items():
            self.assertEqual(evidence.validate_record(r), [])
            self.assertEqual((r["key"], r["basis"], r["links"]), (f"GET /items -> {path}", "derived", route))
            self.assertEqual(r["source"]["digest"] is None, bool(r["limitations"]), path)
        self.assertEqual(by_path["src/db.js"]["data"], {"role": "uses", "depth": 1})
        self.assertEqual(by_path["src/db.js"]["source"]["digest"], engine.proof_digest_bytes((self.repo / "src/db.js").read_bytes()))
        counts = evidence.load_study(self.root, SID)["counts"]
        self.assertEqual((counts["evidence"], counts["byKind"]["trace.file"]), (len(before) + 9, 9))
        log = (self.root / ".blueprint/log.jsonl").read_text("utf-8").splitlines()
        self.assertEqual(json.loads(log[-1])["event"], "trace")
        self.trace("GET /items")
        lines = (evidence.study_dir(self.root, SID) / "evidence.jsonl").read_text("utf-8").splitlines()
        self.assertEqual(len(lines), len(before) + 9)

    def test_a_secret_typed_into_a_record_is_not_copied(self):
        self.lane({"a.js": "process.env.OLD"})
        path, key = evidence.study_dir(self.root, SID) / "evidence.jsonl", FT.SECRETS["aws-key"]
        path.write_text(path.read_text("utf-8").replace('"key": "OLD"', f'"key": "{key}"').replace('"key":"OLD"', f'"key":"{key}"'),
                        encoding="utf-8")
        self.assertEqual(self.trace("a.js")["env"], ["<secret:aws-key>"])

    def test_superseded_records_are_not_facts(self):
        self.lane({"a.js": "process.env.OLD\nprocess.env.NEW"})
        path = evidence.study_dir(self.root, SID) / "evidence.jsonl"
        recs = [dict(r, superseded=True) if r["key"] == "OLD" else r for r in evidence.load(self.root, SID)]
        path.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
        self.assertEqual(self.trace("a.js")["env"], ["NEW"])

    def test_more_seeds_than_the_limit(self):
        self.lane({f"f{i:02}.js": "app.get('/x', h)" for i in range(23)})
        got = self.trace("GET /x")
        self.assertEqual([f["path"] for f in got["files"]], [f"f{i:02}.js" for i in range(20)])
        self.assertEqual(got["limitations"], ["23 files match the seed; only the first 20 were traced"])
        self.assertEqual({len(r["links"]) for r in evidence.load(self.root, SID) if r["kind"] == "trace.file"}, {20})

    def test_the_evidence_limit(self):
        self.chain()
        with mock.patch.dict(safety.LIMITS, evidencePerKind=2):
            got = self.trace("c3.js")
        self.assertIn("only the first 2 files have a record: the study is at its evidence limit", got["limitations"])
        self.assertEqual(sum(r["kind"] == "trace.file" for r in evidence.load(self.root, SID)), 2)
        self.assertGreater(len(got["files"]), 2)

    def test_a_long_seed_keeps_the_path_in_the_key(self):
        seed = "x" * 300
        self.lane({"dir/a.js": seed, "dir/b.js": seed})
        self.trace(seed)
        found = [r["key"] for r in evidence.load(self.root, SID) if r["kind"] == "trace.file"]
        self.assertEqual(sorted(k.rsplit(" -> ")[1] for k in found), ["dir/a.js", "dir/b.js"])
        self.assertLessEqual(max(map(len, found)), 200)

    def test_a_target_that_is_not_in_the_project(self):
        out = self.tmp / "out"
        self.lane({"a.js": "function thing() {}\napp.get('/x', h)"}, target=out)
        self.trace("GET /x")
        self.trace("a.js")
        e = self.fails("seed-not-found", self.trace, "thing")
        self.assertIn("not in this project", e.message)

    def test_a_target_replaced_by_a_file_is_not_searched(self):
        self.lane({"a.js": "word"})
        shutil.rmtree(self.repo)
        self.repo.write_text("word")
        self.assertIn("the studied folder is not in this project", self.fails("seed-not-found", self.trace, "word").message)

    def test_a_target_replaced_by_a_link_is_not_searched(self):
        self.lane({"a.js": "function thing() {}"})
        out = self.tmp / "out"
        shutil.move(self.repo, out)
        if not FA._link(self.repo, out, True):
            self.skipTest("cannot make a link here")
        self.fails("seed-not-found", self.trace, "thing")

    def test_the_project_root_is_searched_without_its_blueprint_folder(self):
        self.repo = self.root
        self.put(".blueprint/x.js", "function thing() {}")
        self.put(".git/x.js", "function thing() {}")
        with mock.patch.object(source.core, "git_ls_files", lambda root: None):
            self.lane({"a.js": "thing()"}, target=self.root)
        path = evidence.study_dir(self.root, SID) / "graph.json"
        self.graph["files"] += [".blueprint/x.js", ".git/x.js"]
        path.write_text(json.dumps(self.graph), encoding="utf-8")
        self.assertEqual([f["path"] for f in self.trace("thing")["files"]], ["a.js"])

    def test_files_that_changed_or_went_away_are_said(self):
        self.lane({"a.js": "process.env.A; thing", "b.js": "thing"})
        self.put("a.js", "process.env.A; thing()", self.repo)
        (self.repo / "b.js").unlink()
        self.assertEqual(self.trace("thing")["limitations"], ["1 files could not be read when the seed was looked for",
                                                              "1 files that match the seed changed after the study"])

    def test_a_search_that_runs_out_of_time(self):
        self.lane({"a.js": "thing", "b.js": "thing"})
        with mock.patch.dict(safety.LIMITS, totalBytes=5):
            got = self.trace("thing")
        self.assertEqual([f["path"] for f in got["files"]], ["a.js"])
        self.assertEqual(got["limitations"], ["the search for the seed was stopped by the byte-limit"])

    def test_a_truncated_study_and_open_imports_are_said(self):
        self.lane({"a.js": "import 'x'; import 'y'"})
        self.trace("a.js")
        first = [r for r in evidence.load(self.root, SID) if r["kind"] == "trace.file"]
        self.assertEqual([r["coverage"] for r in first], ["complete"])  # a package is no gap in the trace
        self.lane()
        path = evidence.study_dir(self.root, SID) / "study.json"
        study = json.loads(path.read_text("utf-8"))
        study["coverage"]["truncated"] = True
        path.write_text(json.dumps(study), encoding="utf-8")
        got = self.trace("a.js")["limitations"]
        self.assertEqual(len(got), 2)
        self.assertIn("stopped by a limit", got[0])
        self.assertIn("2 imports", got[1])
        self.assertTrue(all(r["coverage"] == "partial" for r in evidence.load(self.root, SID) if r["kind"] == "trace.file"))

    def test_seeds_that_are_refused(self):
        self.lane({"a.js": "x"})
        for seed in ("", "  ", "a\nb", "x" * 501, str(self.root / "a.js"), self.root.as_posix()):
            e = self.fails("usage", self.trace, seed)
            self.assertEqual(e.code, 64)
            self.assertNotIn(str(self.root), e.message + str(e.next))
            self.assertNotIn(self.root.as_posix(), e.message + str(e.next))

    def test_a_secret_in_the_seed_is_not_stored(self):
        key = FT.SECRETS["aws-key"]
        self.lane({"a.js": f"x = '{key}'"})
        self.assertEqual(self.trace(key)["seed"], "<secret:aws-key>")
        self.assertNotIn(key, "".join(TC.project_text(self.root).values()))
        self.assertNotIn(key.lower(), " ".join(TC.project_text(self.root)))

    def test_the_file_name_holds_a_hash_of_the_seed(self):
        for seed, slug in (("con", "con"), ("console", "console"), ("\u00e9", "x"), ("GET /items", "get-items")):
            self.assertEqual(trace._file_name(seed), named(seed, slug))
        long = "apps/web/src/components/settings/profile/"
        self.lane({long + "a.js": "", long + "b.js": "", "c.js": f"x = '{FT.SECRETS['aws-key']}'"})
        folder = evidence.study_dir(self.root, SID) / "traces"
        for name in "ab":
            self.trace(f"  {long}{name}.js ")
        slug = "apps-web-src-components-settings-profile"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted(named(f"{long}{n}.js", slug) for n in "ab"))
        shutil.rmtree(folder)
        self.trace(FT.SECRETS["aws-key"])  # the hash of the text as stored, never of the secret
        self.assertEqual([p.name for p in folder.iterdir()], [named("<secret:aws-key>", "secret-aws-key")])

    def test_a_walk_that_runs_out_of_time(self):
        self.chain()
        whole = self.trace("c3.js")["files"]
        for step, stopped in ((0, "the reading of the import graph was"), (1, "the walk over the import graph was")):
            sizes = set()
            for n in range(1, 40):
                budgets, real = [], safety.Budget

                def budget(*a, n=n, **kw):
                    budgets.append(1)
                    return real(clock=Clock(n + 1)) if len(budgets) == step + 1 else real()
                with mock.patch.object(safety, "Budget", budget):
                    try:
                        got = self.trace("c3.js")
                    except BlueprintError as e:
                        self.assertEqual((e.error, step), ("seed-not-found", 0))
                        self.assertIn(stopped, e.message)
                        continue
                sizes.add(len(got["files"]))
                self.assertIn("c3.js", [f["path"] for f in got["files"]])
                if any(stopped in x and "time-limit" in x for x in got["limitations"]):
                    continue
                self.assertEqual(got["files"], whole)
                break
            else:
                self.fail("it always ran out of time")
            self.assertGreater(len(sizes), step)

    def test_every_loop_over_the_graph_looks_at_the_time(self):
        budget, names = mock.Mock(), [f"n{i}" for i in range(300)]
        self.assertIs(trace._reach({}, names, lambda p: [p + "x"] if p[-1] != "x" else [p[:-1]], 1, budget), False)
        self.assertEqual(budget.check_time.call_count, 600)  # the step, and the look beyond it
        looks, real = [], safety.Budget.check_time
        with mock.patch.object(safety.Budget, "check_time", lambda b: looks.append(1) or real(b)):
            trace._walk(types.SimpleNamespace(imports={n: [] for n in names}, tests=set()), ["s"], 3, [])
            self.assertGreaterEqual(len(looks), 300)
            self.lane({"a.js": ""})
            path = evidence.study_dir(self.root, SID) / "graph.json"
            path.write_text(json.dumps(dict(self.graph, files=names)), encoding="utf-8")
            looks.clear()
            trace._Graph(self.root, SID, {})
            self.assertGreaterEqual(len(looks), 300)
            looks.clear()
            trace._route_keys(types.SimpleNamespace(routes={"a.js": [f"GET /{i}" for i in range(3000)]}), "/x", [])
            self.assertGreaterEqual(len(looks), 3000 // 256)

    def test_a_route_search_that_runs_out_of_time(self):
        limits, real = [], safety.Budget
        with mock.patch.object(safety, "Budget", lambda: real(clock=Clock(3))):
            got = trace._route_keys(types.SimpleNamespace(routes={n: ["GET /x"] for n in "abc"}), "/x", limits)
        self.assertEqual((got, limits), ({"GET /x"}, ["the search for the route was stopped by the time-limit"]))

    def test_a_graph_that_was_refused_is_said(self):
        def refuse(em, name, data):
            em._add_note(f"graph.json named a folder of this machine in 2 strings, the first in the entry of a.js, and was not stored", True)
        with mock.patch.object(engine.Emitter, "file", refuse):
            self.lane({"a.js": "x"})
        self.assertIsNone(self.graph)
        e = self.fails("target-unsupported", self.trace, "a.js")
        self.assertIn("it named a folder of this machine and was not stored", e.message)
        self.assertNotIn("run study source on its target first", e.message)
        path = evidence.study_dir(self.root, SID) / "study.json"
        study = json.loads(path.read_text("utf-8"))
        first = "run study source on its target first"
        for notes, want in ((["graph.json is larger than 32 MiB and was not stored"], "it was larger than 32 MiB and was not stored"),
                            (["x", 5, None, {}], first), ([], first), ("graph.json named a folder of this machine in it was not stored", first), (5, first),
                            (["graph.json x was not stored"], first), (None, first),
                            (["graph.json named a folder of this machine in 2 strings"], first), (["graph.json is larger than 32 MiB"], first)):
            study["coverage"]["notes"] = notes
            with mock.patch.object(evidence, "load_study", lambda root, sid: study):
                self.assertIn(want, self.fails("target-unsupported", self.trace, "a.js").message, notes)
        for coverage in (None, [], 5):
            self.assertIsNone(trace._refused_graph({"coverage": coverage}))

    def test_a_graph_the_engine_really_refuses(self):
        with mock.patch.object(source._Study, "local", lambda *a: False):
            self.lane({"a.js": f"import '{self.root.as_posix()}/x'"})
        self.assertIsNone(self.graph)
        self.assertIn("it named a folder of this machine", self.fails("target-unsupported", self.trace, "a.js").message)

    def test_links_are_not_multiplied(self):
        self.lane({"a.js": "import './b'\n" + "\n".join(f"app.get('/x/:p{i}', h)" for i in range(25)), "b.js": ""})
        self.assertIn("25 route records match the seed; each record links to the first 20", self.trace("GET /x/:id")["limitations"])
        links = [r["links"] for r in evidence.load(self.root, SID) if r["kind"] == "trace.file"]
        self.assertEqual([len(x) for x in links], [20, 20])

    def test_a_seed_with_an_address_is_looked_for_and_not_stored(self):
        mail, word = "bob.smith" + "@" + "corp.test", "tokvalue1"
        self.lane({"a.js": f"x = '{mail}'; y = 'https://h.test/a?k={word}'; app.get('/cb', h)"})
        for seed in (mail, f"https://h.test/a?k={word}", f"/cb?k={word}"):
            self.assertEqual([f["path"] for f in self.trace(seed)["files"]], ["a.js"], seed)
        text = "".join(TC.project_text(self.root).values()) + " ".join(TC.project_text(self.root))
        self.assertEqual([x for x in ("bob.smith", "bob-smith", word) if x in text], [])

    def test_the_lock_is_held_while_the_trace_is_written(self):
        self.lane({"a.js": "x"})
        real, held = evidence.write_text, []

        def write(path, text):
            held.append((path.parent.name, core._holding(self.root)))
            return real(path, text)
        with mock.patch.object(evidence, "write_text", write):
            self.trace("a.js")
        self.assertIn(("traces", True), held)
        self.assertNotIn(False, [h for _, h in held])

    def test_a_trace_that_cannot_be_put_in_place_leaves_the_old_one(self):
        self.chain()
        self.trace("c0.js", 1)
        folder = evidence.study_dir(self.root, SID) / "traces"
        file, = folder.iterdir()
        old = file.read_bytes()
        with mock.patch.object(core, "_retry_windows", side_effect=PermissionError(13, "Permission denied")):
            self.fails("write-failed", self.trace, "c0.js", 2)
        self.assertEqual([p.read_bytes() for p in folder.iterdir()], [old])
        self.trace("c0.js", 2)
        self.assertNotEqual(file.read_bytes(), old)  # positive control

    def test_error_identifiers(self):
        self.fails("study-not-found", self.trace, "x", 3, "S-none")
        self.fails("study-not-found", self.trace, "x", 3, "../x")
        self.lane({"a.js": "x"})
        graph = evidence.study_dir(self.root, SID) / "graph.json"
        with mock.patch.dict(safety.LIMITS, laneFileBytes=10):
            self.assertIn("larger", self.fails("bad-study", self.trace, "a.js").message)
        graph.unlink()
        e = self.fails("target-unsupported", self.trace, "a.js")
        self.assertEqual((e.code, e.message), (1, f"study {SID} has no import graph; run study source on its target first"))
        self.assertEqual(e.next, "run study source on the studied folder, then run the same command again")
        self.assertFalse((graph.parent / "traces").exists())

    def test_a_study_written_again_meanwhile(self):
        self.lane({"a.js": "x"})
        graph = evidence.study_dir(self.root, SID) / "graph.json"
        real = trace._records

        def again(*args):
            graph.write_text(graph.read_text("utf-8") + " ", encoding="utf-8")
            return real(*args)
        with mock.patch.object(trace, "_records", again):
            self.fails("state-busy", self.trace, "a.js")
        self.assertFalse((graph.parent / "traces").exists())
        self.assertFalse([r for r in evidence.load(self.root, SID) if r["kind"] == "trace.file"])

    def test_something_in_the_way_writes_nothing(self):
        self.lane({"a.js": "x"})
        folder, out = evidence.study_dir(self.root, SID), self.tmp / "elsewhere"
        out.mkdir()
        good = (folder / "evidence.jsonl").read_bytes()
        if FA._link(folder / "traces", out, True):
            self.fails("write-failed", self.trace, "a.js")
            self.assertEqual(list(out.iterdir()), [])
            os.rmdir(folder / "traces") if os.name == "nt" else os.unlink(folder / "traces")
        (folder / "traces").write_text("x")
        self.fails("write-failed", self.trace, "a.js")
        (folder / "traces").unlink()
        (folder / "traces" / named("a.js", "a-js")).mkdir(parents=True)
        self.fails("write-failed", self.trace, "a.js")
        self.assertEqual((folder / "evidence.jsonl").read_bytes(), good)
        shutil.rmtree(folder / "traces")
        (folder / "evidence.jsonl").unlink()
        (folder / "evidence.jsonl").mkdir()
        self.fails("write-failed", self.trace, "a.js")
        self.assertFalse((folder / "traces").exists())

    def test_a_link_in_any_place_is_not_written_through(self):
        self.lane({"a.js": "x"})
        self.trace("a.js")
        folder = evidence.study_dir(self.root, SID)
        for name in ("traces", "evidence.jsonl", "traces/" + named("a.js", "a-js")):
            place, away = folder / name, self.tmp / "away"
            before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
            os.rename(place, away)
            linked = FA._link(place, away, away.is_dir())
            with self.subTest(name):
                if not linked:
                    self.skipTest("no link of this kind can be made here")
                self.assertIn(name + " is a link", self.fails("write-failed", self.trace, "a.js").message)
                self.assertEqual({p: p.read_bytes() for p in before}, before)
            if linked:
                os.rmdir(place) if os.name == "nt" and away.is_dir() else os.unlink(place)
            os.rename(away, place)

    def test_a_disk_that_refuses_is_write_failed(self):
        self.lane({"a.js": "x"})
        for name in ("append_held", "write_text"):
            with mock.patch.object(evidence, name, side_effect=PermissionError(13, "Permission denied")):
                self.fails("write-failed", self.trace, "a.js")

    def test_the_lock_is_held_once_and_only_to_write(self):
        self.lane({"a.js": "thing"})
        real, held = core.state_lock, []

        @contextlib.contextmanager
        def lock(root):
            with real(root):
                held.append(1)
                with mock.patch.object(engine.Target, "read", side_effect=AssertionError):
                    yield
        with mock.patch.object(core, "state_lock", lock):
            self.trace("thing")
        self.assertEqual(held, [1])

    def test_the_command(self):
        self.fixture()
        done = S.run_script(S.LAUNCHER, ["study", "trace", "GET /items", "--study", SID, "--root", self.root], self.root)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        for want in (f"Trace of GET /items in {SID}: 9 files.", "seed:\n  src/routes/items.js", "used-by:\n  src/server.js\n    bin/cli.js",
                     "tables: items, users", f"Written to .blueprint/studies/{SID}/traces/{named('GET /items', 'get-items')}."):
            self.assertIn(want, done.stdout)
        done = S.run_script(S.LAUNCHER, ["study", "trace", "GET /items", "--study", SID, "--json", "--root", self.root], self.root)
        got = json.loads(done.stdout)
        self.assertEqual((got["ok"], got["command"], len(got["data"]["files"])), (True, "study trace", 9))
        for args, code in ((["x-none-x"], 1), (["a", "--depth", "9"], 64)):
            done = S.run_script(S.LAUNCHER, ["study", "trace", *args, "--study", SID, "--root", self.root], self.root)
            self.assertEqual(done.returncode, code, done.stderr)

    def test_the_study_command(self):
        FT.make_repo(self.repo)
        done = S.run_script(S.LAUNCHER, ["study", "source", self.repo, "--own", "--id", SID, "--root", self.root], self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("118 evidence records", done.stdout)

    def test_the_list_of_readable_files_is_the_lanes(self):
        self.assertEqual(set(trace.CODE_EXT), set(data_scan.SCAN_EXT))
        self.assertEqual(set(trace.TEXT_EXT), set(data_scan.SCAN_EXT) | set(source.MANIFEST_EXT))
        self.assertEqual(trace.TEXT_NAMES, source.MANIFEST_NAMES)


# ------------------------------------------------------------------------------------------------ damage

def keys_read(path):
    """The keys a module reads (test_evidence.keys_read, for one of these two modules)."""
    with mock.patch.object(TE, "OWN_SOURCES", (path,)):
        return TE.keys_read()


class DamageTest(Base):
    """`study trace` over damaged files: only a BlueprintError may come out, and only the errors of 7.2."""

    ALLOWED = {"seed-not-found", "bad-study", "write-failed", "target-unsupported", "study-not-found"}

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.lane({"a.js": "import './b'; import 'x'\napp.get('/x', h)\nprocess.env.A", "b.js": "", "a.test.js": "import './a'"})
        self.folder = evidence.study_dir(self.root, SID)
        self.good = {n: (self.folder / n).read_bytes() for n in ("graph.json", "study.json", "evidence.jsonl")}

    def restore(self):
        for name, data in self.good.items():
            path = self.folder / name
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink(missing_ok=True)
            path.write_bytes(data)

    def run_all(self, what, seeds=("GET /x", "a.js", "import")):
        seen = set()
        for seed in seeds:
            args = types.SimpleNamespace(seed=seed, study=SID, depth=3, json=True, cmd="study trace")
            try:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    trace.command("trace", args, self.root)
                json.loads(out.getvalue())
                seen.add("ok")
            except BlueprintError as e:
                self.assertIn(e.error, self.ALLOWED, what)
                seen.add(e.error)
        return seen

    def sweep(self, name, obj, write, seeds):
        n, seen = 0, set()
        obj = dict(dict.fromkeys(keys_read(OWN_SOURCES[1])), **obj)  # every key the module names, there or not
        for spot, value, new in TE.damaged(obj):
            (self.folder / name).write_text(write(new), encoding="utf-8")
            seen |= self.run_all((name, spot, value), seeds)
            self.restore()
            n += 1
        return n, seen

    def test_every_type_at_every_place_of_the_graph(self):
        n, seen = self.sweep("graph.json", json.loads(self.good["graph.json"]), json.dumps, ("GET /x", "import"))
        self.assertGreater(n, 200)
        self.assertIn("ok", seen)
        self.assertIn("seed-not-found", seen)

    def test_every_type_at_every_place_of_the_study_and_a_record(self):
        self.sweep("study.json", json.loads(self.good["study.json"]), json.dumps, ("import",))
        lines = self.good["evidence.jsonl"].decode().splitlines()
        rec = next(r for r in map(json.loads, lines) if r["kind"] == "source.route")
        rest = [x for x in lines if json.loads(x)["id"] != rec["id"]]
        self.sweep("evidence.jsonl", rec, lambda r: "\n".join(rest + [json.dumps(r)]) + "\n", ("GET /x",))

    def test_every_type_at_every_place_of_a_manifest(self):
        keys = keys_read(OWN_SOURCES[0])
        self.assertLessEqual({"main", "bin", "scripts", "dependencies", "devDependencies", "compilerOptions", "paths"}, set(keys))
        for name, obj in (("package.json", {"main": "a.js", "bin": {"x": "b.js"}, "scripts": {"start": "node a.js"},
                                            "dependencies": {"next": "1"}, "devDependencies": {"vue": "1"}}),
                          ("tsconfig.json", {"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./*"]}}})):
            extra = [k for k in keys if k in ("start", "main", "bin", "paths", "baseUrl", "compilerOptions", "dependencies")]
            for spot, value, new in TE.damaged(obj, extra):
                self.lane({name: json.dumps(new), "z.js": "app.get('/last', h)"})
                self.assertEqual(self.cov["skipped"], {}, (spot, value))
                self.one("source.route", "GET /last")

    def test_wrong_types_are_read_as_empty_and_said(self):
        for new in ({"files": 5, "routes": {"a.js": ["GET /x", 5]}}, {"routes": {"a.js": ["GET /x"]}, "imports": []},
                    {"files": [], "routes": {"a.js": ["GET /x"], "../b": []}, "imports": {}, "unresolved": {}, "tests": []}):
            (self.folder / "graph.json").write_text(json.dumps(new), encoding="utf-8")
            got = self.trace("GET /x")
            self.assertEqual([f["path"] for f in got["files"]], ["a.js"])
            self.assertIn("parts of graph.json have a wrong type and were read as empty", got["limitations"])

    def test_paths_that_are_no_paths(self):
        key = FT.SECRETS["aws-key"]
        bad = ["../x.js", "/etc/x.js", "C:/x.js", "a/C:/x.js", "a\\x.js", "", ".", "a\nb", key + ".js", "x" * 5000]
        graph = {"files": ["a.js"], "imports": {"a.js": bad}, "unresolved": {}, "routes": {}, "tests": []}
        (self.folder / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
        got = self.trace("a.js")
        self.assertEqual([f["path"] for f in got["files"]], ["a.js"])
        self.assertEqual(got["limitations"], ["parts of graph.json have a wrong type and were read as empty"])

    def test_text_that_is_no_graph(self):
        for data in (b"", b"{", b"[]", b"5", b"null", b"\xff\xfe", b'{"files": NaN}', b"[" * 200000, b'{"a":1}}'):
            (self.folder / "graph.json").write_bytes(data)
            self.assertEqual(self.run_all(data[:20]), {"bad-study"}, data[:20])
        (self.folder / "graph.json").write_bytes(b"\xff\xfe")
        self.assertIn("is not UTF-8 text", self.fails("bad-study", self.trace, "a.js").message)

    def test_something_else_in_place_of_each_file(self):
        out = self.tmp / "out"
        out.mkdir()
        self.put("f.json", self.good["graph.json"], out)
        for name in self.good:
            kinds = [lambda p: p.mkdir(), lambda p: FA._link(p, out, True), lambda p: FA._link(p, out / "f.json", False)]
            if hasattr(os, "mkfifo"):
                kinds.append(os.mkfifo)
            for make in kinds:
                path = self.folder / name
                path.unlink()
                if make(path) is not False:
                    seen = self.run_all(name)
                    self.assertNotIn("ok", seen, name)
                    if name == "graph.json":
                        self.assertEqual(seen, {"bad-study"})
                if path.exists() or path.is_symlink() or os.path.lexists(path):
                    os.rmdir(path) if os.name == "nt" and path.is_dir() else path.rmdir() \
                        if path.is_dir() and not path.is_symlink() else os.unlink(path)
                path.write_bytes(self.good[name])

    def test_the_launcher_never_reports_an_incident(self):
        for data in (b"[" * 200000, b'{"files": {"a": 1}, "imports": [[]], "routes": "x", "tests": {}, "unresolved": 5}'):
            (self.folder / "graph.json").write_bytes(data)
            done = S.run_script(S.LAUNCHER, ["study", "trace", "import", "--study", SID, "--root", self.root], self.root)
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertNotIn("Traceback", done.stderr)


# ------------------------------------------------------------------------------------------------ package rules

class PackageTest(unittest.TestCase):
    def test_nothing_is_run_and_git_is_asked_once(self):
        for path in OWN_SOURCES:
            src = path.read_text(encoding="utf-8")
            for bad in ("import subprocess", "subprocess.", "os.system", "ctypes", "importlib", "_git(", "extractall", ".extract(",
                        "urllib", "socket", "http.client", "open("):
                self.assertNotIn(bad, src, f"{path.name}: {bad}")
            self.assertIsNone(re.search(r"(?<![\w.])(exec|eval|compile|__import__)\(", src), path.name)
            self.assertEqual(len(re.findall(r"git_ls_files\(", src)), 1 if path.name == "source.py" else 0)
            self.assertNotRegex(src, r"(?m)^\s*(from|import) .*\b(web|desktop|mobile|datafiles|asar|dex)\b")
        self.assertNotIn("source", re.findall(r"(?m)^from bp\.study import (.*)$", OWN_SOURCES[1].read_text("utf-8"))[0])

    def test_python_3_10_can_read_the_files(self):
        import ast
        for path in OWN_SOURCES + (Path(__file__),):
            ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 10))


# pattern -> (how, prefix, filler, terminator); how: "scan" through safety.finditer, "match" from offset 0, "hop" search from
# hit to hit as the scanners do
REGEX_CASES = {
    r"[\"'`/]": ("hop", "/", "a", "/"), r"[\"'`/{}]": ("hop", "{", "a", "}"), r"[\"'#]": ("hop", "#", "a", "'"),
    r"[\"'#/]": ("hop", "/", "a", "'"), r"[\"'/-]": ("hop", "-", "a", "'"), r"[\"\\\n]": ("hop", "\\", "a", '"'),
    r"['\\\n]": ("hop", "\\", "a", "'"), r"[`\\$]": ("hop", "$", "a", "`"), r"[/\\\n\[\]]": ("hop", "[", "a", "/"),
    r"/\*|\*/": ("hop", "/*", "/", "*/"), r"[()]": ("hop", "(", "a", ")"),
    r"\s*": ("match", " ", " ", "a"), r"(?:[ \t\f]|\\\r?\n)*": ("match", " ", "\\\n", "a"), r"[\w$\s,{}*]*": ("match", "a ", "a", "("),
    r"[\w.]+": ("match", "a", ".", "("), r"\w+": ("scan", "a", "a", " "),
    r"(^|/)(tests?|__tests__|spec)/": ("scan", "/test", "/", "/"),
    r"\.(test|spec)\.[cm]?[jt]sx?\Z|\Atest_.*\.py\Z|_test\.(go|py)\Z": ("scan", "test_", ".py", ".py"),
    r",(?=\s*[}\]])": ("hop", ",", " ", "}"),
    r"\b(import|export|require)\b": ("scan", "import ", "t", " "), r"\b(import|from)\b": ("scan", "from ", "m", " "),
    r"from[ \t]+(?:([\w.]+)[ \t]+|(\.+))import\b": ("match", "from .", ".", " import"),
    r"\bmod\s+([A-Za-z_]\w*)\s*;": ("scan", "mod ", "a", ";"), r"\bimport\b": ("scan", "import ", "t", " "),
    r"\.(get|post|put|patch|delete|head|options|all|use)\s*[(<]": ("scan", ".get", " ", "("),
    r"@[\w.]{1,200}\.(route|get|post|put|patch|delete|head|options|trace)\s*\(": ("scan", "@a.", "a.", ".get("),
    r"\bpath\s*\(": ("scan", "path", " ", "("), r"(?:path|rule|route)\s*=\s*": ("match", "path", " ", "="),
    r"methods\s*=\s*": ("match", "methods", " ", "="), r"\.route\s*\(": ("scan", ".route", " ", "("),
    r"[\w:]*\b(get|post|put|patch|delete|head|options|trace|any)\s*\(": ("match", "a::", "get", "("),
    r"\s*\.\s*(get|post|put|patch|delete|head|options|trace)\s*\(": ("match", " .", " ", "get("),
    r"\b(get|post|put|patch|delete)\b": ("scan", "get ", "t", " "),
    r"\bexport\s+(?:async\s+function|function|const)\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b":
        ("scan", "export const ", " ", "GET"),
    r"[A-Za-z0-9][A-Za-z0-9._-]*": ("match", "a", "-", " "), r"[\"']?([\w.-]+)[\"']?\s*=(?!=)": ("match", "a", "a", "="),
    r"(?:require\s+)?(github\.com/[\w.-]+/[\w.-]+)(?:/v[0-9]+)?\s+v": ("match", "github.com/a/", "a", " v"),
    r"module\s+[\"`]?([^\s\"`]+)": ("match", "module ", " ", "a"), r"gem\s*(?:\(\s*)?[\"']rails[\"']": ("match", "gem", " ", "'rails'"),
    r"flutter\s*:|sdk\s*:\s*[\"']?flutter\b": ("match", "sdk", " ", ": flutter"),
    r"(?:model|view)\s+\w+\s*\{": ("match", "model ", "a", "{"),
    r"[\w.$]{1,500}": ("match", "a", "a", " "),
    r"\bif\s*(?:\(\s*)?__name__\s*==\s*[\"']__main__[\"']": ("scan", "if ", " ", "__name__"),
    r"\bfn\s+main\s*\(": ("scan", "fn main", " ", "("), r"\bfunc\s+main\s*\(": ("scan", "func main", " ", "("),
    r"(?:([A-Za-z]{1,10})[ \t]{1,20})?(/\S{0,500})": ("match", "GET ", "/", " "),
    r"\{[^{}/*]{0,500}(\*?)\}": ("scan", "{", "a", "}"), r"/[^/\n*][^/\n]{0,200}/[dgimsuvy]{0,8}\s{0,20}\.\s{0,20}(?:test|exec)\s{0,20}\(": ("scan", "/a", "'", "/.test("),
}


class LinearTest(Base):
    BOUND = 10.0

    def timed(self, what, fn, *args):
        started = time.monotonic()
        out = fn(*args)
        self.assertLess(time.monotonic() - started, self.BOUND, what)
        return out

    def test_every_regex_is_in_the_table(self):
        seen = {p for path in OWN_SOURCES for p in TC._literal_patterns(path)}
        self.assertEqual(seen, set(REGEX_CASES))

    def test_every_regex_is_linear_as_it_is_used(self):
        for pattern, (how, prefix, filler, term) in REGEX_CASES.items():
            rx = re.compile(pattern)
            fn = {"scan": lambda t, rx=rx: sum(1 for _ in safety.finditer(rx, t)), "match": rx.match,
                  "hop": lambda t, rx=rx: sum(1 for _ in rx.finditer(t))}[how]
            for i, text in enumerate(TC.worst_cases(prefix, filler, term)):
                self.timed((pattern, i), fn, text)
        rx = re.compile(trace.DEFINITION + re.escape("a" * 400) + r"(?!\w)")
        for text in TC.worst_cases("def ", " ", "a") + TC.worst_cases("def a", "a", "!"):
            self.timed("definition", lambda t: sum(1 for _ in safety.finditer(rx, t)), text)

    SHORT = 1024 * 1024  # the readers written by hand take a few seconds at 5 MiB: a quadratic one shows here as well

    SCANS = (("js", ("`${", "'", '"', "`", "/*", "//", "= /", "= /[", ")/'", "{", "`${`", "\\'", "'\\\n", "</", "/", "a/b", "// a\n", "/**/", "a ")),
             ("python", ("'''", "'", '"\\', "#", "'''\\'''", '""""')), ("rust", ("/*", 'r#"', "'", 'r###"', '"', "#", '"#')),
             ("go", ("`", "/*", "'")), ("nested", ("/*", "/**/", '"""')), ("sql", ("--", "/*", "'")), ("php", ("#", "/*", "#[")),
             ("c", ("/*", "/", '"""')), ("hash", ("#", "'")))

    def test_the_scanners_are_linear(self):
        for family, starts in self.SCANS:
            for start in starts:
                for text in TC.worst_cases(start, "a", start)[:2]:
                    self.timed((family, start), source._scan, text[:self.SHORT], family)

    def test_the_readers_are_linear(self):
        for fn, family, starts in (
                (source.js_imports, "js", ("import ", "import{", "import(", "require('", "export a ", "import a from'x';", "import(\"")),
                (source.py_imports, "python", ("import a,", "from .", "import ", "import a as ", "from a import ", "import a\\\n,")),
                (source.go_imports, "go", ("import (", 'import "a";', 'import (\n"a"\n', "import a ")),
                (source.rust_imports, "rust", ("mod ", "mod a;")),
                (source.js_routes, "js", ("app.get('/a',", "app.get(", "app.get<", " .get('/a',", "app.get('", "router.get(`/a`,")),
                (lambda s: source.py_routes(s, "urls.py"), "python", (
                    '@a.route("/a"', NL + '@a.route("/a", methods=[', NL + '@a.route("/a", methods=["GET",', NL + '@a.get("/a")', 'path("a",',
                    NL + '@a.route("/a", methods)', "@a.a.", NL + '@a.route("/a",m(methods')),
                (source.rust_routes, "rust", ('.route("/a", get(', '.route("/a", get(x).get(y)', '.route("/a", get(x))', ".route(")),
                (lambda s: source.ruby_routes(s, "config/routes.rb"), "hash", ('get "/a"\n', "get ", "get(", "get '")),
                (source.next_exports, "js", ("export const GET;", "export ", "export async ")),
                (source.prisma_tables, "c", ("model A {\n", "model A {\n}\n", "\n", "model A {", "model ", "  \n", "@@map(")),
                (source.sql_tables, "sql", ("create table a;", "create ", "create table ", "create or replace ")),
                (source.cargo_frameworks, "hash", ("[", "a=\n", "[a.dependencies]\n")),
                (lambda s: source.python_frameworks("pyproject.toml", s), "hash", ("[", "'a'", "a=\n", "'a'\n"))):
            for start in starts:
                for text in TC.worst_cases(start, "a", start)[:1] + TC.worst_cases(start, " ", start)[1:2]:
                    self.timed((start, family), lambda t: list(fn(source._scan(t, family))), text[:self.SHORT])

    def test_the_time_limit_holds_on_one_hostile_file(self):
        started = time.monotonic()
        self.lane({"a.js": "\n".join(f"process.env.K{i}" for i in range(250000))}, time_limit=1)
        self.assertEqual(self.cov["stoppedBy"], "time-limit")
        self.assertLess(time.monotonic() - started, self.BOUND)
        started = time.monotonic()
        name = "a ba b" * 800000
        self.lane({"a.js": "x", "s.prisma": f'model A {{\n  @@map("{name}")\n}}', "b.js": name}, time_limit=1)
        self.assertLess(time.monotonic() - started, self.BOUND)

    def test_the_time_limit_holds_for_an_expression_over_millions_of_lines(self):
        gap = "\n" * (5 * self.SHORT - 400)
        names = ",".join(f"'{'m' * i}'" for i in range(1, 17))
        for name, text, key in (("a.js", "app.get(" + gap + "'/x',h)", "GET /x"), ("a.rs", ".route(" + gap + '"/x",get(a))', "GET /x"),
                                ("a.sql", "create" + gap + "table users (a int)", "users"), ("a.py", "@app.route('/x', methods=[" + gap + names + "])", "M /x")):
            shutil.rmtree(self.repo)
            looks, real = [], evidence.names_folder
            with mock.patch.object(evidence, "names_folder", lambda *a, looks=looks: looks.append(1) or real(*a)), \
                    mock.patch.object(safety.Prepared, "__init__", side_effect=AssertionError("a table of all lines")):
                started = time.monotonic()
                self.lane({name: text}, time_limit=5)
                self.assertLess(time.monotonic() - started, self.BOUND, name)
            self.assertLess(len(looks), 500, name)              # no line of the gap is judged, or kept in memory
            if self.cov["stoppedBy"] is None:
                self.assertIsNone(next(r for r in self.recs if r["key"] == key)["source"]["excerpt"])

    def test_every_line_of_an_expression_looks_at_the_time(self):
        budget = safety.Budget()
        em = engine.Emitter(SID, ".", budget, "tool:source@0")
        study = source._Study(types.SimpleNamespace(path=self.repo, folders=()), em, {"projectRoot": self.root})
        text = "app.get(" + "\n" * 60 + "'/x', h)"
        f, looks = source._File(study, "a.js", "a.js", text, 0, None), []
        budget.check_time = lambda: looks.append(1)
        f.excerpt([(0, len(text))])
        self.assertGreaterEqual(len(looks), 61)
        for ending, want in ((False, 1), (True, 0)):        # the check of one text looks as well, but not after a stop
            looks.clear()
            study.ending = ending
            study.local(f"x{ending}", "names")
            self.assertEqual(len(looks), want)

    def test_a_stop_stores_what_is_held_back_and_soon(self):
        key = FT.SECRETS["aws-key"]
        for names in (1000, 260000):                # every name on a line with a key: none has an excerpt
            text = f"var k='{key}';" + "".join(f"app.get('/r{i}',h);" for i in range(1000)) + "".join(f"process.env.X{i};" for i in range(names))
            now, ended, real = [0], [], source._File.flush

            def flush(f, now=now, ended=ended, real=real):
                now[0] = 1e9                        # the time is up before what is held back is stored
                ended.append((time.monotonic(), len(f.held)))
                real(f)
                ended.append((time.monotonic(), 0))
            with mock.patch.object(source._File, "flush", flush):
                self.lane({"a.js": text}, clock=lambda now=now: now[0])
            self.assertLess(ended[1][0] - ended[0][0], 2, names)     # a tenth of a second on an idle machine
            self.assertEqual(ended[0][1], min(names + 1000, source.HELD_MAX))
            self.assertEqual(len(self.keys("source.route")), 1000)
            self.assertEqual(len(self.keys("source.env")), min(names, 2000))
            self.assertEqual(len(self.graph["routes"]["a.js"]), 1000)
            self.note(f"{1000 + min(names, 2000)} excerpts were left out: the line holds a credential-like string")

    def test_cleaning_is_linear(self):
        for part in ("data:", "/data:", "!", "a!", "a/", "a@", "a:b@", "/a:b@", "/x@", "://", "a://b/", "a:b@c://", "&", "&a=", ";a=b", "?", "#", "a.b" + "@" + "c.de/"):
            for end in ("", ",", "@localhost", "=x"):
                self.timed(part + end, lambda: source._clean(part * (self.SHORT // len(part)) + end))  # noqa: B023

    def test_excerpts_of_one_long_line_are_linear(self):
        key = FT.SECRETS["aws-key"]
        for name, text in (("strings", "process.env.K%d;'a';"), ("code", "process.env.K%d;bbbbbbb;"), ("comments", f"process.env.K%d;/* {key} */"),
                           ("secrets", f"process.env.K%d;{key};")):
            whole = "".join(text % i for i in range(6000)) + "'" + "c" * 99 + "';" + f"/*{key}*/" * 2000 + "'" + "c" * self.SHORT + "'"
            em = engine.Emitter(SID, ".", safety.Budget(), "tool:source@0")
            f = source._File(source._Study(types.SimpleNamespace(path=self.repo, folders=()), em, {"projectRoot": self.root}), "a.js", "a.js", whole, 0, None)
            looks, real = [], evidence.names_folder

            class Text(str):
                def find(self, *a):
                    looks.append(a)
                    return str.find(self, *a)

                def __getitem__(self, k):
                    looks.append(k)
                    return str.__getitem__(self, k)
            f.src.line_start(0)
            f.spans()
            f.text = Text(whole)
            with mock.patch.object(evidence, "names_folder", lambda text, forms: looks.append(len(text)) or real(text, forms)):
                for n in range(9):
                    f.excerpt([(whole.index(f"K599{n}"), whole.index(f"K599{n}") + 5)])
            self.assertEqual(len(looks), 3, name)      # the line is found, taken and judged once
            f.text, f.verdicts = whole, {}
            self.timed(name, f.env)
            self.assertEqual((em.coverage["notes"], len(f.seen)), ([], 6000))

    def test_hostile_manifests(self):
        for text in ("," * 5000000, "{" + ",\n" * 2000000, "/*" * 2000000, '"' * 5000000):
            with self.assertRaises(ValueError):
                self.timed(text[:3], source._json, text, True)

    def test_many_tables_and_aliases_stay_inside_the_time_limit(self):
        sql = "".join(f"create table t{i} (a int);\n" for i in range(3000))
        words = " ".join(f"from t{i}" for i in range(3000))
        self.lane({"a.sql": sql, "a.js": words, "tsconfig.json": json.dumps(
            {"compilerOptions": {"paths": {f"{i}/*": ["*"] for i in range(3000)}}}),
            "b.ts": "".join(f"import 'x{i}';" for i in range(20000))}, time_limit=60)
        self.assertLess(self.cov["bytesRead"], 5000000)
        self.assertIsNotNone(self.graph)


if __name__ == "__main__":
    unittest.main()
