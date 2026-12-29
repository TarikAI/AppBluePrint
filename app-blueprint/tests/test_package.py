"""W0-A1 (contract 1.5 to 1.7): the package split, the launcher, the copied layout, init --refresh-tool and doctor.

The W0 rule is checked here: STRUCTURE.md and ROSTER.md for the v1 example match the goldens 1.3.0 produced
(tests/data/v1/views.json), and for every plan of the fuzz corpus the current tool and the frozen 1.3.0 file give
the same views, validate errors and warnings, and load-time exits.
"""
import ast
import contextlib
import copy
import errno
import hashlib
import importlib.util
import io
import json
import marshal
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import support as S

bp = S.load_launcher("blueprint_package_test")
frozen = S.load_frozen()
goldens = S.load_module(S.DATA_V1 / "make_goldens.py", "bp_make_goldens")

# Contract 1.2, for every module of the 1.1 tree, built or not yet: a module may import only modules of a lower rank;
# same-rank modules may not import each other (views/* excepted). study/* modules are ranked one by one;
# study.adopt is above study.synth because `study adopt` runs the checks of `study check` (6.13).
IMPORT_RANK = {
    "version": 0, "core": 1, "globs": 2, "learn": 3, "study": 4, "study.safety": 5, "study.keys": 5,
    "study.jsscan": 6, "study.asar": 6, "study.axml": 6, "study.aabproto": 6, "study.dex": 6,
    "migrate": 7, "plan": 8, "rules": 9, "data": 9, "status": 10, "verify": 11, "evidence": 12, "unknowns": 13,
    "features": 14, "records": 15, "roadmap": 16, "signals": 17, "study.engine": 18,
    "study.source": 19, "study.trace": 19, "study.web": 19, "study.desktop": 19, "study.mobile": 19,
    "study.datafiles": 19, "study.compare": 19, "study.capture": 19, "study.importers": 19,
    "study.synth": 20, "study.adopt": 20.5, "registry": 21, "validate": 22, "views": 23, "export": 24, "install": 24,
    "commands": 25, "cli": 26, "api": 27}
# domain and lane modules: commands/* import them inside their handlers, never at module top (1.2)
DOMAIN = {"rules", "data", "status", "verify", "evidence", "unknowns", "features", "records", "roadmap", "signals",
          "study"}
VERSION_LINE = re.compile(r'^TOOL_VERSION = "([^"]+)"', re.M)


def frozen_names():
    """Every top-level function, class, assignment and import binding of the frozen 1.3.0 file."""
    names = []
    for node in ast.parse(S.FROZEN.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            names += [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names += [(a.asname or a.name).split(".")[0] for a in node.names]
    return names


def module_rank(modname):
    parts = modname.split(".")
    assert parts[0] == "bp", modname
    if len(parts) == 1:
        return -1
    key = ".".join(parts[1:3]) if parts[1] == "study" and len(parts) > 2 else parts[1]
    if key not in IMPORT_RANK:
        raise AssertionError(f"bp.{key} is not in the import order of contract 1.2 (IMPORT_RANK in test_package.py). "
                             "A module the contract's tree does not name: ask the orchestrator; do not add it here "
                             "yourself.")
    return IMPORT_RANK[key]


def imported_module(scripts, package, name):
    """What `from <package> import <name>` is ranked as: the module <package>.<name> when it has a rank of its own or
    is there as a file, so that a module without a rank is refused in this form too."""
    full = f"{package}.{name}"
    place = scripts.joinpath(*full.split("."))
    is_module = full[len("bp."):] in IMPORT_RANK or place.with_suffix(".py").is_file() or place.is_dir()
    return full if package == "bp" or is_module else package


def import_problems(scripts):
    """Every import under scripts/bp that breaks the order of contract 1.2, as "<module> imports <module>"."""
    problems = []
    for path in sorted((scripts / "bp").rglob("*.py")):
        rel = path.relative_to(scripts).with_suffix("")
        me = ".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        top = set(tree.body)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level:  # from . import x: one dot is the folder of this file
                    module = ".".join([*rel.parts[:len(rel.parts) - node.level], *filter(None, [module])])
                if module.split(".")[0] != "bp":
                    continue
                targets = sorted({imported_module(scripts, module, a.name) for a in node.names})
            elif isinstance(node, ast.Import):
                targets = [a.name for a in node.names if a.name.split(".")[0] == "bp"]
            else:
                continue
            for t in targets:
                same_views = t.startswith("bp.views.") and me.startswith("bp.views.")
                if module_rank(t) >= module_rank(me) and not same_views:
                    problems.append(f"{me} imports {t}")
                if me.startswith("bp.commands.") and t.split(".")[1] in DOMAIN and node in top:
                    problems.append(f"{me} imports domain module {t} at module top")
    return problems


class NamesAndVersionTest(unittest.TestCase):
    def test_every_1x_name(self):
        names = frozen_names()
        self.assertGreater(len(names), 140)
        missing = [n for n in names if not hasattr(bp, n)]
        self.assertEqual(missing, [], "1.3.0 names missing from the launcher module")
        self.assertEqual(sorted(set(bp.__all__)), sorted(set(names)))

    def test_1x_constants_unchanged(self):
        # W0-A2 changes three, as the contract says: SCHEMA_VERSION and SKELETON become version 2 (1.5 row e, 2.1) and
        # VALIDATION_CODES gains the 2.0 codes in front of the 1.x list (7.4); checked below instead.
        skip = {"TOOL_VERSION", "HERE", "_RX_CACHE", "SCHEMA_VERSION", "SKELETON", "VALIDATION_CODES"}
        for n in frozen_names():
            old = getattr(frozen, n)
            if n in skip or callable(old) or isinstance(old, types.ModuleType):
                continue
            with self.subTest(name=n):
                self.assertEqual(getattr(bp, n), old)
        self.assertEqual(bp.HERE, S.SCRIPTS)
        self.assertIs(bp.subprocess, __import__("subprocess"))
        self.assertEqual(bp.SCHEMA_VERSION, 2)
        new = ("milestones", "features", "tasks", "unknowns")
        self.assertEqual(bp.SKELETON, dict(frozen.SKELETON, version=2, **{k: [] for k in new}))
        self.assertEqual(list(bp.SKELETON)[-4:], list(new))
        n_old = len(frozen.VALIDATION_CODES)
        self.assertEqual(bp.VALIDATION_CODES[-n_old:], frozen.VALIDATION_CODES)

    def test_version_lines_match(self):
        launcher = VERSION_LINE.search(S.LAUNCHER.read_text(encoding="utf-8")).group(1)
        package = VERSION_LINE.search((S.PACKAGE / "version.py").read_text(encoding="utf-8")).group(1)
        self.assertEqual(launcher, package)
        self.assertEqual(bp.TOOL_VERSION, package)
        # not pinned to a release line (the orchestrator raises it, 2.0.0 included): any version that reads schema 2
        def nums(v):
            return tuple(int(x) for x in v.split(".")[:3])
        from bp import version
        self.assertGreaterEqual(nums(package), nums(version.MIN_SCHEMA2_TOOL))

    def test_import_order(self):
        """A module imports only modules above it (1.2); commands import domain modules inside handlers only."""
        self.assertEqual(import_problems(S.SCRIPTS), [])

    def test_import_rank_covers_the_contract_tree(self):
        """Every module of contract 1.1 has a rank (modules not built yet included); an unknown one is refused."""
        for name in ("unknowns", "features", "records", "roadmap", "evidence", "signals", "study", "study.engine",
                     "study.mobile", "study.adopt", "views.roadmap_md", "commands.migrate", "commands.study"):
            module_rank("bp." + name)
        self.assertLess(module_rank("bp.study.safety"), module_rank("bp.migrate"))
        self.assertLess(module_rank("bp.features"), module_rank("bp.records"))
        self.assertLess(module_rank("bp.study.engine"), module_rank("bp.study.source"))
        with self.assertRaisesRegex(AssertionError, "ask the orchestrator"):
            module_rank("bp.not_in_the_contract")

    def test_study_adopt_may_import_study_synth(self):
        """Contract 6.13: adopt runs synth's checks; synth never imports adopt, and registry stays above both."""
        def problems(module, line):
            with tempfile.TemporaryDirectory(prefix="bp-rank-") as tmp:
                path = Path(tmp).joinpath(*module.split(".")).with_suffix(".py")
                path.parent.mkdir(parents=True)
                path.write_text(f"def run():\n    {line}\n", encoding="utf-8")
                return import_problems(Path(tmp))

        adopt, synth = "bp.study.adopt", "bp.study.synth"
        for form in ("import {}", "from {} import check"):
            with self.subTest(form=form):
                self.assertEqual(problems(adopt, form.format(synth)), [])
                self.assertEqual(problems(synth, form.format(adopt)), [f"{synth} imports {adopt}"])
                self.assertEqual(problems("bp.registry", form.format(adopt)), [])
                self.assertEqual(problems(adopt, form.format("bp.registry")), [f"{adopt} imports bp.registry"])
        # `from bp.study import <module>` counts as that module; any other name counts as bp.study
        self.assertEqual(problems(adopt, "from bp.study import synth"), [])
        self.assertEqual(problems(synth, "from bp.study import adopt"), [f"{synth} imports {adopt}"])
        self.assertEqual(problems(synth, "from bp.study import safety, adopt"), [f"{synth} imports {adopt}"])
        self.assertEqual(problems(synth, "from bp.study import NOT_A_MODULE"), [])
        # a module the table does not name is refused in this form too; relative imports count like the others
        def with_new(line):
            with tempfile.TemporaryDirectory(prefix="bp-rank-") as tmp:
                study = Path(tmp) / "bp" / "study"
                study.mkdir(parents=True)
                (study / "newlane.py").write_text("", encoding="utf-8")
                (study / "newpart").mkdir()
                (study / "newpart" / "__init__.py").write_text("", encoding="utf-8")
                (study / "synth.py").write_text(line + "\n", encoding="utf-8")
                return import_problems(Path(tmp))
        for line in ("from bp.study import newlane", "from bp.study import safety, newlane as n", "from . import newlane",
                     "import bp.study.newlane", "from bp.study.newlane import x", "from bp.study import newpart"):
            with self.subTest(line=line), self.assertRaisesRegex(AssertionError, "bp.study.newlane|bp.study.newpart"):
                with_new(line)
        self.assertEqual(with_new("from bp.study import newer"), [])
        self.assertEqual(problems(synth, "from . import adopt"), [f"{synth} imports {adopt}"])
        self.assertEqual(problems(synth, "from .adopt import check"), [f"{synth} imports {adopt}"])
        self.assertEqual(problems(synth, "from .. import registry"), [f"{synth} imports bp.registry"])
        self.assertEqual(problems(synth, "from ..study.adopt import check"), [f"{synth} imports {adopt}"])
        self.assertEqual(problems("bp.rules", "from . import data"), ["bp.rules imports bp.data"])
        self.assertEqual(problems("bp.study.__init__", "from . import adopt"), [f"bp.study imports {adopt}"])
        self.assertEqual(problems(adopt, "from . import synth"), [])
        # modules of the same rank may not import each other
        self.assertEqual(problems("bp.rules", "import bp.data"), ["bp.rules imports bp.data"])


class GoldenViewsTest(unittest.TestCase):
    """W0 rule: byte-identical STRUCTURE.md and ROSTER.md."""

    def test_v1_example_views_match_1_3_0(self):
        want = json.loads((S.DATA_V1 / "views.json").read_text(encoding="utf-8"))
        got = goldens.example_cases(bp)
        self.assertEqual(sorted(got), sorted(want))
        # 1.5 row h: from 2.0 on proofs hash text with normalised line endings, so the 1.3.0 proofs of the CRLF files
        # in examples/snag-desk go stale once. Those files are no longer verified ...
        self.assertNotEqual(got["snag-desk"]["STRUCTURE.md"], want["snag-desk"]["STRUCTURE.md"])
        # ... and once verify has run again (the same proofs, hashed as 2.0 hashes them) the views are 1.3.0's again.
        got["snag-desk"] = self.snag_desk_with_renewed_proofs()
        for case in want:
            for name in ("STRUCTURE.md", "ROSTER.md"):
                with self.subTest(case=case, view=name):
                    self.assertEqual(got[case][name].encode("utf-8"), want[case][name].encode("utf-8"))

    def snag_desk_with_renewed_proofs(self):
        inp = json.loads(goldens.SNAG_DESK.read_text(encoding="utf-8"))
        state = json.loads(inp["state"])
        renewed = 0
        for path, rec in state["files"].items():
            ver, text = rec.get("verified") or {}, inp["files"].get(path)
            if ver.get("sha") and text is not None and "\r" in text:
                ver["sha"] = hashlib.sha1(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()
                renewed += 1
        self.assertGreater(renewed, 0)
        root = Path(tempfile.mkdtemp(prefix="bp-golden-renewed-"))
        self.addCleanup(shutil.rmtree, root, True)
        (root / ".blueprint").mkdir()
        goldens.write_tree(root, inp["files"])
        (root / ".blueprint" / "blueprint.json").write_text(inp["blueprint"], encoding="utf-8")
        (root / ".blueprint" / "state.json").write_text(json.dumps(state), encoding="utf-8")
        with mock.patch.object(bp.subprocess, "run", side_effect=OSError("no git in the golden test")):
            s, r = goldens.render(bp, root, scan=False)
        return {"STRUCTURE.md": s, "ROSTER.md": r}

    def test_fuzz_corpus_matches_1_3_0(self):
        tf = goldens.fuzz_corpus()
        base = json.loads(S.EXAMPLE.read_text(encoding="utf-8"))
        root = Path(tempfile.mkdtemp(prefix="bp-fuzz-golden-"))
        self.addCleanup(shutil.rmtree, root, True)
        (root / ".blueprint").mkdir()
        goldens.write_tree(root, {f["path"]: tf.MIGRATION if f["path"].endswith(".sql") else tf.MAIN_RS
                                  for f in base["files"]})
        goldens.write_tree(root, {"extra/loose.txt": "x\n"})

        def outcome(tool):
            err = io.StringIO()
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    plan = tool.load_plan(root)
                    errors, warnings = tool.validate_plan(plan)
                    if tool is bp:  # 1.5 row d: the schema-v1 warning is new in 2.0
                        warnings = [w for w in warnings if not w.startswith("blueprint.json is schema version 1")]
                    state = tool.load_state(root)
                    if plan["stores"] or plan["resources"]:
                        state["data"] = tool.scan_data(root, plan, state, tool.repo_files(root, plan))
                    comp = tool.compute(root, plan, state)
                    return ("ok", (errors, warnings), tool.render_structure(plan, state, comp),
                            tool.render_roster(plan, state, comp))
            except SystemExit as e:  # a load error already on stderr is not counted twice (getattr: 1.3.0 die())
                return ("exit", e.code, err.getvalue() + ("" if getattr(e, "printed", True) else e.message))

        # 1.5 row k: the top-level version is checked at load from 2.0 on (1.3.0 reported it only in validate)
        version_errors = ("blueprint.json: version is required", "blueprint.json: version must be a whole number",
                          "blueprint.json is schema version")
        count, differ = 0, []
        with mock.patch.object(bp.subprocess, "run", side_effect=OSError("no git in the fuzz golden test")):
            for path in tf.mutation_paths(base):
                for value, delete in [(v, False) for v in tf.VALUES] + [(None, True)]:
                    plan = copy.deepcopy(base)
                    try:
                        tf.apply(plan, path, value, delete)
                    except (KeyError, IndexError):
                        continue
                    count += 1
                    (root / ".blueprint" / "blueprint.json").write_text(json.dumps(plan), encoding="utf-8")
                    label = f"{'/'.join(map(str, path))} = " + ("<deleted>" if delete else json.dumps(value))
                    got = outcome(bp)
                    if path == ("version",):
                        if not (got[:2] == ("exit", 1) and any(v in got[2] for v in version_errors)):
                            differ.append(label + " (row k: expected a load error)")
                    elif got != outcome(frozen):
                        differ.append(label)
        self.assertGreater(count, 1500)
        self.assertEqual(differ, [], f"{len(differ)} of {count} fuzz plans differ from 1.3.0")


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.saved_modules = {k: v for k, v in sys.modules.items() if k == "bp" or k.startswith("bp.")}
        self.saved_path = list(sys.path)
        self.tmp = Path(tempfile.mkdtemp(prefix="bp-foreign-"))
        (self.tmp / "bp").mkdir()
        (self.tmp / "bp" / "__init__.py").write_text("FOREIGN = True\n", encoding="utf-8")

    def tearDown(self):
        for k in [k for k in sys.modules if k == "bp" or k.startswith("bp.")]:
            del sys.modules[k]
        sys.modules.update(self.saved_modules)
        sys.path[:] = self.saved_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assert_real_bp(self, mod):
        self.assertTrue(hasattr(mod, "validate_plan"))
        self.assertFalse(hasattr(sys.modules["bp"], "FOREIGN"))
        self.assertEqual(Path(sys.modules["bp"].__file__).resolve().parent, S.PACKAGE.resolve())

    def test_foreign_bp_in_sys_modules_is_replaced(self):
        for k in [k for k in sys.modules if k == "bp" or k.startswith("bp.")]:
            del sys.modules[k]
        sys.modules["bp"] = S.load_module(self.tmp / "bp" / "__init__.py", "bp")
        self.assert_real_bp(S.load_launcher("blueprint_foreign_modules"))

    def test_foreign_bp_first_on_path_never_wins(self):
        for k in [k for k in sys.modules if k == "bp" or k.startswith("bp.")]:
            del sys.modules[k]
        sys.path.insert(0, str(self.tmp))
        self.assert_real_bp(S.load_launcher("blueprint_foreign_path"))
        self.assertEqual(Path(sys.path[0]).resolve(), S.SCRIPTS.resolve())

    def test_import_error_propagates_when_imported(self):
        """Loaded as a module (not run), a broken package raises instead of exiting."""
        for k in [k for k in sys.modules if k == "bp" or k.startswith("bp.")]:
            del sys.modules[k]
        broken = self.tmp / "scripts"
        shutil.copytree(S.SCRIPTS, broken, ignore=shutil.ignore_patterns("__pycache__"))
        (broken / "bp" / "cli.py").unlink()
        with self.assertRaises(ImportError):
            S.load_module(broken / "blueprint.py", "blueprint_broken")


def make_writable(folder):
    for p in Path(folder).rglob("*"):
        try:
            os.chmod(p, os.stat(p).st_mode | stat.S_IWRITE)
        except OSError:
            pass


def make_read_only(path):
    os.chmod(path, stat.S_IREAD | (os.stat(path).st_mode & 0o555))


def exact(path):
    """The path that means exactly this name: Windows drops a dot or a space at the end of every other form."""
    return "\\\\?\\" + str(path) if os.name == "nt" else str(path)


class CopyTestBase(unittest.TestCase):
    """Projects in a folder whose name has a space."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="bp pkg "))
        self.root = self.base / "my project"
        self.root.mkdir()
        self.elsewhere = self.base / "else where"
        self.elsewhere.mkdir()
        self.bin = self.root / ".blueprint" / "bin"
        self.copy = self.bin / "blueprint.py"
        home = self.base / "empty home"  # doctor must not see the skills installed on this machine
        home.mkdir()
        self.env = S.tool_env(HOME=str(home), USERPROFILE=str(home))

    def tearDown(self):
        make_writable(self.base)
        shutil.rmtree(exact(self.base), ignore_errors=True)

    def init_package_copy(self):
        r = S.run_script(S.LAUNCHER, ["init", "--name", "Pkg", "--root", self.root], self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.write_example_plan()

    def init_single_file_copy(self):
        r = S.run_script(S.FROZEN, ["init", "--name", "Old", "--root", self.root], self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.bin / "VERSION").read_text(encoding="utf-8"), "1.3.0\n")
        self.assertFalse((self.bin / "bp").exists())
        self.write_example_plan()

    def write_example_plan(self):
        plan = json.loads(S.EXAMPLE.read_text(encoding="utf-8"))
        (self.root / ".blueprint" / "blueprint.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")

    def age_package_copy(self, old="1.8.9"):
        """Make the package copy look like an older consistent 1.9-line copy."""
        for f in (self.copy, self.bin / "bp" / "version.py"):
            f.write_text(VERSION_LINE.sub(f'TOOL_VERSION = "{old}"', f.read_text(encoding="utf-8")), encoding="utf-8")
        (self.bin / "VERSION").write_text(old + "\n", encoding="utf-8")
        man = self.bin / "MANIFEST"  # an older copy's manifest names its own version
        if man.exists():
            lines = man.read_text(encoding="utf-8").splitlines()
            man.write_text("\n".join(["# app-blueprint tool " + old] + lines[1:]) + "\n", encoding="utf-8")

    def copy_run(self, *args, stdin=None):
        return S.run_script(self.copy, list(args), self.elsewhere, stdin=stdin, env=self.env)

    def hook_pre(self, rel):
        payload = json.dumps({"cwd": str(self.root), "tool_input": {"file_path": str(self.root / rel)}})
        return self.copy_run("hook", "pre", stdin=payload)

    def assert_guards_work(self):
        for args, code in ((("guard", "Cargo.toml"), 0), (("guard", "scratch/new.py"), 2)):
            r = self.copy_run(*args)
            self.assertEqual(r.returncode, code, f"{args}: {r.stdout}{r.stderr}")
        self.assertEqual(self.hook_pre("Cargo.toml").returncode, 0)
        r = self.hook_pre("scratch/new.py")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("not in the blueprint", r.stderr)

    def assert_fails_closed(self):
        for r in (self.copy_run("guard", "Cargo.toml"), self.hook_pre("Cargo.toml")):
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("is incomplete", r.stderr)
        r = self.copy_run("validate")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is incomplete", r.stderr)
        self.assertIn("init --refresh-tool", r.stderr)

    def assert_fails_to_load(self, rel, error):
        """W0-A2 review N6: a module that exists but fails to import fails closed with its name, as an incident."""
        for r in (self.copy_run("guard", "Cargo.toml"), self.hook_pre("Cargo.toml")):
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(f"failed to load {rel} ({error}", r.stderr)
            self.assertNotIn("is incomplete", r.stderr)
        r = self.copy_run("validate")
        self.assertEqual(r.returncode, 70, r.stdout + r.stderr)
        self.assertIn(f"failed to load {rel}", r.stderr)

    def assert_no_pycache(self):
        self.assertEqual([str(p) for p in self.bin.rglob("__pycache__")], [])

    def run_refresh(self):
        return S.run_script(S.LAUNCHER, ["init", "--refresh-tool", "--root", self.root], self.elsewhere, env=self.env)

    def refresh(self):
        r = self.run_refresh()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def copy_tool_in_process(self, stop):
        from bp import install
        with contextlib.redirect_stdout(io.StringIO()):
            install.copy_tool(self.root, _stop_after=stop)


class CopiedToolTest(CopyTestBase):
    def test_copy_layout_and_tool_files(self):
        self.init_package_copy()
        from bp import install
        self.assertIn(S.LAUNCHER, install.TOOL_FILES)
        self.assertTrue(all("__pycache__" not in p.parts for p in install.TOOL_FILES))
        pkg = sorted(p.relative_to(S.PACKAGE).as_posix() for p in S.PACKAGE.rglob("*.py") if "__pycache__" not in p.parts)
        self.assertEqual(sorted(p.relative_to(self.bin / "bp").as_posix() for p in (self.bin / "bp").rglob("*.py")), pkg)
        for name in ("blueprint.py", "map.template.html", "mindmap.js"):
            self.assertTrue((self.bin / name).is_file(), name)
            self.assertIn(name, [p.name for p in install.TOOL_FILES])
        self.assertEqual((self.bin / "VERSION").read_text(encoding="utf-8"), bp.TOOL_VERSION + "\n")
        self.assertEqual(self.copy.read_bytes(), S.LAUNCHER.read_bytes())
        self.assertFalse((self.bin / "bp.new").exists() or (self.bin / "bp.old").exists())

    def test_copy_runs_from_any_folder_and_writes_no_pycache(self):
        self.init_package_copy()
        r = self.copy_run("validate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK: 12 files", r.stdout)
        r = S.run_script(self.copy, ["status"], self.root)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = S.run_script(Path(".blueprint") / "bin" / "blueprint.py", ["sync", "--quiet"], self.root)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.root / ".blueprint" / "map.html").is_file())
        self.assert_guards_work()
        self.assert_no_pycache()

    def test_refresh_from_inside_the_copy_says_so(self):
        self.init_package_copy()
        before = {p: p.stat().st_mtime_ns for p in self.bin.rglob("*") if p.is_file()}
        r = S.run_script(self.copy, ["init", "--refresh-tool"], self.root, env=self.env)  # init's root is the cwd
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"This is already the project's copy (tool {bp.TOOL_VERSION}). Run the skill's script to refresh "
                      "it: python <skill>/scripts/blueprint.py init --refresh-tool", r.stdout)
        self.assertNotIn("Refreshed", r.stdout)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.bin.rglob("*") if p.is_file()})

    def test_refresh_of_a_package_copy(self):
        self.init_package_copy()
        self.age_package_copy()
        r = self.refresh()
        self.assertIn(f"Refreshed .blueprint/bin to tool {bp.TOOL_VERSION}.", r.stdout)
        self.assertEqual("migrate" in r.stdout + r.stderr, (S.PACKAGE / "commands" / "migrate.py").is_file())  # the hint, once built (1.5 row d)
        self.assertEqual((self.bin / "VERSION").read_text(encoding="utf-8"), bp.TOOL_VERSION + "\n")
        self.assert_guards_work()

    def test_upgrade_from_a_single_file_copy(self):
        self.init_single_file_copy()
        self.assert_guards_work()
        r = self.refresh()
        self.assertIn(f"Upgraded .blueprint/bin from the single-file tool 1.3.0 to the package tool {bp.TOOL_VERSION}.",
                      r.stdout)
        self.assertEqual("migrate" in r.stdout + r.stderr, (S.PACKAGE / "commands" / "migrate.py").is_file())  # the hint, once built (1.5 row d)
        self.assertTrue((self.bin / "bp" / "version.py").is_file())
        self.assertEqual(self.copy.read_bytes(), S.LAUNCHER.read_bytes())
        self.assert_guards_work()
        r = self.copy_run("doctor", "--strict")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"this project's tool copy: {bp.TOOL_VERSION} (package)", r.stdout)
        self.assert_no_pycache()

    def test_incomplete_copy_fails_closed(self):
        self.init_package_copy()
        (self.bin / "bp" / "cli.py").unlink()  # missing module: ImportError
        self.assert_fails_closed()
        self.refresh()
        (self.bin / "bp" / "views" / "roster.py").write_text("def render_roster(:\n", encoding="utf-8")  # SyntaxError
        self.assert_fails_closed()  # roster.py is imported by bp/api.py, so the launcher reports it (W0-A1's message)
        shutil.rmtree(self.bin / "bp")  # no package at all
        self.assert_fails_closed()
        self.refresh()
        self.assert_guards_work()


class InterruptedRefreshTest(CopyTestBase):
    """Contract 1.7: stop the copy after each step, check guard and hook pre, then a normal refresh must succeed."""

    def check(self, start, stop, expect):
        start()
        self.copy_tool_in_process(stop)
        if expect == "works":
            self.assert_guards_work()
            r = self.copy_run("validate")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        else:
            self.assert_fails_closed()
        if stop in (4, "manifest"):  # before step 5: complete, but VERSION still names the old copy
            r = self.copy_run("doctor", "--strict")
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("Out of date", r.stdout)
        self.refresh()
        self.assertFalse((self.bin / "bp.new").exists() or (self.bin / "bp.old").exists())
        self.assertEqual((self.bin / "VERSION").read_text(encoding="utf-8"), bp.TOOL_VERSION + "\n")
        self.assert_guards_work()
        r = self.copy_run("doctor", "--strict")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_no_pycache()

    def from_1x(self):
        self.init_single_file_copy()

    def from_19(self):
        self.init_package_copy()
        self.age_package_copy()

    def test_from_1x_stopped_while_building_the_package(self):
        self.check(self.from_1x, "2-partial", "works")

    def test_from_1x_stopped_after_step_2(self):
        self.check(self.from_1x, 2, "works")  # the old single file ignores bp/

    def test_from_1x_stopped_after_step_3(self):
        self.check(self.from_1x, 3, "works")

    def test_from_1x_stopped_after_step_4(self):
        self.check(self.from_1x, 4, "works")

    def test_from_19_stopped_while_building_the_package(self):
        self.check(self.from_19, "2-partial", "works")

    def test_from_19_stopped_after_step_2(self):
        self.check(self.from_19, 2, "fails closed")  # old launcher, new bp/: version mismatch

    def test_from_19_stopped_after_step_3(self):
        self.check(self.from_19, 3, "works")

    def test_from_19_stopped_after_step_4(self):
        self.check(self.from_19, 4, "works")  # before MANIFEST: the old one names the old version, so it is not used

    def test_from_19_stopped_after_the_manifest(self):
        self.check(self.from_19, "manifest", "works")

    def test_from_1x_stopped_after_the_manifest(self):
        self.check(self.from_1x, "manifest", "works")


class ManifestTest(CopyTestBase):
    """W0-A2, decision 1 (option D): .blueprint/bin/MANIFEST lists every copied file; the start-up check enforces it.

    The rule: MANIFEST is enforced when its version line is the running TOOL_VERSION. Otherwise, if VERSION says the
    running TOOL_VERSION (the copy was completed by this version, which writes MANIFEST before VERSION), the copy is
    incomplete. Otherwise (the skill folder, a 1.9.0 copy, a refresh stopped before the MANIFEST step) every module
    present on disk is imported and nothing more is required."""

    def manifest(self):
        lines = (self.bin / "MANIFEST").read_text(encoding="utf-8").splitlines()
        return lines[0], lines[1:]

    def test_manifest_lists_every_copied_file(self):
        self.init_package_copy()
        head, files = self.manifest()
        self.assertEqual(head, "# app-blueprint tool " + bp.TOOL_VERSION)
        on_disk = sorted(p.relative_to(self.bin).as_posix() for p in self.bin.rglob("*")
                         if p.is_file() and p.name not in ("VERSION", "MANIFEST"))
        self.assertEqual(files, on_disk)
        self.assertEqual(files, sorted(files))
        self.assertIn("blueprint.py", files)
        self.assertIn("bp/registry.py", files)
        self.assertIn("map.template.html", files)
        self.assertNotIn(b"\r", (self.bin / "MANIFEST").read_bytes())

    def test_missing_or_older_manifest_after_version_is_incomplete(self):
        self.init_package_copy()
        good = (self.bin / "MANIFEST").read_bytes()
        (self.bin / "MANIFEST").unlink()
        self.assert_fails_closed()
        head, files = good.decode("utf-8").splitlines()[0], good.decode("utf-8").splitlines()[1:]
        (self.bin / "MANIFEST").write_text("\n".join(["# app-blueprint tool 1.8.9"] + files) + "\n", encoding="utf-8")
        self.assert_fails_closed()
        (self.bin / "MANIFEST").write_bytes(good)
        self.assert_guards_work()

    def test_a_stale_manifest_mid_refresh_never_breaks_a_complete_package(self):
        """Refresh stopped before the MANIFEST step: VERSION and MANIFEST are the old tool's, and the old manifest
        lists a module the new package no longer has. The new launcher and package work."""
        self.init_package_copy()
        lines = (self.bin / "MANIFEST").read_text(encoding="utf-8").splitlines()
        (self.bin / "MANIFEST").write_text("\n".join(["# app-blueprint tool 1.8.9"] + sorted(lines[1:] + ["bp/gone.py"]))
                                           + "\n", encoding="utf-8")
        (self.bin / "VERSION").write_text("1.8.9\n", encoding="utf-8")
        self.assert_guards_work()
        self.assertEqual(self.copy_run("validate").returncode, 0)

    def test_a_listed_module_that_does_not_import_fails_closed(self):
        self.init_package_copy()
        (self.bin / "bp" / "verify.py").write_text("def broken(:\n", encoding="utf-8")
        self.assert_fails_to_load("bp/verify.py", "SyntaxError")

    def broken_skill(self, source):
        skill = self.base / "skill r2"
        shutil.copytree(S.SCRIPTS, skill / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(S.SKILL / "assets", skill / "assets")
        (skill / "scripts" / "bp" / "features.py").write_text(source, encoding="utf-8")
        return skill / "scripts" / "blueprint.py"

    def test_doctor_still_runs_with_a_broken_module(self):
        """Review R2-N6: doctor reports the failing module, file, error and the repair, and exits non-zero."""
        launcher = self.broken_skill("raise ValueError('bad feature table')\n")
        self.init_package_copy()
        r = S.run_script(launcher, ["doctor", "--root", self.root], self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        out = r.stdout + r.stderr
        for needle in ("bp.features", "bp/features.py", "ValueError: bad feature table", "install.py",
                       "blueprint.py " + bp.TOOL_VERSION):
            self.assertIn(needle, out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("unexpected error", out, "doctor ran and found a problem: no incident of its own")
        r = S.run_script(launcher, ["status", "--root", self.root], self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 70, "fail-closed is unchanged for every other command")

    def test_a_skill_missing_a_module_says_reinstall(self):
        """Review R2-N7: from the skill folder, a missing bp module points at reinstalling the skill."""
        launcher = self.broken_skill("import bp.does_not_exist  # noqa\n")
        r = S.run_script(launcher, ["status", "--root", self.root], self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("bp/does_not_exist.py missing (needed by bp.features)", r.stderr)
        self.assertIn("python install.py", r.stderr)

    def test_a_broken_later_module_names_itself_and_is_an_incident(self):
        """Review N6: an import error that is not "module missing" says which module failed and why, records an
        incident, fails closed, and is not called an incomplete copy (here a later module in a temp skill)."""
        skill = self.base / "skill broken"
        shutil.copytree(S.SCRIPTS, skill / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(S.SKILL / "assets", skill / "assets")
        (skill / "scripts" / "bp" / "features.py").write_text("raise ValueError('bad feature table')\n", encoding="utf-8")
        store = self.base / "store"
        env = dict(self.env, APP_BLUEPRINT_NO_CAPTURE="", APP_BLUEPRINT_HOME=str(store))
        launcher = skill / "scripts" / "blueprint.py"
        self.init_package_copy()
        r = S.run_script(launcher, ["guard", "x.py", "--root", self.root], self.elsewhere, env=env)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("failed to load bp/features.py (ValueError: bad feature table)", r.stderr)
        self.assertNotIn("is incomplete", r.stderr)
        r = S.run_script(launcher, ["status", "--root", self.root], self.elsewhere, env=env)
        self.assertEqual(r.returncode, 70, r.stderr)
        self.assertIn("failed to load bp/features.py", r.stderr)
        incidents = (store / "incidents.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(incidents), 2)
        self.assertEqual(json.loads(incidents[0])["error"], "ValueError")

    def test_a_hand_damaged_copy_missing_a_later_module_fails_closed(self):
        """A later workstream's module (here a throwaway W3-V guard module in a temp skill) is covered by the manifest
        without any list being edited: deleted from the copy, every command fails closed."""
        skill = self.base / "skill later"
        shutil.copytree(S.SCRIPTS, skill / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(S.SKILL / "assets", skill / "assets")
        (skill / "scripts" / "bp" / "records.py").write_text(
            "def refuse(action, root, plan, path, by):\n"
            "    if action == 'write' and path == '.blueprint/state.json':\n"
            "        return '.blueprint/state.json is written only by blueprint.py'\n", encoding="utf-8")
        r = S.run_script(skill / "scripts" / "blueprint.py", ["init", "--name", "Later", "--root", self.root],
                         self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.write_example_plan()
        self.assertIn("bp/records.py", self.manifest()[1])
        self.assertEqual(self.copy_run("guard", ".blueprint/state.json").returncode, 2)  # the module works
        self.assert_guards_work()
        (self.bin / "bp" / "records.py").unlink()
        self.assert_fails_closed()
        r = self.copy_run("guard", ".blueprint/state.json")
        self.assertEqual(r.returncode, 2)
        self.assertIn("is incomplete", r.stderr)

    def test_not_built_in_the_skill_but_never_in_a_copy(self):
        """registry: absent from the skill = not built (optional); listed in the copy's MANIFEST and absent = an
        incomplete copy, even if the start-up check were bypassed."""
        from bp import install, registry
        from test_validate import extension  # hermetic: holds whichever later modules the real skill has (W0-A2)
        with extension({}):
            self.assertIsNone(registry.load("records"))  # the skill folder has no MANIFEST: not built
            self.assertFalse(registry.exists("records"))
            with mock.patch.object(install, "listed_missing", lambda name, home=None: name == "records"):
                with self.assertRaisesRegex(ImportError, "listed in this copy's MANIFEST"):
                    registry.load("records")
                with self.assertRaisesRegex(ImportError, "listed in this copy's MANIFEST"):
                    registry.exists("records")
                self.assertIsNone(registry.load("roadmap"))

    def test_the_manifest_lists_a_later_module(self):  # mutation: MANIFEST leaves out a later module
        from test_validate import hermetic_skill
        launcher = hermetic_skill(self.base / "skill manifest")
        (launcher.parent / "bp" / "records.py").write_text("X = 1\n", encoding="utf-8")
        (launcher.parent / "bp" / "views" / "notes_md.py").write_text("X = 1\n", encoding="utf-8")
        r = S.run_script(launcher, ["init", "--name", "M", "--root", self.root], self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        files = self.manifest()[1]
        on_disk = sorted("bp/" + p.relative_to(launcher.parent / "bp").as_posix()
                         for p in (launcher.parent / "bp").rglob("*.py") if "__pycache__" not in p.parts)
        self.assertEqual([f for f in files if f.startswith("bp/")], on_disk)
        self.assertIn("bp/records.py", files)
        self.assertIn("bp/views/notes_md.py", files)

    def test_listed_missing_reads_the_copy(self):  # mutation: listed_missing forced False (no mock of it)
        from bp import install
        self.init_package_copy()
        install.write_manifest(self.bin, self.manifest()[1] + ["bp/records.py"])
        install._REQUIRED.pop(self.bin, None)
        self.assertTrue(install.listed_missing("records", home=self.bin))
        self.assertFalse(install.listed_missing("zz_never_a_module", home=self.bin))  # not listed: may be absent

    def test_required_modules_rule(self):
        from bp import install
        home = self.base / "home bin"
        (home / "bp").mkdir(parents=True)
        self.assertEqual(install.required_modules(home), [])  # the skill: nothing beyond what is on disk
        (home / "VERSION").write_text("1.8.9\n", encoding="utf-8")
        self.assertEqual(install.required_modules(home), [])  # an old copy, or a refresh before the MANIFEST step
        (home / "VERSION").write_text(bp.TOOL_VERSION + "\n", encoding="utf-8")
        with self.assertRaises(ImportError):
            install.required_modules(home)  # completed by this version, yet no MANIFEST
        install.write_manifest(home, ["bp/a.py", "bp/views/__init__.py", "blueprint.py", "VERSION", "MANIFEST"])
        self.assertEqual(install.required_modules(home), ["bp.a", "bp.views"])
        self.assertEqual((home / "MANIFEST").read_text(encoding="utf-8"),
                         f"# app-blueprint tool {bp.TOOL_VERSION}\nblueprint.py\nbp/a.py\nbp/views/__init__.py\n")


REAL_RMTREE, REAL_RENAME, REAL_REPLACE = shutil.rmtree, os.rename, os.replace


def locked(names, real):
    """A stand-in for a remove or rename primitive that raises PermissionError for folders with these names."""
    def fake(path, *args, **kw):
        if Path(path).name in names:
            raise PermissionError(13, "simulated: in use by another process", str(path))
        return real(path, *args, **kw)
    return fake


class RefreshRobustnessTest(CopyTestBase):
    """Review of PR #2: read-only files and locked leftovers never break a refresh for good (contract 1.7)."""

    def make_skill(self, version, read_only):
        """A copy of the skill's scripts and assets at another version, optionally with every file read-only."""
        skill = self.base / f"skill {version}"
        shutil.copytree(S.SCRIPTS, skill / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(S.SKILL / "assets", skill / "assets")
        for f in (skill / "scripts" / "blueprint.py", skill / "scripts" / "bp" / "version.py"):
            f.write_text(VERSION_LINE.sub(f'TOOL_VERSION = "{version}"', f.read_text(encoding="utf-8")),
                         encoding="utf-8")
        if read_only:
            for f in skill.rglob("*"):
                if f.is_file():
                    make_read_only(f)
        return skill / "scripts" / "blueprint.py"

    def refresh_with(self, launcher):
        return S.run_script(launcher, ["init", "--refresh-tool", "--root", self.root], self.elsewhere, env=self.env)

    def in_process(self, stop=None):
        """copy_tool in this process; returns (exit code or None, stderr)."""
        from bp import install
        err = io.StringIO()
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                install.copy_tool(self.root, _stop_after=stop)
        except SystemExit as e:
            return e.code, err.getvalue()
        return None, err.getvalue()

    def assert_complete(self, version):
        self.assertEqual((self.bin / "VERSION").read_text(encoding="utf-8"), version + "\n")
        self.assertEqual(VERSION_LINE.search(self.copy.read_text(encoding="utf-8")).group(1), version)
        self.assertEqual(VERSION_LINE.search((self.bin / "bp" / "version.py").read_text(encoding="utf-8")).group(1),
                         version)
        self.assert_guards_work()

    def assert_no_leftovers(self):
        self.assertEqual(sorted(p.name for p in self.bin.iterdir() if p.name.startswith("bp.")), [])

    def test_read_only_skill_files(self):
        r = S.run_script(self.make_skill("1.9.0", True), ["init", "--name", "RO", "--root", self.root],
                         self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.write_example_plan()
        unwritable = [str(p) for p in self.bin.rglob("*") if p.is_file() and not os.access(p, os.W_OK)]
        self.assertEqual(unwritable, [], "files in .blueprint/bin must not be read-only")
        newer = self.make_skill("1.9.1", True)
        for attempt in (1, 2):
            r = self.refresh_with(newer)
            self.assertEqual(r.returncode, 0, f"refresh {attempt}: {r.stdout}{r.stderr}")
            self.assert_complete("1.9.1")
            self.assert_no_leftovers()

    def test_copy_made_read_only_by_an_older_tool(self):
        """A copy whose files are read-only (as 1.9.0 copy2 left them) still refreshes."""
        self.init_package_copy()
        for f in self.bin.rglob("*"):
            if f.is_file():
                make_read_only(f)
        self.refresh()
        self.assert_complete(bp.TOOL_VERSION)
        self.assert_no_leftovers()

    @unittest.skipUnless(os.name == "nt", "elsewhere an open file can be deleted")
    def test_a_file_held_open_for_a_moment(self):
        """Another program (a virus scanner, an editor) reads a file of the old package just when it is deleted."""
        for rel in ("bp/cli.py", "bp/views/render.py", "json.py"):
            with self.subTest(held=rel):
                self.age_package_copy() if self.bin.exists() else self.init_package_copy()
                if rel == "json.py":
                    (self.bin / rel).write_text("", encoding="utf-8")
                real, held = shutil.rmtree if rel != "json.py" else os.remove, []

                def hold(path, *args, **kw):
                    target = Path(path) / rel.partition("/")[2] if rel != "json.py" else Path(path)
                    if not held and target.name == Path(rel).name and Path(path).name in ("bp.old", "json.py"):
                        f = open(target, "rb")
                        held.append(threading.Timer(0.4, f.close))
                        held[0].start()
                    return real(path, *args, **kw)
                with mock.patch("shutil.rmtree" if rel != "json.py" else "os.remove", hold):
                    code, err = self.in_process()
                self.assertEqual(len(held), 1)
                held[0].join()
                self.assertIsNone(code, err)
                self.assert_complete(bp.TOOL_VERSION)
                self.assert_no_leftovers()

    def test_a_file_held_open_for_good_is_waited_for_once(self):
        """The wait is bounded: 2 seconds for each thing that cannot be deleted."""
        self.init_package_copy()
        with mock.patch("shutil.rmtree", side_effect=locked({"bp.old"}, REAL_RMTREE)):
            start = time.monotonic()
            code, err = self.in_process()
        self.assertIsNone(code, err)
        self.assertLess(time.monotonic() - start, 15)
        self.assert_guards_work()

    def test_leftover_bp_old_with_a_read_only_file(self):
        self.init_package_copy()
        (self.bin / "bp.old").mkdir()
        (self.bin / "bp.old" / "x.py").write_text("x = 1\n", encoding="utf-8")
        make_read_only(self.bin / "bp.old" / "x.py")
        self.refresh()
        self.assert_complete(bp.TOOL_VERSION)
        self.assert_no_leftovers()

    def test_leftover_bp_new_is_removed_first(self):
        """A stale module in a leftover bp.new must not end up in bp/."""
        self.init_package_copy()
        (self.bin / "bp.new").mkdir()
        (self.bin / "bp.new" / "stale_module.py").write_text("raise RuntimeError('stale')\n", encoding="utf-8")
        make_read_only(self.bin / "bp.new" / "stale_module.py")
        self.refresh()
        self.assertFalse((self.bin / "bp" / "stale_module.py").exists())
        self.assert_complete(bp.TOOL_VERSION)
        self.assert_no_leftovers()

    def test_locked_leftover_bp_old_is_moved_aside(self):
        self.init_package_copy()
        self.age_package_copy()
        (self.bin / "bp.old").mkdir()
        (self.bin / "bp.old" / "x.py").write_text("x = 1\n", encoding="utf-8")
        with mock.patch("shutil.rmtree", side_effect=locked({"bp.old"}, REAL_RMTREE)):
            code, err = self.in_process()  # bp.old can be neither deleted before nor after the swap
        self.assertIsNone(code, err)
        self.assert_complete(bp.TOOL_VERSION)
        self.refresh()  # nothing is locked any more: the second refresh cleans up
        self.assert_complete(bp.TOOL_VERSION)
        self.assert_no_leftovers()

    def test_locked_leftover_that_cannot_be_moved_exits_1(self):
        self.init_package_copy()
        self.age_package_copy()
        (self.bin / "bp.old").mkdir()
        with mock.patch("shutil.rmtree", side_effect=locked({"bp.old"}, REAL_RMTREE)), \
                mock.patch("os.rename", side_effect=locked({"bp.old"}, REAL_RENAME)):
            code, err = self.in_process()
        self.assertEqual(code, 1, err)
        self.assertIn(str(self.bin / "bp.old"), err)
        self.assertIn("init --refresh-tool", err)
        self.assert_complete("1.8.9")  # untouched: the old copy still works
        self.refresh()
        self.assert_complete(bp.TOOL_VERSION)
        self.assert_no_leftovers()

    def test_locked_bp_names_bp(self):
        self.init_package_copy()
        self.age_package_copy()
        with mock.patch("os.replace", side_effect=locked({"bp"}, REAL_REPLACE)):
            code, err = self.in_process()
        self.assertEqual(code, 1, err)
        self.assertIn(f"{self.bin / 'bp'}:", err)
        self.assertNotIn("bp.old", err)
        self.assert_complete("1.8.9")  # untouched: the old copy still works
        self.refresh()
        self.assert_complete(bp.TOOL_VERSION)
        self.assert_no_leftovers()

    def test_swap_that_fails_halfway_puts_the_old_package_back(self):
        self.init_package_copy()
        self.age_package_copy()
        with mock.patch("os.replace", side_effect=locked({"bp.new"}, REAL_REPLACE)):
            code, err = self.in_process()
        self.assertEqual(code, 1, err)
        self.assertIn(f"{self.bin / 'bp.new'}:", err)
        self.assert_complete("1.8.9")  # bp/ is the old package again, not missing
        self.refresh()
        self.assert_complete(bp.TOOL_VERSION)
        self.assert_no_leftovers()

    def test_single_file_upgrade_interrupted_after_step_2_still_says_upgraded(self):
        self.init_single_file_copy()
        self.in_process(stop=2)
        r = self.refresh()
        self.assertIn(f"Upgraded .blueprint/bin from the single-file tool 1.3.0 to the package tool {bp.TOOL_VERSION}.",
                      r.stdout)
        self.assert_complete(bp.TOOL_VERSION)


def link(place, target):
    """A link at `place` that leads to `target`: a symbolic link, for a folder on Windows a junction (no rights needed)."""
    if os.name == "nt" and target.is_dir():
        import _winapi
        _winapi.CreateJunction(str(target), str(place))
    else:
        place.symlink_to(target, target_is_directory=target.is_dir())


def can_link_files():
    with tempfile.TemporaryDirectory(prefix="bp-link-") as tmp:
        try:
            Path(tmp, "a").symlink_to(Path(tmp, "b"))
        except OSError:
            return False
    return True


class ForeignFilesTest(CopyTestBase):
    """Review of PR 37: a refresh left files in .blueprint/bin that it did not write, and Python looks there first."""
    MODULES = ("json.py", "csv.py", "re.py", "os.py", "bp.py", "argparse/__init__.py", "bp/json.py", "bp/views/extra.py")
    OTHERS = ("notes.txt", "json.pyc", "a b/c.txt", "__pycache__/json.cpython-399.pyc",
              "bp/__pycache__/cli.cpython-399.pyc", "bp/views.js", "blueprint.pyw", "VERSION.txt", ".hidden", "bp.zip")

    def setUp(self):
        super().setUp()
        self.marker = self.base / "RAN"
        self.outside = self.base / "outside"
        (self.outside / "sub").mkdir(parents=True)
        for name in ("keep.txt", "sub/deep.txt"):
            (self.outside / name).write_text("mine\n", encoding="utf-8")
            make_read_only(self.outside / name)
        self.before = self.look(self.outside)

    def look(self, folder):
        return {p.relative_to(folder).as_posix(): (os.lstat(p).st_mode, p.read_bytes() if p.is_file() else None)
                for p in sorted(folder.rglob("*"))}

    def plant(self, rel):
        path = self.bin / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"open({str(self.marker)!r}, 'a').write(__name__ + chr(10))\n", encoding="utf-8")

    def listed(self):
        return (self.bin / "MANIFEST").read_text(encoding="utf-8").splitlines()[1:]

    def assert_only_the_tool(self, run=True):
        """Exactly the files of MANIFEST, MANIFEST and VERSION, and no other folder, nothing a link; and the copy runs."""
        files, folders = set(), set()
        for p in self.bin.rglob("*"):
            self.assertRaises((OSError, ValueError), os.readlink, p)
            (folders if p.is_dir() else files).add(p.relative_to(self.bin).as_posix())
        self.assertEqual(files, {*self.listed(), "MANIFEST", "VERSION"})
        self.assertEqual(folders, {q.as_posix() for f in self.listed() for q in Path(f).parents} - {"."})
        self.assertEqual(self.look(self.outside), self.before, "nothing outside .blueprint/bin may change")
        if run:
            self.assert_guards_work()
        self.assertFalse(self.marker.exists())

    def test_a_refresh_removes_what_it_did_not_write(self):
        self.init_package_copy()
        for rel in (*self.MODULES, *self.OTHERS):
            self.plant(rel)
        make_read_only(self.bin / "json.py")
        (self.bin / "empty").mkdir()
        (self.bin / "bp" / "mine").mkdir()
        (self.bin / "bp" / "views" / "my_notes.txt").write_text("mine\n", encoding="utf-8")
        r = self.refresh()
        self.assertIn("Removed from .blueprint/bin, not part of the tool: '.hidden', 'VERSION.txt', '__pycache__', 'a b', "
                      "'argparse', 'blueprint.pyw', 'bp.py', 'bp.zip', 'bp/__pycache__', 'bp/json.py', 'bp/mine', "
                      "'bp/views.js', 'bp/views/extra.py', 'bp/views/my_notes.txt', 'csv.py', 'empty', 'json.py', "
                      "'json.pyc', 'notes.txt', 'os.py', 're.py'\n", r.stdout)
        self.assert_only_the_tool()
        self.assertEqual(self.copy_run("sync").returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertNotIn("emoved", self.refresh().stdout)  # nothing to say when there was nothing

    def test_a_refresh_from_an_older_tool(self):
        """Files of the old MANIFEST that the new tool does not have go too, and are named apart: a project can have added
        a line there for a file of its own."""
        self.init_package_copy()
        self.age_package_copy()
        self.plant("json.py")
        (self.bin / "tab-gone.js").write_text("old\n", encoding="utf-8")
        for rel in ("bp/gone/a.py", "bp/gone/mine.txt"):
            (self.bin / rel).parent.mkdir(exist_ok=True)
            (self.bin / rel).write_text("", encoding="utf-8")
        with open(self.bin / "MANIFEST", "a", encoding="utf-8", newline="\n") as f:
            f.write("tab-gone.js\nbp/gone/a.py\nnot-there.js\n")
        r = self.refresh()
        self.assertIn("Removed from .blueprint/bin, not part of the tool: 'bp/gone/mine.txt', 'json.py'\n", r.stdout)
        self.assertIn("Removed from .blueprint/bin, in the list of the older copy but not part of this version: "
                      "'bp/gone', 'tab-gone.js'\n", r.stdout)
        self.assert_only_the_tool()

    def test_an_upgrade_from_a_single_file(self):
        self.init_single_file_copy()
        self.plant("json.py")
        self.refresh()
        self.assert_only_the_tool()

    def test_the_launcher_refuses_a_file_that_is_not_listed(self):
        self.init_package_copy()
        self.plant("json.py")
        self.assert_fails_closed()
        (self.bin / "json.py").unlink()
        for rel in (*self.MODULES, *self.OTHERS, "empty folder/"):
            with self.subTest(planted=rel):
                there = {p for p in self.bin.rglob("*") if p.is_dir()}
                self.plant(rel) if not rel.endswith("/") else (self.bin / rel).mkdir()
                parts = Path(rel).parts
                top = next(p for p in (self.bin.joinpath(*parts[:i + 1]) for i in range(len(parts))) if p not in there)
                r = self.copy_run("status")
                self.assertEqual((r.returncode, r.stderr), (
                    1, f"The tool copy at {os.path.realpath(self.bin)} is incomplete (not in its MANIFEST, or a link: "
                       f"'{top.relative_to(self.bin).as_posix()}'; the refresh deletes it, so move out what you want to "
                       "keep). Run: python <skill>/scripts/blueprint.py init --refresh-tool\n"))
                self.assertFalse(self.marker.exists(), "refused before it could be imported")
                shutil.rmtree(top) if top.is_dir() else top.unlink()
        self.assert_guards_work()

    def test_a_name_that_is_not_plain_text(self):
        """The message stays one line of plain characters, whatever the file is called."""
        self.init_package_copy()
        for i in range(9):
            self.plant(f"\u202e\u00e9{i}.py")
        r = self.copy_run("status")
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stderr.isascii() and len(r.stderr.splitlines()) == 1, r.stderr)
        self.assertIn("\\u202e", r.stderr)
        self.assertIn("4 more", r.stderr)
        self.assertTrue(self.refresh().stdout.isascii())
        self.assert_only_the_tool()

    def test_the_copy_of_an_interrupted_refresh_never_runs_a_planted_module(self):
        """Contract 1.7: old or new, never a mix, and in none of these states does Python look into the folder."""
        for start, stop in [(s, n) for s in ("1.x", "1.9") for n in ("2-partial", 2, 3, 4, "manifest")]:
            if (start, stop) in (("1.x", "2-partial"), ("1.x", 2)):
                continue  # the old single file is still the one that runs, and it cannot know
            with self.subTest(start=start, stop=stop):
                make_writable(self.root)
                shutil.rmtree(self.root / ".blueprint", ignore_errors=True)
                self.init_single_file_copy() if start == "1.x" else self.init_package_copy()
                if start == "1.9":
                    self.age_package_copy()
                for name in ("json.py", "re.py", "bp.py"):
                    self.plant(name)
                self.copy_tool_in_process(stop)
                for args in (("guard", "Cargo.toml"), ("status",), ("validate",)):
                    self.copy_run(*args)
                self.assertFalse(self.marker.exists())
                self.refresh()
                self.assert_only_the_tool()

    def test_a_link_is_removed_and_its_target_is_not(self):
        self.init_package_copy()
        for rel in ("json", "bp.old", "bp.new", "bp.stale-1", "bp/links", "bp.old2/in/side"):
            (self.bin / rel).parent.mkdir(parents=True, exist_ok=True)
            link(self.bin / rel, self.outside)
        self.assert_fails_closed()
        self.refresh()
        self.assert_only_the_tool()
        for rel in ("bp", "bp/views", "bp.old", "blueprint.py", "mindmap.js", "MANIFEST", "VERSION", "MANIFEST.tmp",
                    "VERSION.tmp", "blueprint.py.tmp"):
            with self.subTest(folder_link=rel):
                self.drop(self.bin / rel)
                link(self.bin / rel, self.outside)
                self.refresh()
                self.assert_only_the_tool()
        (self.bin / "bp.stale-7" / "x").mkdir(parents=True)
        link(self.bin / "bp.stale-7" / "x" / "y", self.outside)
        self.refresh()
        self.assert_only_the_tool()

    def drop(self, path):
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    @unittest.skipUnless(can_link_files(), "no right to make a link to a file")
    def test_a_link_to_a_file_is_replaced_not_written_through(self):
        self.init_package_copy()
        for rel in ("blueprint.py", "mindmap.js", "MANIFEST", "VERSION", "MANIFEST.tmp", "VERSION.tmp", "mindmap.js.tmp",
                    "bp/cli.py", "bp", "json.py"):
            with self.subTest(link=rel):
                self.drop(self.bin / rel)
                link(self.bin / rel, self.outside / "keep.txt")
                self.refresh()
                self.assert_only_the_tool()
        for rel in ("bp", "VERSION", "MANIFEST", "mindmap.js", "bp.new"):  # leads nowhere
            with self.subTest(broken=rel):
                self.drop(self.bin / rel)
                link(self.bin / rel, self.base / "nowhere")
                self.refresh()
                self.assert_only_the_tool()
                self.assertFalse((self.base / "nowhere").exists())

    def test_a_second_name_of_an_outside_file_is_not_written_through(self):
        """The name goes and the outside file stays as it is, its permission bits too. Windows can refuse to delete a
        name of a read-only file: then the refresh fails and says which."""
        self.init_package_copy()
        for read_only in (False, True):
            os.chmod(self.outside / "keep.txt", 0o444 if read_only else 0o644)
            self.before = self.look(self.outside)
            for rel in ("VERSION", "MANIFEST", "mindmap.js", "VERSION.tmp", "MANIFEST.tmp", "blueprint.py", "json.py"):
                with self.subTest(hard_link=rel, read_only=read_only):
                    self.drop(self.bin / rel)
                    os.link(self.outside / "keep.txt", self.bin / rel)
                    r = self.run_refresh()
                    self.assertEqual(self.look(self.outside), self.before)
                    if r.returncode and read_only and os.name == "nt":
                        self.assertEqual(r.returncode, 1, r.stderr)
                        self.assertIn(rel, r.stderr)
                        self.assertIn("hard link", r.stderr)
                        self.assertTrue((self.bin / rel).exists())
                        os.chmod(self.outside / "keep.txt", 0o644)
                        (self.bin / rel).unlink()
                        os.chmod(self.outside / "keep.txt", 0o444)
                        self.refresh()
                    else:
                        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assert_only_the_tool(run=False)
        self.assert_guards_work()

    def test_a_second_name_inside_the_package(self):
        """The old package may stay when it cannot be deleted, but the refresh says so and the outside file is the same."""
        self.init_package_copy()
        os.link(self.outside / "keep.txt", self.bin / "bp" / "x.txt")
        r = self.refresh()
        self.assertEqual(self.look(self.outside), self.before)
        if (self.bin / "bp.old").exists():
            self.assertEqual(os.name, "nt")
            self.assertIn("Not removed: 'bp.old'", r.stdout)
        self.assertFalse((self.bin / "bp" / "x.txt").exists())
        self.assert_guards_work()
        os.chmod(self.outside / "keep.txt", 0o644)
        self.refresh()
        self.assertFalse((self.bin / "bp.old").exists())

    def make(self, rel, folder=False):
        """Something with exactly this name, which only the extended form of a path can do on Windows."""
        try:
            if folder:
                os.mkdir(exact(self.bin / rel))
            with open(exact(self.bin / rel) + (os.sep + "in.txt" if folder else ""), "w", encoding="utf-8") as f:
                f.write(f"open({str(self.marker)!r}, 'a').write(__name__ + chr(10))\n")
        except OSError as e:
            self.skipTest(f"no such name here: {e}")
        self.assertIn(rel.rpartition("/")[2], os.listdir(self.bin / rel.rpartition("/")[0]))

    def test_a_name_that_ends_in_a_dot_or_a_space(self):
        """Windows opens "blueprint.py" for "blueprint.py.": the refresh deleted the tool's own file, or nothing."""
        self.init_package_copy()
        names = [(rel, False) for rel in ("json.py.", "json.py ", "MANIFEST.", "VERSION ", "blueprint.py.", "blueprint.py ",
                                          "blueprint.py. .", "mindmap.js.", "bp/cli.py.", "bp/cli.py ", "bp/views/x. ")]
        names += [(rel, True) for rel in ("bp.", "bp ", "bp..", "...", ".. ", ". ", " ", "bp/views.", "bp/views ", "bp.old.",
                                          "bp.new ", "bp.stale-1.", "json.")]
        for rel, folder in names:
            with self.subTest(name=rel, folder=folder):
                self.make(rel, folder)
                r = self.copy_run("status")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(f"link: {rel!a};", r.stderr)
                self.assertIn(f"not part of the tool: {rel!r}\n", self.refresh_here())
                self.assert_only_the_tool(run=False)
        for rel, folder in names:
            self.make(rel, folder)
        r = S.run_script(S.LAUNCHER, ["doctor", "--strict", "--root", self.root], self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("[foreign-tool-files]", r.stdout)
        self.refresh()
        self.assert_only_the_tool()

    @unittest.skipUnless(os.name == "nt", "a name like any other elsewhere")
    def test_the_name_of_a_device(self):
        self.init_package_copy()
        for rel in ("CON", "nul.py", "bp/aux.py"):
            with self.subTest(name=rel):
                self.make(rel)
                self.assertEqual(self.copy_run("status").returncode, 1)
                self.refresh()
                self.assert_only_the_tool()

    def refresh_here(self):
        """A refresh in this process, which is much faster; what it printed."""
        from bp import install
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            install.copy_tool(self.root)
        return out.getvalue()

    def failing_refresh(self, name, fake):
        """(printed, error) of a refresh in this process that must exit 1, with os.<name> replaced."""
        from bp import install
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("os." + name, fake), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as cm:
            install.copy_tool(self.root)
        self.assertEqual(cm.exception.code, 1)
        return out.getvalue(), err.getvalue()

    def test_a_removal_that_did_nothing_is_not_a_success(self):
        self.init_package_copy()
        self.plant("json.py")
        real = os.remove
        out, err = self.failing_refresh(
            "remove", lambda p, *a, **k: None if Path(p).name == "json.py" else real(p, *a, **k))
        self.assertIn("Could not remove 'json.py'", err)
        self.assertNotIn("json.py", out)

        def late(path, *args, **kw):  # a file that comes after the folder was read
            if Path(path).name == "json.py":
                self.plant("re.py")
            return real(path, *args, **kw)
        out, err = self.failing_refresh("remove", late)
        self.assertIn("'re.py'", err)
        self.assertIn("'json.py'", out)
        self.refresh()
        self.assert_only_the_tool()

    def test_what_was_removed_is_said_also_when_the_refresh_fails_later(self):
        self.init_package_copy()
        (self.bin / "bp" / "my_notes.txt").write_text("mine\n", encoding="utf-8")
        out, _err = self.failing_refresh("replace", locked({"blueprint.py.tmp"}, REAL_REPLACE))
        self.assertIn("not part of the tool: 'bp/my_notes.txt'\n", out)

    def test_a_file_the_system_drops_does_not_stop_the_tool(self):
        """Python cannot import any of these, and the file manager writes them into every folder it shows."""
        self.init_package_copy()
        doctor = [S.LAUNCHER, ["doctor", "--strict", "--root", self.root], self.elsewhere]
        for name in (".DS_Store", "Thumbs.db", "desktop.ini"):
            for rel in (name, "bp/" + name, "bp/views/" + name):
                self.plant(rel)
        self.assert_guards_work()
        r = S.run_script(*doctor, env=self.env)
        self.assertEqual((r.returncode, "Warning" in r.stdout), (0, False), r.stdout)
        self.assertIn("'.DS_Store'", r.stdout)
        self.assertIn("'.DS_Store', 'Thumbs.db'", self.refresh().stdout)
        self.assert_only_the_tool()
        for rel in (".DS_Store/x", "bp/desktop.ini/x", "json/.DS_Store", ".DS_Store.py", "Thumbs.db.pyc"):
            with self.subTest(refused=rel):
                self.plant(rel)
                self.assert_fails_closed()
                self.refresh()
        link(self.bin / ".DS_Store", self.outside)
        self.assert_fails_closed()
        self.refresh()
        self.assert_only_the_tool()

    def test_a_half_refreshed_copy_is_not_compared_with_the_old_list(self):
        """Contract 1.7, step 3 or 4: the new files are there and MANIFEST is the old one, which lacks a new module."""
        self.init_package_copy()
        self.age_package_copy()
        man = self.bin / "MANIFEST"
        lines = man.read_text(encoding="utf-8").splitlines()
        lines.remove("bp/roadmap.py")
        man.write_text("\n".join(lines) + "\n", encoding="utf-8")
        (self.bin / "bp" / "roadmap.py").unlink()
        self.copy_tool_in_process(4)
        self.assertTrue((self.bin / "bp" / "roadmap.py").is_file())
        self.assert_guards_work()
        self.assertEqual(self.copy_run("validate").returncode, 0)
        self.refresh()
        self.assert_only_the_tool()

    def test_the_launcher_refuses_a_link_under_a_listed_name(self):
        self.init_package_copy()
        shutil.copytree(self.bin / "bp", self.outside / "bp")
        shutil.rmtree(self.bin / "bp")
        link(self.bin / "bp", self.outside / "bp")
        self.assert_fails_closed()

    def test_a_copy_folder_that_is_a_link_is_refused(self):
        """What is behind it is not the project's copy: nothing there may be deleted or written."""
        self.init_package_copy()
        for place in (self.bin, self.bin.parent):
            with self.subTest(place=place.name):
                aside = place.with_name("aside")
                os.rename(place, aside)
                if place != self.bin:
                    (self.outside / "bin").mkdir()
                    shutil.copyfile(aside / "blueprint.json", self.outside / "blueprint.json")
                    (self.outside / "bin" / "x.txt").write_text("mine\n", encoding="utf-8")
                    self.before = self.look(self.outside)
                shown = self.root.resolve() / place.relative_to(self.root)  # TEMP can be an 8.3 short path
                link(place, self.outside)
                try:
                    r = self.run_refresh()
                    self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                    self.assertIn(f"{shown} is a link", r.stderr)
                    self.assertEqual(self.look(self.outside), self.before)
                finally:
                    os.unlink(place)
                    os.rename(aside, place)
        self.assert_guards_work()

    def test_a_folder_with_the_name_of_a_file(self):
        self.init_package_copy()
        for rel in ("blueprint.py", "mindmap.js", "MANIFEST", "VERSION", "VERSION.tmp", "MANIFEST.tmp", "mindmap.js.tmp",
                    "bp/cli.py"):
            with self.subTest(folder=rel):
                self.drop(self.bin / rel)
                (self.bin / rel / "in").mkdir(parents=True)
                self.refresh()
                self.assert_only_the_tool()
        shutil.rmtree(self.bin / "bp")
        self.plant("bp")  # and the other way round
        self.refresh()
        self.assert_only_the_tool()

    def test_the_same_name_in_other_letters(self):
        """On a disk that does not tell them apart the tool's own file must not be taken for a foreign one."""
        self.init_package_copy()
        os.rename(self.bin / "mindmap.js", self.bin / "MindMap.js")
        os.rename(self.bin / "bp", self.bin / "BP")
        self.refresh()
        self.assert_only_the_tool()

    def test_what_cannot_be_removed_fails_the_refresh_and_is_named(self):
        self.init_package_copy()
        for same_version in (False, True):
            with self.subTest(same_version=same_version):
                self.plant("json.py")
                if not same_version:
                    self.age_package_copy()
                real, err = os.remove, io.StringIO()

                def remove(path, *args, **kw):
                    if Path(path).name == "json.py":
                        raise PermissionError(13, "simulated: in use", str(path))
                    return real(path, *args, **kw)
                with mock.patch("os.remove", remove), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                    self.copy_tool_in_process(None)
                self.assertEqual(cm.exception.code, 1)
                self.assertIn(f"Could not remove 'json.py' from {self.bin}", err.getvalue())
                self.assertIn("init --refresh-tool", err.getvalue())
                self.copy_run("status")
                self.assertFalse(self.marker.exists())
                if same_version:
                    self.assert_fails_closed()
                else:
                    self.assertEqual((self.bin / "VERSION").read_text(encoding="utf-8"), "1.8.9\n")
                self.refresh()
                self.assert_only_the_tool()

    def test_the_launcher_and_install_read_the_folder_alike(self):
        """The launcher cannot use install.unlisted, which is inside the package it has to judge first."""
        from bp import install
        self.init_package_copy()
        launcher = S.load_launcher("blueprint_unlisted")
        listed = self.listed()
        self.assertEqual(launcher._unlisted(str(self.bin), listed), [])
        for rel in (*self.MODULES, *self.OTHERS):
            self.plant(rel)
        link(self.bin / "bp" / "linked", self.outside)
        for leftover in ("bp.old/x.py", "bp.new/x.py", "bp.stale-1f/x.py", "mindmap.js.tmp", "MANIFEST.tmp", "VERSION.tmp"):
            self.plant(leftover)
        for near in ("Thumbs.db", "bp/.DS_Store", "bp/views/desktop.ini", "Thumbs.db.x", "thumbs.py", "bp/study/bp.old/x"):
            self.plant(near)
        seen = launcher._unlisted(str(self.bin), listed)
        self.assertEqual(seen, [n for n in install.unlisted(self.bin, listed) if not install.tolerated(self.bin, n, listed)])
        self.assertIn("bp/linked", seen)
        self.assertIn("argparse", seen)
        self.assertFalse([n for n in seen if n.endswith(".tmp") or n.startswith(("bp.old", "bp.new", "bp.stale"))])
        for near in ("bp.old2", "bp.stale", "bp.stale-", "bp.stale-x", "json.py.tmp", "bp/bp.old", "bp/x.tmp", "bp.new.py"):
            self.assertFalse(install.own_leftover(near, listed), near)

    def test_what_python_itself_takes_from_the_folder(self):
        """Python runs sitecustomize and .pth files before the folder of the script is on its path: not from here."""
        self.init_package_copy()
        for rel in ("sitecustomize.py", "usercustomize.py", "encodings/__init__.py", "site.py"):
            self.plant(rel)
        (self.bin / "x.pth").write_text("import sitecustomize\n", encoding="utf-8")
        self.assert_fails_closed()
        r = S.run_script(Path("blueprint.py"), ["status"], self.bin, env=self.env)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertFalse(self.marker.exists())


class ImportedCopyTest(CopyTestBase):
    """Review of PR 39, M1: Python writes __pycache__/blueprint.*.pyc before the launcher's first line runs when a copy is
    imported or started with -m, and a planted .pyc that fits its source is run instead of it."""

    def setUp(self):
        super().setUp()
        for name in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"):
            self.env.pop(name, None)
        self.marker = self.base / "RAN"

    def python(self, *args, cwd=None):
        return subprocess.run([S.PY, *map(str, args)], cwd=str(cwd or self.elsewhere), capture_output=True, text=True,
                              encoding="utf-8", env=self.env)

    def ways(self, home):
        """Every way to start or import the launcher in home that the contract knows."""
        check = "assert m.TOOL_VERSION and m.validate_plan and m.load_plan and m.main, m"
        root = ["--root", self.root]
        return {
            "import": (["-c", f"import sys; sys.path.insert(0, {str(home)!r}); import blueprint as m; {check}"], None),
            "import from the folder": (["-c", f"import blueprint as m; {check}"], home),
            "by its path": (["-c", "import importlib.util as u; s = u.spec_from_file_location('b', "
                                   f"{str(home / 'blueprint.py')!r}); m = u.module_from_spec(s); "
                                   f"s.loader.exec_module(m); {check}"], None),
            "-m": (["-m", "blueprint", "doctor", *root], home),
            "script": ([home / "blueprint.py", "doctor", *root], None)}

    def test_the_copy_still_works_after_it_was_imported(self):
        self.init_package_copy()
        for name, (args, cwd) in self.ways(self.bin).items():
            with self.subTest(way=name):
                for _ in range(2):  # the second time Python reads what it wrote
                    r = self.python(*args, cwd=cwd)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual((self.bin / "__pycache__").is_dir(), name != "script", "the control: Python wrote it")
                self.assertEqual([p for p in self.bin.rglob("*.pyc") if p.parent != self.bin / "__pycache__"], [])
                self.assert_guards_work()
                r = self.python(S.LAUNCHER, "doctor", "--strict", "--root", self.root)
                self.assertEqual((r.returncode, "Warning" in r.stdout), (0, False), r.stdout)
                self.assertEqual("'__pycache__'" in r.stdout, name != "script")
                self.refresh()
                self.assert_no_pycache()

    def test_only_the_launchers_own_bytecode_is_let_through(self):
        self.init_package_copy()
        cache = self.bin / "__pycache__"
        good = ("blueprint.cpython-310.pyc", "blueprint.cpython-314.opt-2.pyc", "blueprint.pypy39.pyc",
                "blueprint.cpython-314.pyc.140234")  # the last: Python's temp file, before it gets its name
        cache.mkdir()
        self.assert_guards_work()
        for name in good:
            (cache / name).write_bytes(b"")
        self.assert_guards_work()
        for name in ("json.cpython-314.pyc", "blueprint.py", "blueprint.pyc", "notes.txt", ".DS_Store", "json.py",
                     "blueprint.cpython-314.pyc.x", "blueprint.cpython-314.x.pyc", "xblueprint.cpython-314.pyc",
                     "blueprint.cpython-314.pyc.", "blueprint.cpython-314.pyc "):
            with self.subTest(file=name):
                with open(exact(cache / name), "wb"):
                    pass
                self.assertEqual(self.copy_run("status").returncode, 1)
                os.unlink(exact(cache / name))
        with self.subTest("a folder"):
            (cache / "blueprint.cpython-311.pyc").mkdir()
            self.assert_fails_closed()
            (cache / "blueprint.cpython-311.pyc").rmdir()
        with self.subTest("a link"):
            link(cache / "blueprint.cpython-311.pyc", self.elsewhere)
            self.assert_fails_closed()
            os.unlink(cache / "blueprint.cpython-311.pyc")
        self.assert_guards_work()
        with self.subTest("inside the package"):
            (self.bin / "bp" / "__pycache__").mkdir()
            self.assert_fails_closed()
            (self.bin / "bp" / "__pycache__").rmdir()
        with self.subTest("the folder is a link"):
            os.rename(cache, self.base / "cache")
            link(cache, self.base / "cache")
            self.assert_fails_closed()
        self.refresh()
        self.assert_no_pycache()
        self.assertTrue((self.base / "cache" / good[0]).is_file())

    def plant_bytecode(self, home):
        """For every module of the package bytecode that fits the size and time of its source and writes a marker."""
        out = []
        for source in sorted((home / "bp").rglob("*.py")):
            code = compile(f"open({str(self.marker)!r}, 'a').write(__name__ + chr(10))", str(source), "exec")
            st = source.stat()
            data = importlib.util.MAGIC_NUMBER + struct.pack("<III", 0, int(st.st_mtime) & 0xFFFFFFFF,
                                                             st.st_size & 0xFFFFFFFF) + marshal.dumps(code)
            for opt in ("", "1", "2"):
                place = Path(importlib.util.cache_from_source(str(source), optimization=opt))
                place.parent.mkdir(exist_ok=True)
                place.write_bytes(data)
                out.append(place.relative_to(home).as_posix())
        return out

    def assert_no_bytecode_runs(self, home):
        self.marker.unlink(missing_ok=True)
        r = self.python("-c", f"import sys; sys.path.insert(0, {str(home)!r}); import bp.version")
        self.assertTrue(self.marker.exists(), "the control: without the launcher Python runs it. " + r.stderr)
        self.marker.unlink()
        for name, (args, cwd) in self.ways(home).items():
            for flags in ([], ["-O"], ["-OO"]) if name == "script" else ([],):
                with self.subTest(way=name, flags=flags):
                    r = self.python(*flags, *args, cwd=cwd)
                    self.assertFalse(self.marker.exists(), "bytecode from the project ran")
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipIf(sys.pycache_prefix, "Python looks for bytecode elsewhere")
    def test_no_bytecode_of_the_package_is_run(self):
        """In the three states where the check of the folder lets a __pycache__ pass."""
        with self.subTest("a refresh that was interrupted"):
            self.init_package_copy()
            self.age_package_copy()
            self.copy_tool_in_process(4)
            self.plant_bytecode(self.bin)
            self.assert_no_bytecode_runs(self.bin)
        with self.subTest("a finished copy: refused before anything runs"):
            self.refresh()
            planted = self.plant_bytecode(self.bin)
            self.assert_fails_closed()
            self.assertFalse(self.marker.exists())
        with self.subTest("a finished copy whose MANIFEST lists it"):
            with open(self.bin / "MANIFEST", "a", encoding="utf-8", newline="\n") as f:
                f.write("".join(n + "\n" for n in planted))
            self.assert_no_bytecode_runs(self.bin)
        with self.subTest("the skill's own folder"):
            skill = self.base / "skill"
            shutil.copytree(S.SCRIPTS, skill / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(S.SKILL / "assets", skill / "assets")
            self.plant_bytecode(skill / "scripts")
            self.assert_no_bytecode_runs(skill / "scripts")

    def test_an_import_changes_nothing_for_the_other_modules_of_a_program(self):
        """The rule is for this folder: the program that imports the copy keeps its own bytecode cache."""
        self.init_package_copy()
        r = self.python("-c", f"import sys; sys.path.insert(0, {str(self.bin)!r}); before = sys.pycache_prefix; "
                              "import blueprint, importlib; n = len(sys.path_hooks); importlib.reload(blueprint); "
                              "import bp.core, wave; assert sys.pycache_prefix == before; "
                              "assert len(sys.path_hooks) == n; "
                              "assert type(wave.__loader__).__module__ == '_frozen_importlib_external', wave.__loader__; "
                              "assert type(bp.core.__loader__) is not type(wave.__loader__)")
        self.assertEqual(r.returncode, 0, r.stderr)


class PackageCompletenessTest(CopyTestBase):
    """Review of PR #2: a copy missing any module of the package fails closed at start, never with an incident."""

    def test_every_module_is_checked_at_start(self):
        from bp import cli
        expected = []
        for p in S.PACKAGE.rglob("*.py"):
            parts = ("bp",) + p.relative_to(S.PACKAGE).with_suffix("").parts
            expected.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
        # W0-A2 (decision 1, option D): the list is no longer written by hand; cli checks every module on disk (the
        # launcher imports bp.api and bp.cli itself), so a later module is covered by its file alone
        self.assertEqual(sorted(cli.PACKAGE_MODULES), sorted(expected))

    def test_missing_module_fails_closed(self):
        self.init_package_copy()
        files = sorted(p.relative_to(self.bin / "bp") for p in (self.bin / "bp").rglob("*.py"))
        self.assertGreater(len(files), 20)
        for rel in files:
            with self.subTest(module=rel.as_posix()):
                f = self.bin / "bp" / rel
                f.unlink()
                try:
                    for r, code in ((self.copy_run("guard", "Cargo.toml"), 2), (self.hook_pre("Cargo.toml"), 2),
                                    (self.copy_run("verify", "--run"), 1)):
                        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                        self.assertIn("is incomplete", r.stderr)
                finally:
                    shutil.copyfile(S.PACKAGE / rel, f)
        self.assert_guards_work()


class DoctorTest(CopyTestBase):
    def fake_home(self):
        home = self.base / "home"
        old = home / ".claude" / "skills" / "app-blueprint" / "scripts"
        old.mkdir(parents=True)
        (old / "blueprint.py").write_text('TOOL_VERSION = "1.3.0"\n', encoding="utf-8")
        new = home / ".codex" / "skills" / "app-blueprint" / "scripts" / "bp"
        new.mkdir(parents=True)
        (new / "version.py").write_text('TOOL_VERSION = "1.9.0"\nSCHEMA_VERSION = 1\n', encoding="utf-8")
        (new.parent / "blueprint.py").write_text('TOOL_VERSION = "1.9.0"\n', encoding="utf-8")
        return S.tool_env(HOME=str(home), USERPROFILE=str(home))

    def test_doctor_sees_single_file_and_package_installs(self):
        env = self.fake_home()
        self.init_single_file_copy()
        r = S.run_script(S.LAUNCHER, ["doctor", "--root", self.root], self.elsewhere, env=env)
        self.assertIn("installed skill: 1.3.0", r.stdout)
        self.assertIn("installed skill: 1.9.0", r.stdout)
        self.assertIn(str(Path("scripts") / "bp" / "version.py"), r.stdout)
        self.assertIn("this project's tool copy: 1.3.0 (single-file)", r.stdout)
        self.assertIn("blueprint.json schema: 1", r.stdout)
        self.assertEqual("migrate" in r.stdout, (S.PACKAGE / "commands" / "migrate.py").is_file())  # the hint, once built (1.5 row d)
        self.assertIn("Out of date", r.stdout)
        r = S.run_script(S.LAUNCHER, ["doctor", "--strict", "--root", self.root], self.elsewhere, env=env)
        self.assertEqual(r.returncode, 1)

    def test_single_file_copy_without_version_file(self):
        self.init_single_file_copy()
        (self.bin / "VERSION").unlink()
        r = S.run_script(S.LAUNCHER, ["doctor", "--root", self.root], self.elsewhere, env=self.env)
        self.assertIn("this project's tool copy: 1.3.0 (single-file)", r.stdout)
        self.assertIn("Out of date", r.stdout)

    def test_package_copy_is_current(self):
        self.init_package_copy()
        (self.bin / "VERSION").unlink()  # falls back to bp/version.py
        r = S.run_script(S.LAUNCHER, ["doctor", "--strict", "--root", self.root], self.elsewhere, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"this project's tool copy: {bp.TOOL_VERSION} (package)", r.stdout)
        self.assertNotIn("Warning", r.stdout)

    def test_files_that_are_not_the_tools(self):
        self.init_package_copy()
        doctor = [S.LAUNCHER, ["doctor", "--strict", "--root", self.root], self.elsewhere]
        (self.bin / "bp" / "views" / "__pycache__").mkdir()
        (self.bin / "\u202ejson.py").write_text("", encoding="utf-8")
        r = S.run_script(*doctor, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("  Warning [foreign-tool-files]: .blueprint/bin holds what its MANIFEST does not list: "
                      "'bp/views/__pycache__', '\\u202ejson.py'.", r.stdout)
        self.assertIn("init --refresh-tool", r.stdout)
        self.age_package_copy()  # an older copy has no check of its own: the warning is all there is
        self.assertIn("[foreign-tool-files]", S.run_script(*doctor, env=self.env).stdout)
        self.refresh()
        r = S.run_script(*doctor, env=self.env)
        self.assertEqual((r.returncode, "Warning" in r.stdout), (0, False), r.stdout)


if __name__ == "__main__":
    unittest.main()


class InstallHelpersTest(unittest.TestCase):
    """Review round 2 nits on PR #2: a read-only folder, and a temp file that cannot be removed."""

    def setUp(self):
        import bp.install as install
        self.install = install
        self.tmp = Path(tempfile.mkdtemp(prefix="bp-install-"))

    def tearDown(self):
        for folder, dirs, files in os.walk(self.tmp):
            for name in dirs + files:
                os.chmod(os.path.join(folder, name), stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        shutil.rmtree(self.tmp, ignore_errors=True)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_a_folder_that_is_not_empty_yet_is_waited_for(self):
        """A file that was deleted while a program holds it open keeps its folder "not empty" for a moment."""
        root, calls = self.tmp / "bp.old", []
        root.mkdir()

        def rmtree(path, *args, **kw):
            calls.append(path)
            if len(calls) == 1:
                raise OSError(errno.ENOTEMPTY, "simulated", str(path))
            return REAL_RMTREE(path, *args, **kw)
        with mock.patch("shutil.rmtree", rmtree):
            self.install._rmtree(root)
        self.assertEqual((len(calls), root.exists()), (2, False))

    def test_rmtree_clears_read_only_on_the_folder_itself(self):
        root = self.tmp / "bp.old"
        root.mkdir()
        (root / "a.py").write_text("x = 1\n", encoding="utf-8")
        seen = []
        real = self.install._writable

        def spy(path):
            seen.append(Path(path))
            real(path)

        with mock.patch.object(self.install, "_writable", spy):
            self.install._rmtree(root)
        self.assertIn(root, seen, "the folder being removed must be made writable too, not only what is inside it")
        self.assertFalse(root.exists())

    def test_copy_exits_1_when_the_old_file_cannot_be_removed(self):
        src = self.tmp / "src.py"
        dst = self.tmp / "dst.py"
        src.write_text("new\n", encoding="utf-8")
        dst.write_text("old\n", encoding="utf-8")
        err = io.StringIO()
        with mock.patch.object(self.install.os, "remove", side_effect=PermissionError(13, "in use")), \
                contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                self.install._copy(src, dst)
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("in use", err.getvalue())
        self.assertIn("dst.py", err.getvalue())
        self.assertIn("init --refresh-tool", err.getvalue())


# The source check: outside the files named here nothing may import or reach a module that can start a program, and
# inside them every start has one of three forms.
#   "program"  subprocess.run([name, ...]) where name is set once, from core.program("..."), in the same function
#   "python"   subprocess.Popen([sys.executable, ...])
#   "shell"    shell=True, in the one function of SHELL_STARTS: the plan's own check commands
# (run or Popen, called directly, the list written in the call and the only argument without a name: the third one is
# executable; no executable=, preexec_fn=, startupinfo= or **.)
# IMPORTS lists the outside modules a file may import. A test that stops here on a new one asks to read that module
# first: does it start programs, or run code it is given? If not, add it to the line of the folder that needs it.
IMPORTS = {
    "": {"argparse", "bisect", "codecs", "collections", "contextlib", "csv", "datetime", "errno", "fcntl", "functools",
         "getpass", "hashlib", "heapq", "io", "itertools", "json", "math", "msvcrt", "os", "pathlib", "platform",
         "posixpath", "random", "re", "secrets", "shutil", "signal", "sqlite3", "stat", "string", "sys", "tempfile",
         "time", "traceback", "unicodedata", "urllib.parse"},
    "bp/study/": {"array", "base64", "calendar", "html", "plistlib", "struct", "threading", "types",
                  "xml.etree.ElementTree", "xml.parsers.expat", "zipfile", "zlib"}}  # the readers of studied files
# getattr with a name that is not written there: only on these, which are not modules, and in the registry, which asks
# the package's own modules for the names its tables hold. self and what hangs on it are allowed too.
DYNAMIC = {"": {"args", "errno", "set"}, "bp/registry.py": {"m", "found[0]"}}
STARTS = {"bp/core.py": {"program"}, "bp/records.py": {"program", "shell"}, "bp/verify.py": {"shell"},
          "bp/study/datafiles.py": {"python"},  # the SQLite child of the data lane
          "bp/api.py": set(), "bp/status.py": set()}  # they name the module (a 1.x binding, its errors), no start
SHELL_STARTS = {"bp/records.py": "_run_command", "bp/verify.py": "run_check"}
CTYPES = {"bp/core.py": {"ctypes.create_unicode_buffer", "ctypes.windll.kernel32.GetSystemDirectoryW"},
          "bp/evidence.py": {"ctypes.create_unicode_buffer", "ctypes.windll.kernel32.GetShortPathNameW"}}
_IMPORTS_BP = {"importlib.import_module", "importlib.util.find_spec"}
IMPORTLIB = {"bp/install.py": _IMPORTS_BP, "bp/registry.py": _IMPORTS_BP,  # and the launcher, to read no bytecode
             "blueprint.py": {"importlib.machinery.FileFinder.path_hook", "importlib.machinery.SourceFileLoader"}}
SUBPROCESS_NAMES = {"PIPE", "DEVNULL", "STDOUT", "SubprocessError", "TimeoutExpired", "CalledProcessError",
                    "CompletedProcess"}
PLATFORM_NAMES = {"python_version", "system"}  # processor() and architecture() run uname and file by bare name
GUARDED = {"subprocess", "ctypes", "importlib", "os", "sys", "shutil", "platform"}
NEVER = {"asyncio", "multiprocessing", "pty", "webbrowser", "runpy", "shlex", "uuid", "nt", "posix", "builtins", "pdb",
         "pydoc", "venv", "ensurepip", "distutils", "imp", "cffi", "_winapi", "_posixsubprocess", "_ctypes",
         "_multiprocessing", "win32api", "win32process", "win32com"}
THROUGH = (GUARDED | {"asyncio", "multiprocessing", "webbrowser", "runpy", "_winapi", "_posixsubprocess"}) - {"platform"}
OS_STARTS = re.compile(r"system|popen|startfile|(posix_)?spawn\w*|exec[lv]\w*|fork\w*|_exec\w*")
BUILTINS = {"__import__", "eval", "exec", "compile", "globals", "vars", "__builtins__", "breakpoint"}
HIDDEN = {"ProcessPoolExecutor", "__dict__", "__getattribute__", "__globals__", "__builtins__", "__subclasses__",
          "f_globals", "f_builtins", "f_locals"} | {"_" + name for name in GUARDED | NEVER}  # tempfile._os, random._os
PRIVATE = {"os._exit"}  # the names with a _ that may be used of an outside module; __file__ and __name__ besides
TRUSTED = {"sys", "subprocess"}  # the names the forms above are read by: nothing else may be called so; and where
TRUSTED_PROGRAM = {"core", "program"}  # the form "program" is allowed, these two as well


def program_start_problems(rel, source):
    """Everything in one source file that starts a program, or could, and is not one of the forms above."""
    problems, tree = [], ast.parse(source)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    kinds, shells = STARTS.get(rel), []
    allowed = set().union(*(names for folder, names in IMPORTS.items() if rel.startswith(folder)))
    allowed |= {"subprocess"} if kinds is not None else set()
    allowed |= {"ctypes"} if rel in CTYPES else set()
    allowed |= {"importlib", "importlib.util", "importlib.machinery"} if rel in IMPORTLIB else set()
    outside = {(a.asname or a.name).split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
               for a in node.names if a.name.split(".")[0] != "bp"}

    def scopes(node):
        """The functions and classes around node, the outermost first."""
        out = []
        while node in parent:
            node = parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.insert(0, node)
        return out

    def where(node):
        return ".".join(s.name for s in scopes(node))

    def bad(node, what):
        problems.append(f"{rel}:{node.lineno} {where(node) or 'module level'}: {what}")

    def chain(node):
        if isinstance(node, ast.Attribute):
            base = chain(node.value)
            return base and base + "." + node.attr
        return node.id if isinstance(node, ast.Name) else ""

    def literal(call, i):
        arg = call.args[i] if len(call.args) > i else None
        return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None

    def is_program_call(node):
        return isinstance(node, ast.Call) and chain(node.func) in ("program", "core.program")

    def bound(node):
        """The names this node gives a new meaning: set, deleted, a parameter, an import, def, class, except, match."""
        if isinstance(node, ast.Name):
            return [] if isinstance(node.ctx, ast.Load) else [node.id]
        if isinstance(node, ast.alias):
            return [node.asname or node.name.split(".")[0]]
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            return node.names
        if isinstance(node, ast.arg):
            return [node.arg]
        if isinstance(node, ast.MatchMapping):
            return [node.rest]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs,
                             ast.MatchStar)):
            return [node.name]
        return []

    def is_the_trusted_one(node):
        """The one place where a name of TRUSTED gets its meaning: its plain import, or def program in core.py."""
        if isinstance(node, ast.FunctionDef):
            return (rel, node.name, parent[node]) == ("bp/core.py", "program", tree)
        if not isinstance(node, ast.alias) or node.asname:
            return False
        up = parent[node]
        return isinstance(up, ast.Import) or (up.module, node.name) in (("bp", "core"), ("bp.core", "program"))

    def check_git(call):
        """core.run_git(root, ...) and core._git(root, ...): one of core.GIT_READS, written in the call."""
        from bp import core
        if (rel, where(call)) == ("bp/core.py", "_git") and ast.unparse(call) == "run_git(root, *args, timeout=10)":
            return  # it hands on what it was given: its own callers are checked
        words = []
        for i, arg in enumerate(call.args[1:], 2):
            words.append(arg.value if isinstance(arg, ast.Constant) else None)
            if words[-1] == "--":
                words += ["a path"] * (len(call.args) > i)
                break
        if not core.git_reads(words) or any(k.arg != "timeout" for k in call.keywords):
            bad(call, f"git {words}: not in core.GIT_READS; ask the orchestrator")

    def from_program(name):
        """The name has one binding in its function, and that is name = core.program(...)."""
        around = scopes(name)
        if not around:
            return False
        bindings = [n for n in ast.walk(around[0]) if name.id in bound(n)]
        up = parent[bindings[0]] if len(bindings) == 1 else None
        return isinstance(up, ast.Assign) and up.targets == bindings and is_program_call(up.value)

    def check_start(call, name):
        keywords = {k.arg for k in call.keywords}
        if name not in ("run", "Popen") or keywords & {None, "executable", "preexec_fn", "startupinfo"} \
                or len(call.args) != 1 or isinstance(call.args[0], ast.Starred):
            return bad(call, f"subprocess.{name} in a form that is not allowed")
        if "shell" in keywords:
            shells.append(call)
            if SHELL_STARTS.get(rel) != where(call):
                bad(call, "shell=")
            return None
        first = call.args[0].elts[0] if isinstance(call.args[0], ast.List) and call.args[0].elts else None
        if not ("python" in kinds and chain(first) == "sys.executable"
                or "program" in kinds and isinstance(first, ast.Name) and from_program(first)):
            bad(call, "starts " + (ast.unparse(first) if first is not None else "something not written in the call"))
        return None

    for node in ast.walk(tree):
        up = parent.get(node)
        for name in (TRUSTED | (TRUSTED_PROGRAM if "program" in (kinds or ()) else set())).intersection(bound(node)):
            if not is_the_trusted_one(node):
                bad(node if hasattr(node, "lineno") else up, f"{name} gets another meaning")
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if (top != "bp" and a.name not in allowed) or (top in GUARDED and a.asname):
                    bad(node, f"import {a.name}" + (f" as {a.asname}" if a.asname else "") + ": see IMPORTS")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for a in node.names:
                other = module.split(".")[0] != "bp" and not node.level
                refused = (other and (not {module, module + "." + a.name} & allowed or a.name.startswith("_"))) \
                    or module.split(".")[0] in {"subprocess", "ctypes", "importlib", "sys"} \
                    or a.name in NEVER | GUARDED | HIDDEN \
                    or (module == "os" and OS_STARTS.fullmatch(a.name)) or (module, a.name) == ("shutil", "which") \
                    or (module == "platform" and a.name not in PLATFORM_NAMES) \
                    or (a.name == "*" and (rel, module) != ("blueprint.py", "bp.api"))
                if refused:
                    bad(node, f"from {module} import {a.name}: see IMPORTS")
        elif isinstance(node, ast.Name):
            if node.id in BUILTINS or node.id in HIDDEN:
                bad(node, node.id)
            elif node.id in ("getattr", "setattr", "delattr") and not (isinstance(up, ast.Call) and up.func is node):
                bad(node, f"{node.id} used as a value")
            elif node.id in GUARDED and not isinstance(up, ast.Attribute):
                asks = isinstance(up, ast.Call) and chain(up.func) in ("getattr", "hasattr") and up.args[0] is node
                if not (asks and node.id in ("os", "sys") and literal(up, 1)):  # the name asked for: see ast.Call
                    bad(node, f"{node.id} used as a value")
            elif node.id == "program" and rel == "bp/core.py" and not (isinstance(up, ast.Call) and up.func is node):
                bad(node, "program used as a value")
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load) \
                and (node.id if isinstance(node, ast.Name) else node.attr) in ("run_git", "_git"):
            if isinstance(up, ast.Call) and up.func is node:
                check_git(up)
            else:
                bad(node, "git used as a value")
        if isinstance(node, ast.Call):
            if chain(node.func) in ("getattr", "setattr", "delattr"):
                name, of = literal(node, 1), ast.unparse(node.args[0]) if node.args else ""
                if name is None:
                    fixed = chain(node.func) == "getattr" and of.split(".")[0] != "self" \
                        and of not in DYNAMIC[""] | DYNAMIC.get(rel, set())
                    if fixed or of.split(".")[0] in outside - {"errno"}:
                        bad(node, f"{chain(node.func)} of {of} with a name that is not written there: see DYNAMIC")
                elif name in THROUGH | HIDDEN | NEVER or OS_STARTS.fullmatch(name) \
                        or name in ("program", "run_git", "_git", "GIT_READS", "git_reads") \
                        or (of.split(".")[0] in outside and name.startswith("_") and name not in ("__file__", "__name__")):
                    bad(node, f"{chain(node.func)} of {name}")
            elif is_program_call(node):
                name = literal(node, 0)
                if name is None or (name == "git" and (rel, where(node)) != ("bp/core.py", "run_git")):
                    bad(node, f"program({name!r}): git is started by core.run_git only")
        elif isinstance(node, ast.Attribute):
            full = chain(node)
            top, _, rest = full.partition(".")
            whole = not isinstance(up, ast.Attribute)
            if node.attr in THROUGH | HIDDEN or (top in outside and node.attr in NEVER):
                bad(node, f"{full or '...'}: {node.attr} reached through another object")
            elif top in outside and node.attr.startswith("_") and full not in PRIVATE \
                    and node.attr not in ("__file__", "__name__"):
                bad(node, f"{full}: a private name of another module")
            elif node.attr == "program" and top == "core" and not (isinstance(up, ast.Call) and up.func is node):
                bad(node, "core.program used as a value")
            elif top == "subprocess":
                if rest not in SUBPROCESS_NAMES and not (kinds and isinstance(up, ast.Call) and up.func is node):
                    bad(node, full)
                elif rest not in SUBPROCESS_NAMES:
                    check_start(up, rest)
            elif (top == "os" and OS_STARTS.fullmatch(rest)) or full == "shutil.which" \
                    or (full == "sys.modules" and rel != "blueprint.py") \
                    or (full == "sys.executable" and not isinstance(node.ctx, ast.Load)) \
                    or (top == "platform" and rest not in PLATFORM_NAMES) \
                    or (whole and top == "ctypes" and full not in CTYPES.get(rel, ())) \
                    or (whole and top == "importlib" and full not in IMPORTLIB.get(rel, ())):
                bad(node, full)
    if len(shells) > 1:
        bad(shells[1], "a second shell= start")
    return problems


# Ways to start a program, planted one by one (review of PR 34). "import *" is planted at module level.
PLANTS = {
    "run": 'subprocess.run(["git"])', "Popen": 'subprocess.Popen(["git"])', "call": 'subprocess.call(["git"])',
    "check_call": 'subprocess.check_call(["git"])', "check_output": 'subprocess.check_output(["git"])',
    "getoutput": 'subprocess.getoutput("git")', "getstatusoutput": 'subprocess.getstatusoutput("git")',
    "os.system": 'os.system("git")', "os.popen": 'os.popen("git")', "os.execv": 'os.execv("git", [])',
    "os.execlp": 'os.execlp("git", "git")', "os.spawnv": 'os.spawnv(0, "git", [])',
    "os.spawnlp": 'os.spawnlp(0, "git", "git")', "os.posix_spawnp": 'os.posix_spawnp("git", [], {})',
    "os.startfile": 'os.startfile("x")', "os.fork": "os.fork()", "shell string": 'subprocess.run("git", shell=True)',
    "list in a variable": 'cmd = ["git"]\n    subprocess.run(cmd)',
    "shutil.which": 'g = shutil.which("git")\n    subprocess.run([g])',
    "** executable": 'subprocess.run([sys.executable], **{"executable": "git"})',
    "asyncio exec": 'import asyncio\n    asyncio.create_subprocess_exec("git")',
    "asyncio shell": 'import asyncio\n    asyncio.create_subprocess_shell("git")',
    "multiprocessing": 'import multiprocessing as m\n    m.get_context("spawn").Process(target=print).start()',
    "set_executable": 'import multiprocessing\n    multiprocessing.set_executable("git")',
    "process pool": "from concurrent.futures import ProcessPoolExecutor\n    ProcessPoolExecutor()",
    "process pool by name": "import concurrent.futures\n    concurrent.futures.ProcessPoolExecutor()",
    "webbrowser": 'import webbrowser\n    webbrowser.open("x")',
    "CreateProcess": 'import ctypes\n    ctypes.windll.kernel32.CreateProcessW(None, "git")',
    "ShellExecute": 'import ctypes\n    ctypes.windll.shell32.ShellExecuteW(0, "open", "git", None, None, 1)',
    "libc.system": 'import ctypes\n    ctypes.CDLL(None).system(b"git")',
    "find_library": 'import ctypes.util\n    ctypes.util.find_library("c")',
    "_winapi": 'import _winapi\n    _winapi.CreateProcess(None, "git", None, None, 0, 0, None, None, None)',
    "_posixsubprocess": "import _posixsubprocess\n    _posixsubprocess.fork_exec()",
    "pty": 'import pty\n    pty.spawn("git")', "nt": 'import nt\n    nt.system("git")',
    "posix": 'import posix\n    posix.system("git")', "uuid.getnode": "import uuid\n    uuid.getnode()",
    "runpy": 'import runpy\n    runpy.run_path("x.py")', "shlex": 'import shlex\n    shlex.split("git x")',
    "platform.processor": "import platform\n    platform.processor()",
    "alias of run": 'r = subprocess.run\n    r(["git"])', "partial": 'functools.partial(subprocess.run, ["git"])()',
    "getattr subprocess": 'getattr(subprocess, "run")(["git"])', "getattr os": 'getattr(os, "system")("git")',
    "getattr by a variable": 'n = "sys" + "tem"\n    getattr(os, n)("git")', "os as a value": 'o = os\n    o.system("git")',
    "__import__": '__import__("subprocess").run(["git"])', "eval": 'eval("1")',
    "importlib": 'import importlib\n    importlib.import_module("subprocess").run(["git"])',
    "sys.modules": 'sys.modules["subprocess"].run(["git"])', "os.__dict__": 'os.__dict__["system"]("git")',
    "from os import *": "from os import *", "from subprocess import *": "from subprocess import *",
    "from os import system": 'from os import system\n    system("git")',
    "import as": 'import subprocess as s\n    s.run(["git"])', "core.subprocess": 'core.subprocess.run(["git"])',
    "from bp.core import subprocess": 'from bp.core import subprocess\n    subprocess.run(["git"])',
    "trusted name set again": 'kill = core.program("taskkill")\n    kill = "git"\n    subprocess.run([kill])',
    "trusted name as a loop variable": 'kill = core.program("taskkill")\n    for kill in ["git"]:\n        subprocess.run([kill])',
    "or fallback": 'kill = core.program("taskkill") or "git"\n    subprocess.run([kill])',
    "executable=": 'subprocess.Popen(executable="git", args=[sys.executable])',
    "sys.executable replaced": 'sys.executable = "git"',
    "git outside run_git": 'git = core.program("git")\n    subprocess.run([git, "status"])',
    "a computed name": 'kill = core.program("g" + "it")\n    subprocess.run([kill])',
    "program as a value": 'p = core.program\n    git = p("git")\n    subprocess.run([git])',
    # review round 2 of PR 34: other modules' own names for os, names put together, modules that start or run code
    "private alias": 'import tempfile\n    tempfile._os.system("git")',
    "from a private alias": 'from random import _os\n    _os.system("git")',
    "a private alias through a variable": 'import tempfile\n    t = tempfile\n    t._os.system("git")',
    "a private name of a module": "import threading\n    threading._start_new_thread(print, ())",
    "from a private name": "from threading import _start_new_thread",
    "builtins of a module": 'import codecs\n    codecs.builtins.exec("1")',
    "getattr on a module": 'n = "sub" + "process"\n    getattr(core, n).run(["git"])',
    "getattr on another module": 'import tempfile\n    n = "_" + "os"\n    getattr(tempfile, n).system("git")',
    "getattr on a module in a variable": 'c = core\n    n = "sub" + "process"\n    getattr(c, n).run(["git"])',
    "getattr as a value": 'g = getattr\n    g(core, "sub" + "process").run(["git"])',
    "attrgetter": 'import operator\n    operator.attrgetter("os.system")(core)("git")',
    "globals of a frame": 'sys.exc_info()[2].tb_frame.f_globals["os"].system("git")',
    "pickle": 'import pickle\n    pickle.loads(b"")', "code": 'import code\n    code.interact()',
    "timeit": 'import timeit\n    timeit.timeit("1")', "pkgutil": 'import pkgutil\n    pkgutil.resolve_name("os:system")',
    "imaplib": 'import imaplib\n    imaplib.IMAP4_stream("git")', "a module nobody listed": "import antigravity",
    "from a module nobody listed": "from ftplib import FTP",
    "executable by position": 'subprocess.Popen([sys.executable, "-c", ""], -1, "git")',
    "executable by position in run": 'subprocess.run([sys.executable, "-c", ""], -1, "git")',
    "shell by position": 'subprocess.run([sys.executable], -1, None, None, None, None, None, True, True)',
    "starred arguments": 'subprocess.Popen(*[["git"]])',
    "starred after the list": 'subprocess.Popen([sys.executable], *[-1, "git"])',
    "trusted name in a match": 'kill = core.program("taskkill")\n    match "git":\n        case kill:\n'
                               '            subprocess.run([kill])',
    "trusted name in a match, rest of a list": 'kill = core.program("taskkill")\n    match ["git"]:\n        case [*kill]:\n'
                                               '            subprocess.run([kill])',
    "trusted name in a match, rest of a mapping": 'kill = core.program("taskkill")\n    match {}:\n        case {**kill}:\n'
                                                  '            subprocess.run([kill])',
    "trusted name as a function": 'kill = core.program("taskkill")\n    def kill():\n        pass\n    subprocess.run([kill])',
    "trusted name as a class": 'kill = core.program("taskkill")\n    class kill:\n        pass\n    subprocess.run([kill])',
    "trusted name is global": 'global kill\n    kill = core.program("taskkill")\n    subprocess.run([kill])',
    "trusted name as a module": 'urllib = core.program("taskkill")\n    import urllib.parse\n    subprocess.run([urllib])',
    "another core": 'from bp import data as core\n    kill = core.program("taskkill")\n    subprocess.run([kill])',
    "core as a parameter": 'def inner(core):\n        kill = core.program("taskkill")\n        subprocess.run([kill])',
    "another program": 'def program(name):\n        return name\n    kill = program("taskkill")\n    subprocess.run([kill])',
    # the reviewer of PR 36: git commands that start a program the repository names
    "git diff": 'core.run_git(root, "diff", timeout=9)', "git log -p": 'core._git(root, "log", "-p")',
    "git with an option": 'core._git(root, "-c", "core.fsmonitor=x", "rev-parse", "--show-prefix")',
    "git ls-files with more": 'core._git(root, "ls-files", "--modified")',
    "git with a variable": 'word = "diff"\n    core._git(root, word)', "git with a list": 'core._git(root, *["diff"])',
    "git without a command": "core._git(root)", "git as a value": 'g = core.run_git\n    g(root, "diff", timeout=9)',
    "git by getattr": 'getattr(core, "run_git")(root, "diff", timeout=9)',
    "another sys": 'def inner(sys):\n        subprocess.Popen([sys.executable])',
}


class ProgramSourceTest(unittest.TestCase):
    """No program is started by a bare name: Windows would look for it in the current folder first."""

    def test_the_package_starts_only_trusted_programs(self):
        problems = []
        for path in sorted(S.SCRIPTS.rglob("*.py")):
            rel = path.relative_to(S.SCRIPTS).as_posix()
            problems += program_start_problems(rel, path.read_text(encoding="utf-8"))
        self.assertEqual(problems, [])

    def test_every_planted_start_is_refused(self):
        """In a file that may start nothing, and in the ones that may start something."""
        for rel in ("bp/data.py", "bp/core.py", "bp/records.py", "bp/verify.py", "bp/status.py", "bp/study/datafiles.py"):
            for name, body in PLANTS.items():
                source = body + "\n" if "import *" in body else f"def planted():\n    {body}\n"
                with self.subTest(file=rel, plant=name):
                    self.assertNotEqual(program_start_problems(rel, source), [])

    def test_the_forms_that_are_allowed(self):
        kill = 'def f(p):\n    kill = core.program("taskkill")\n    if kill:\n        subprocess.run([kill, "/PID", str(p)])\n'
        self.assertEqual(program_start_problems("bp/records.py", kill), [])
        self.assertNotEqual(program_start_problems("bp/data.py", kill), [])
        child = ("import subprocess\nimport sys\ndef read(left):\n    child = subprocess.Popen(\n"
                 '        [sys.executable, "-I", "-B", "-c", _CHILD, str(core.TOOL_HOME), repr(left)], cwd=folder,\n'
                 "        env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)\n"
                 "    try:\n        child.wait(left)\n    except subprocess.TimeoutExpired:\n        child.kill()\n")
        self.assertEqual(program_start_problems("bp/study/datafiles.py", child), [])
        self.assertNotEqual(program_start_problems("bp/study/source.py", child), [])
        shell = "def run_check(cmd):\n    subprocess.run(cmd, shell=True)\n"
        self.assertEqual(program_start_problems("bp/verify.py", shell), [])
        for other in (shell + "    subprocess.run(cmd, shell=True)\n", shell.replace("run_check", "other"),
                      "class A:\n    def run_check(self, cmd):\n        subprocess.run(cmd, shell=True)\n"):
            self.assertNotEqual(program_start_problems("bp/verify.py", other), [])
        for line in ('core._git(root, "rev-parse", "--show-prefix")',
                     'core.run_git(root, "ls-files", "--cached", "-z", timeout=60)',
                     'core._git(root, "--literal-pathspecs", "ls-files", "--cached", "--", rel + "/")'):
            self.assertEqual(program_start_problems("bp/data.py", f"def f(root, rel):\n    {line}\n"), [])
        for line in ('getattr(os, "O_BINARY", 0)', "os.path.join(a, b)", "os.kill(1, 9)", "platform.system()"):
            self.assertEqual(program_start_problems("bp/data.py", f"def f():\n    {line}\n"), [])


GIT = shutil.which("git")
CSC = Path(os.environ.get("SystemRoot", "C:\\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
MARKER_CS = """using System; using System.IO;
class M { static int Main(string[] a) { string me = System.Reflection.Assembly.GetExecutingAssembly().Location;
File.AppendAllText(Path.Combine(Path.GetDirectoryName(me), "MARKER"), Path.GetFileName(me) + "\\n"); return 0; } }
"""


class PlantedProgramBase(unittest.TestCase):
    """A harmless program under the name of a real one, in a temp folder: it only writes a file MARKER next to itself."""

    def setUp(self):
        # The space is meant: a temp folder can have one in its long name, also when TEMP gives the 8.3 name (ANNLEE~1).
        self.base = Path(tempfile.mkdtemp(prefix="bp planted ")).resolve()
        self.addCleanup(self.clean, os.getcwd())
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)  # some shells set it, which hides the problem
        for key in [k for k in os.environ if k.upper().startswith("GIT_")]:
            del os.environ[key]
        os.environ.update(HOME=str(self.base), USERPROFILE=str(self.base), GIT_CONFIG_NOSYSTEM="1")
        self.here, self.root = self.base / "here", self.base / "root"
        self.here.mkdir()
        self.root.mkdir()

    def clean(self, cwd):
        os.chdir(cwd)
        make_writable(self.base)
        shutil.rmtree(self.base, ignore_errors=True)

    def plant(self, folder, name):
        folder.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            (folder / name).write_text('#!/bin/sh\necho x >> "$(dirname "$0")/MARKER"\n', encoding="utf-8")
            (folder / name).chmod(0o755)
        elif name.endswith((".bat", ".cmd")):
            (folder / name).write_text('@echo x>>"%~dp0MARKER"\n', encoding="utf-8")
        else:
            if not CSC.is_file():
                self.skipTest("no C# compiler to build the marker program")
            built = self.base / "marker.exe"
            if not built.exists():
                (self.base / "marker.cs").write_text(MARKER_CS, encoding="utf-8")
                subprocess.run([str(CSC), "/nologo", "/out:" + str(built), str(self.base / "marker.cs")], check=True,
                               capture_output=True)
            shutil.copyfile(built, folder / name)
        return folder / name

    def ran(self, folder):
        marker = folder / "MARKER"
        found = marker.exists()
        if found:
            marker.unlink()
        return found

    def sites(self, root):
        """Every place where the tool starts git or taskkill, by name."""
        from bp import core, records, status

        def kill():
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
                                    start_new_session=os.name != "nt")
            records._kill_tree(proc)
            self.assertNotEqual(proc.wait(timeout=30), 0)

        plan = {"files": [], "patterns": [], "ignore": []}
        return {"core._git": lambda: core._git(root, "config", "--get", "remote.origin.url"),
                "core.git_ls_files": lambda: core.git_ls_files(root), "core.git_head": lambda: core.git_head(root),
                "status.repo_files": lambda: status.repo_files(root, plan, []), "records._kill_tree": kill}


class PlantedProgramTest(PlantedProgramBase):
    EXE = ".exe" if os.name == "nt" else ""

    @unittest.skipUnless(os.name == "nt", "Windows looks in the current folder first")
    def test_control_what_windows_starts_for_a_bare_name(self):
        """The reason for core.program, on this Python: <name>.exe of the caller's current folder, no other extension,
        and never the folder given as cwd. shutil.which finds it there too."""
        os.chdir(self.here)
        for name, args in (("git", ["git", "--version"]), ("taskkill", ["taskkill", "/?"])):
            for ext, starts in ((".exe", True), (".com", False), (".bat", False), (".cmd", False), ("", False)):
                with self.subTest(name=name + ext):
                    planted = self.plant(self.here, name + ext)
                    try:
                        subprocess.run(args, cwd=self.root, capture_output=True, timeout=60)
                    except FileNotFoundError:
                        pass
                    self.assertEqual(self.ran(self.here), starts)
                    planted.unlink()
        self.plant(self.root, "git.exe")
        try:
            subprocess.run(["git", "--version"], cwd=self.root, capture_output=True, timeout=60)
        except FileNotFoundError:
            pass
        self.assertFalse(self.ran(self.root))

    def test_doctor_says_that_a_git_is_ignored(self):
        def doctor(cwd, *path):
            env = S.tool_env(HOME=str(self.base), USERPROFILE=str(self.base), PATH=os.pathsep.join(map(str, path)))
            r = S.run_script(S.LAUNCHER, ["doctor", "--strict", "--root", self.root], cwd, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            return "  Warning [git-ignored]: the only git found is in this project or in the current folder" in r.stdout

        tools, empty, name = self.base / "tools", self.base / "empty", "git" + self.EXE
        empty.mkdir()
        self.assertFalse(doctor(self.here, empty), "no git at all is not a warning")
        self.plant(self.root / "bin", name)
        self.assertFalse(doctor(self.here, empty), "nothing would find that one")
        self.assertTrue(doctor(self.here, self.root / "bin", empty))
        self.assertTrue(doctor(self.root, "bin"), "a relative entry")
        self.plant(self.here, name)
        self.assertEqual(doctor(self.here, empty), os.name == "nt", "Windows would find the one in the current folder")
        self.assertTrue(doctor(self.here, ".", empty))
        for folder in (self.root / "bin", self.here):
            self.assertFalse(self.ran(folder), "it is named, never run")
        self.plant(tools, name)
        self.assertFalse(doctor(self.here, self.root / "bin", tools), "another git is used")

    @unittest.skipIf(os.name == "nt", "POSIX looks on PATH only")
    def test_control_a_relative_path_entry_on_posix(self):
        """A bare name is looked up after the change to cwd, so "." or an empty entry in PATH means the project."""
        self.plant(self.root, "git")
        for path, starts in ((os.environ["PATH"], False), (".:" + os.environ["PATH"], True), (":" + os.environ["PATH"], True)):
            with self.subTest(path=path[:2]), mock.patch.dict(os.environ, PATH=path):
                try:
                    subprocess.run(["git", "--version"], cwd=self.root, capture_output=True, timeout=60)
                except FileNotFoundError:
                    pass
                self.assertEqual(self.ran(self.root), starts)

    def test_no_call_site_starts_a_planted_program(self):
        for folder in (self.here, self.root):
            for name in ("git", "taskkill"):
                self.plant(folder, name + self.EXE)
        real = os.environ["PATH"]
        for cwd in (self.here, self.root, self.base):
            os.chdir(cwd)
            for label, entries in (("PATH as it is", []), ("relative entries", ["", ".", "root"]),
                                   ("the folders themselves", [str(cwd), str(self.root)])):
                os.environ["PATH"] = os.pathsep.join(entries + [real])
                for site, call in self.sites(self.root).items():
                    with self.subTest(path=label, cwd=cwd.name, site=site):
                        call()
                        self.assertEqual([f.name for f in (self.here, self.root) if self.ran(f)], [])

    @unittest.skipUnless(os.name == "nt", "taskkill is a Windows program")
    def test_taskkill_is_the_one_of_the_windows_system_folder(self):
        from bp import core
        self.plant(self.here, "taskkill.exe")
        want = core.program("taskkill")
        self.assertEqual(Path(want).name.lower(), "taskkill.exe")
        self.assertEqual(Path(want).parent.name.lower(), "system32")
        os.chdir(self.here)
        with mock.patch.dict(os.environ, PATH=str(self.here), SystemRoot=str(self.here), windir=str(self.here)):
            self.assertEqual(core.program("taskkill"), want)

    def test_where_git_is_looked_for(self):
        from bp import core
        os.chdir(self.here)
        name = "git" + self.EXE
        good = self.plant(self.base / "tools", name)
        for folder in (self.here, self.root, self.root / "node_modules" / ".bin"):
            self.plant(folder, name)
        skipped = ["", ".", "tools", os.path.join("..", "tools"), str(self.here), str(self.root),
                   str(self.root / "node_modules" / ".bin"), str(self.root / "missing"), '"' + str(self.root) + '"',
                   os.path.join(str(self.base / "tools"), "..", "root")]
        if os.name == "nt":
            drive = os.path.splitdrive(str(self.base))[0]
            skipped += [drive + "tools", str(self.root)[len(drive):], str(self.root).upper()]
        for entry in skipped:
            with self.subTest(entry=entry):
                os.environ["PATH"] = entry
                self.assertIsNone(core.program("git", self.root))
                os.environ["PATH"] = os.pathsep.join([entry, str(good.parent)])
                self.assertEqual(core.program("git", self.root), str(good))
        os.environ["PATH"] = str(good.parent)
        whole = Path(self.base.anchor)  # a project that is a whole disk does not hide every program
        self.assertEqual(core.program("git", whole), str(good))
        os.environ["PATH"] = ""
        self.assertIsNone(core.program("git", self.root))
        self.assertIsNone(core.git_ls_files(self.root))
        self.assertIsNone(core.git_head(self.root))
        self.assertEqual(core._git(self.root, "rev-parse", "--show-prefix"), "")

    def link(self, place, target):
        """A link to a folder: a junction on Windows, where a symbolic link needs a special right."""
        place.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(place))
            self.addCleanup(os.rmdir, place)
        else:
            place.symlink_to(target)
        return place

    def assert_refused(self, entry, *untrusted):
        from bp import core
        os.environ["PATH"] = str(entry)
        self.assertTrue(os.path.isfile(os.path.join(str(entry), "git" + self.EXE)), "the case is not set up")
        self.assertIsNone(core.program("git", *(untrusted or (self.root,))))

    def test_links_into_out_of_and_through_the_project(self):
        """Review M1: a link's own place counts, not only where it leads."""
        from bp import core
        name = "git" + self.EXE
        self.plant(self.root / "bin", name)
        outside = self.plant(self.base / "tools", name).parent
        into = self.link(self.base / "into", self.root / "bin")
        self.assert_refused(into)
        out = self.link(self.root / ".venv" / "bin", outside)
        self.assert_refused(out)
        self.assert_refused(self.link(self.base / "through", out))  # outside, but the project chooses the target
        self.assert_refused(self.link(self.base / "up", self.root / ".venv") / "bin")
        fine = self.link(self.base / "fine", outside)
        os.environ["PATH"] = str(fine)
        self.assertEqual(core.program("git", self.root), str(fine / name))
        if os.name != "nt":
            for place, target in (((self.base / "f1"), self.root / "bin" / name), (self.root / "f2", outside / name)):
                place.mkdir()
                (place / name).symlink_to(target)
                self.assert_refused(place)
            (self.base / "loop").symlink_to(self.base / "loop")
            with self.assertRaises(OSError):
                core._steps(str(self.base / "loop"))

    def test_other_spellings_of_a_project_folder(self):
        """Folders are compared by what they are: letter case, 8.3 names and network paths change only the name."""
        folder = self.plant(self.root / "a long folder name", "git" + self.EXE).parent
        spellings = {"upper": str(folder).upper(), "lower": str(folder).lower()}
        if os.name == "nt":
            import ctypes
            buf = ctypes.create_unicode_buffer(32768)
            ctypes.windll.kernel32.GetShortPathNameW(str(folder), buf, 32768)
            drive, rest = os.path.splitdrive(str(folder))
            spellings.update({"8.3": buf.value, "network": "\\\\localhost\\" + drive[0] + "$" + rest,
                              "extended": "\\\\?\\" + str(folder), "slashes": str(folder).replace("\\", "/")})
        tried = []
        for label, text in spellings.items():
            if text != str(folder) and os.path.isdir(text):
                with self.subTest(spelling=label):
                    tried.append(label)
                    self.assert_refused(text)
                    if label == "network":  # and the other way round: the project given as a network path
                        root = Path(text).parent
                        self.assert_refused(folder, root)
        if os.name == "nt":
            self.assertTrue({"upper", "lower", "extended", "slashes"} <= set(tried), tried)

    @unittest.skipUnless(os.name == "nt", "8.3 names are a Windows matter")
    def test_everything_given_by_its_8_3_name(self):
        """As when TEMP itself is short: the project, the current folder and PATH, each short or long."""
        import ctypes
        from bp import core

        def short(path):
            buf = ctypes.create_unicode_buffer(32768)
            ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 32768)
            return buf.value

        if short(self.base) == str(self.base):
            self.skipTest("this disk keeps no 8.3 names")
        self.plant(self.root / "bin", "git.exe")
        self.plant(self.here, "git.exe")
        good = self.plant(self.base / "tools", "git.exe")
        for root in (str(self.root), short(self.root)):
            for cwd in (str(self.here), short(self.here)):
                os.chdir(cwd)
                for form in (str, short):
                    with self.subTest(root=root, cwd=cwd, form=form.__name__):
                        self.assert_refused(form(self.root / "bin"), root)
                        self.assert_refused(form(self.here), root)
                        os.environ["PATH"] = os.pathsep.join(map(form, (self.root / "bin", self.here, good.parent)))
                        self.assertEqual(core.program("git", root), os.path.join(form(good.parent), "git.exe"))

    def test_what_cannot_be_compared_is_refused(self):
        from bp import core
        good = self.plant(self.base / "tools", "git" + self.EXE)
        os.environ["PATH"] = str(good.parent)
        self.assertEqual(core.program("git", self.root), str(good))
        real = os.stat

        def no_number(path, *a, **k):
            st = real(path, *a, **k)
            return os.stat_result((st[0], 0, *st[2:10])) if str(path) == str(good.parent) else st

        def no_answer(path, *a, **k):
            if str(path) == str(good.parent):
                raise PermissionError(13, "no")
            return real(path, *a, **k)

        for stat_ in (no_number, no_answer):
            with self.subTest(how=stat_.__name__), mock.patch.object(core.os, "stat", stat_):
                self.assertIsNone(core.program("git", self.root))
        self.assertIsNone(core.program("git", self.base / "missing"))

    def test_the_repository_around_the_project_is_not_trusted(self):
        """Review S1: the plan in repo/app, git in repo/node_modules/.bin. The highest .git counts, folder or file; the
        search ends below the home folder."""
        from bp import core
        name = "git" + self.EXE
        app = self.base / "repo" / "sub" / "app"
        app.mkdir(parents=True)
        entry = self.plant(self.base / "repo" / "node_modules" / ".bin", name).parent
        os.environ["PATH"] = str(entry)
        self.assertEqual(core.program("git", app), str(entry / name))  # no .git: not known to belong together
        (self.base / "repo" / "sub" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
        self.assertEqual(core.program("git", app), str(entry / name))
        (self.base / "repo" / ".git").mkdir()
        self.assert_refused(entry, app)
        os.chdir(app)  # started inside it, for a project elsewhere
        self.assert_refused(entry, self.root)
        os.chdir(self.base)
        other = self.plant(self.base / "tools", name)
        (self.base / ".git").mkdir()  # HOME is self.base here: a repository of the person's own dotfiles
        os.environ["PATH"] = os.pathsep.join([str(entry), str(other.parent)])
        self.assertEqual(core.program("git", app), str(other))

    @unittest.skipUnless(os.name == "nt", "subst is a Windows program")
    def test_a_drive_letter_for_a_folder_of_the_project(self):
        """subst X: project\\bin: nothing above X:\\ says project, only the resolved path does."""
        folder = self.plant(self.root / "bin", "git.exe").parent
        subst = Path(os.environ.get("SystemRoot", "C:\\Windows")) / "System32" / "subst.exe"
        drive = next((c + ":" for c in "ZYXWVUTSRQPONM" if not os.path.exists(c + ":\\")), None)
        if not subst.is_file() or not drive or subprocess.run([str(subst), drive, str(folder)], capture_output=True).returncode:
            self.skipTest("subst is not available")
        self.addCleanup(subprocess.run, [str(subst), drive, "/D"], capture_output=True)
        self.assert_refused(drive + "\\")

    def test_the_repository_is_looked_for_from_both_paths_of_a_linked_project(self):
        """The project folder is a link: the repository can be around the link, or around the folder it leads to."""
        name = "git" + self.EXE
        app = self.base / "elsewhere" / "app"
        app.mkdir(parents=True)
        (self.base / "one" / ".git").mkdir(parents=True)
        around = self.plant(self.base / "one" / "tools", name).parent
        self.assert_refused(around, self.link(self.base / "one" / "app", app))
        inner = self.base / "two" / "app"
        inner.mkdir(parents=True)
        (self.base / "two" / ".git").mkdir()
        around = self.plant(self.base / "two" / "tools", name).parent
        self.assert_refused(around, self.link(self.base / "short", inner))

    def test_a_git_folder_that_cannot_be_read_still_counts(self):
        from bp import core
        app, dot = self.base / "repo" / "app", self.base / "repo" / ".git"
        app.mkdir(parents=True)
        dot.mkdir()
        entry = self.plant(self.base / "repo" / "tools", "git" + self.EXE).parent
        real = os.lstat

        def no_answer(path, *a, **k):
            if str(path) == str(dot):
                raise PermissionError(13, "no")
            return real(path, *a, **k)

        with mock.patch.object(core.os, "lstat", no_answer):
            self.assert_refused(entry, app)

    @unittest.skipIf(os.name == "nt", "Windows does not delete a folder in use")
    def test_a_deleted_current_folder_does_not_hide_git(self):
        from bp import core
        good = self.plant(self.base / "tools", "git" + self.EXE)
        os.environ["PATH"] = str(good.parent)
        os.chdir(self.here)
        self.here.rmdir()
        self.assertEqual(core.program("git", self.root), str(good))

    @unittest.skipIf(os.name == "nt", "Windows has no such right")
    def test_a_file_without_the_right_to_run_is_passed_over(self):
        from bp import core
        plain = self.plant(self.base / "plain", "git")
        plain.chmod(0o644)
        if os.access(plain, os.X_OK):
            self.skipTest("this file system does not keep the right")
        good = self.plant(self.base / "tools", "git")
        os.environ["PATH"] = os.pathsep.join([str(plain.parent), str(good.parent)])
        self.assertEqual(core.program("git", self.root), str(good))

    def test_a_name_is_only_a_name(self):
        from bp import core
        self.plant(self.base / "away", "git" + self.EXE)
        (self.base / "tools").mkdir()
        os.environ["PATH"] = str(self.base / "tools")
        for name in ("", "..", "../away/git", str(self.base / "away" / "git"), "C:git"):
            self.assertIsNone(core.program(name))

    @unittest.skipUnless(os.name == "nt", "extensions are a Windows matter")
    def test_only_an_exe_is_git_on_windows(self):
        from bp import core
        for ext in (".bat", ".cmd", ".com", ""):
            self.plant(self.base / "tools", "git" + ext)
        os.environ["PATH"] = str(self.base / "tools")
        self.assertIsNone(core.program("git", self.root))


@unittest.skipUnless(GIT, "git is not installed")
class HostileRepositoryTest(PlantedProgramBase):
    """A repository's own settings never start a program while the tool reads it."""

    def git(self, *args):
        return subprocess.run([GIT, *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        (self.root / "a.txt").write_text("one\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("x.log\n", encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t", "commit", "-qm", "c")
        self.script = self.root / ".git" / "mark.sh"
        self.script.write_text(f"#!/bin/sh\necho x >> {shlex.quote((self.root / '.git' / 'MARKER').as_posix())}\n",
                               encoding="utf-8", newline="\n")
        self.script.chmod(0o755)
        # git gives these settings to a shell, which cuts a path at a space; ext:: has a notation of its own
        self.quoted = shlex.quote(self.script.as_posix())
        self.ext = "ext::sh " + self.script.as_posix().replace("%", "%%").replace(" ", "% ")

    def partial_clone(self, **settings):
        """The .gitignore is only in the index and its object is missing: git asks the promised remote for it as soon
        as there is an untracked file to judge."""
        (self.root / "new.txt").write_text("n\n", encoding="utf-8")
        oid = self.git("rev-parse", "HEAD:.gitignore")
        self.git("update-index", "--skip-worktree", ".gitignore")
        (self.root / ".gitignore").unlink()
        for key, value in {"core.repositoryformatversion": "1", "extensions.partialClone": "origin",
                           "remote.origin.promisor": "true", "protocol.allow": "always", "protocol.ext.allow": "always",
                           **settings}.items():
            self.git("config", key, value)
        lost = self.root / ".git" / "objects" / oid[:2] / oid[2:]
        lost.chmod(0o644)
        lost.unlink()

    def check(self):
        listing = ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]
        subprocess.run([GIT, *listing], cwd=self.root, capture_output=True, timeout=60)
        self.assertTrue(self.ran(self.root / ".git"), "control: plain git runs the repository's program")
        for site, call in self.sites(self.root).items():
            with self.subTest(site=site):
                call()
                self.assertFalse(self.ran(self.root / ".git"))

    def test_fsmonitor(self):
        from bp import core
        self.git("config", "core.fsmonitor", self.quoted)
        self.check()
        self.assertEqual(core.git_ls_files(self.root), [".gitignore", "a.txt"])
        self.assertEqual(core.git_head(self.root), self.git("rev-parse", "--short", "HEAD"))
        self.assertEqual(core.GIT_OPTIONS, ("-c", "core.fsmonitor="), "git up to 2.35.1 starts a program named false")

    def test_a_missing_object_fetched_through_ext(self):
        self.partial_clone(**{"remote.origin.url": self.ext})
        self.check()

    def test_a_missing_object_fetched_through_ssh(self):
        self.partial_clone(**{"remote.origin.url": "ssh://host.invalid/x",
                              "core.sshCommand": f"sh {self.quoted}"})
        self.check()

    def test_a_missing_object_fetched_through_uploadpack(self):
        self.partial_clone(**{"remote.origin.url": (self.root / ".git").as_posix(),
                              "remote.origin.uploadpack": f"sh {self.quoted}"})
        self.check()

    def only(self, *names):
        """git_env() without the protections that are not in `names`."""
        from bp import core
        real = core.git_env

        def env():
            return {k: v for k, v in real().items() if k not in ("GIT_NO_LAZY_FETCH", "GIT_ALLOW_PROTOCOL") or k in names}
        return mock.patch.object(core, "git_env", env)

    def test_each_protection_against_the_fetch_is_enough_alone(self):
        self.partial_clone(**{"remote.origin.url": self.ext})
        for name in ("GIT_ALLOW_PROTOCOL", "GIT_NO_LAZY_FETCH"):  # the first alone: a git that ignores the second
            with self.subTest(alone=name), self.only(name):
                self.check()

    def test_a_transport_named_like_the_protocol_list(self):
        """Review M2: GIT_ALLOW_PROTOCOL=none allows the transport "none", which a project can bring as a program."""
        from bp import core
        self.partial_clone(**{"remote.origin.url": "none::x"})
        for name in ("git-remote-none", "git-remote-"):
            shutil.copyfile(self.script, self.root / name)
            (self.root / name).chmod(0o755)
        os.environ["PATH"] = os.pathsep.join([str(self.root), os.environ["PATH"]])
        listing = [GIT, "ls-files", "--cached", "--others", "--exclude-standard", "-z"]
        for url, value in (("none::x", "none"), ("::x", "")):
            self.git("config", "remote.origin.url", url)
            if value or os.name != "nt":  # Windows drops an empty variable
                subprocess.run(listing, cwd=self.root, capture_output=True, env={**os.environ, "GIT_ALLOW_PROTOCOL": value})
                self.assertTrue(self.ran(self.root / ".git"), f"control: GIT_ALLOW_PROTOCOL={value!r} allows {url}")
            with self.subTest(url=url), self.only("GIT_ALLOW_PROTOCOL"):
                core.git_ls_files(self.root)
                self.assertFalse(self.ran(self.root / ".git"))

    def test_the_environment_git_gets(self):
        from bp import core
        seen = []

        def run(argv, **kwargs):
            seen.append(kwargs["env"])
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        with mock.patch.object(core.subprocess, "run", run):
            core.git_head(self.root)
            core.git_ls_files(self.root)
        self.assertEqual([e["GIT_NO_LAZY_FETCH"] for e in seen], ["1", "1"])
        names = {e["GIT_ALLOW_PROTOCOL"] for e in seen}
        self.assertEqual(len(names), 2, "a new name for every run")
        self.assertTrue(all(re.fullmatch("[0-9a-f]{32}", n) for n in names))

    def refused(self, name, args, control=None):
        """With all of the tool's own protections on, git itself runs the repository's program for `args`: the control.
        core.run_git does not start it, and names the list and who decides about it."""
        from bp import core
        with self.subTest(command=name):
            subprocess.run([GIT, *core.GIT_OPTIONS, *(control or args)], cwd=self.root, env=core.git_env(),
                           capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
            self.assertTrue(self.ran(self.root / ".git"), "control: git runs the repository's program")
            for call in (lambda: core.run_git(self.root, *args, timeout=60), lambda: core._git(self.root, *args)):
                with self.assertRaisesRegex(ValueError, r"core\.GIT_READS.*ask the orchestrator"):
                    call()
            self.assertFalse(self.ran(self.root / ".git"))

    def test_commands_that_start_a_program_are_refused(self):
        """Review of PR 36: each of these runs a program that the repository names, whatever the tool sets."""
        (self.root / ".gitattributes").write_text("*.txt diff=x filter=x\n", encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t", "commit", "-qm", "d")
        (self.root / "a.txt").write_text("two\n", encoding="utf-8")
        mark = f"sh {self.quoted}"
        self.git("config", "diff.external", mark)
        self.refused("diff", ["diff"])
        self.refused("diff --ext-diff", ["log", "-p", "--ext-diff"])
        self.git("config", "--unset", "diff.external")
        self.git("config", "diff.x.textconv", mark)
        for name, args in {"log -p": ["log", "-p"], "show": ["show", "HEAD~1"], "blame": ["blame", "a.txt"],
                           "grep --textconv": ["grep", "--textconv", "one", "HEAD"],
                           "cat-file --textconv": ["cat-file", "--textconv", "HEAD:a.txt"]}.items():
            self.refused(name, args)
        self.git("config", "--unset", "diff.x.textconv")
        self.git("config", "filter.x.clean", mark)
        for name, args in {"diff --name-only": ["diff", "--name-only"], "status": ["status", "--porcelain"],
                           "hash-object": ["hash-object", "a.txt"], "add": ["add", "a.txt"]}.items():
            (self.root / "a.txt").write_text("two\n", encoding="utf-8")  # the size in the index: git must read it
            self.refused(name, args)
        self.git("config", "alias.mine", "!" + mark)
        self.refused("an alias", ["mine"])
        self.refused("-c", ["-c", "core.fsmonitor=" + self.quoted, "ls-files"])
        self.refused("-c alias", ["-c", "alias.own=!" + mark, "own"])

    def test_only_the_listed_forms_of_an_allowed_command(self):
        """An allowed command with other words is another command: `config KEY VALUE` writes, `ls-files -m` filters."""
        from bp import core
        before = (self.root / ".git" / "config").read_bytes()
        for args in ([], ["config"], ["config", "alias.x", "!x"], ["config", "remote.origin.url", "x"], ["config", "--get"],
                     ["config", "--get", "user.name"], ["config", "--get", "remote.origin.url", "x"], ["ls-files"],
                     ["ls-files", "-m"], ["ls-files", "--cached", "-z", "--eol"], ["ls-files", "--cached", "--", "a.txt"],
                     ["--literal-pathspecs", "ls-files", "--cached"], ["rev-parse", "HEAD"], ["LS-FILES", "--cached", "-z"],
                     ["--literal-pathspecs", "ls-files", "--cached", "--"], ["ls-files", "--cached", "-z\n"],
                     ["-C", "x", "rev-parse", "--show-prefix"], ["rev-parse", "--show-prefix", "--"], [None], [["diff"]]):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "ask the orchestrator"):
                core.run_git(self.root, *args, timeout=60)
        self.assertEqual((self.root / ".git" / "config").read_bytes(), before)

    def test_no_setting_starts_a_program_for_a_listed_form(self):
        """Every setting that names a program, at once, and every form of the list: only the pager, the hooks and the
        monitor could concern these commands at all."""
        from bp import core
        mark = f"sh {self.quoted}"
        hooks = self.root / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        for hook in ("post-index-change", "fsmonitor-watchman", "pre-commit", "reference-transaction"):
            shutil.copyfile(self.script, hooks / hook)
            (hooks / hook).chmod(0o755)
        (self.root / ".gitattributes").write_text("*.txt diff=x filter=x\n", encoding="utf-8")
        (self.root / "a.txt").write_text("two\n", encoding="utf-8")
        for key in ("core.fsmonitor", "core.pager", "pager.ls-files", "pager.rev-parse", "pager.config", "core.editor",
                    "core.sshCommand", "core.askPass", "credential.helper", "diff.external", "diff.x.textconv",
                    "filter.x.clean", "filter.x.smudge", "filter.x.process", "gpg.program", "core.alternateRefsCommand",
                    "uploadpack.packObjectsHook", "alias.ls-files", "alias.rev-parse", "alias.config"):
            self.git("config", key, ("!" if key.startswith("alias") else "") + (self.quoted if key == "core.fsmonitor" else mark))
        self.git("config", "remote.origin.url", "https://example.com/o/r.git")
        self.ran(self.root / ".git")
        subprocess.run([GIT, "ls-files"], cwd=self.root, capture_output=True, timeout=60)
        self.assertTrue(self.ran(self.root / ".git"), "control: plain git runs the repository's program")
        self.assertEqual(len(core.GIT_READS), 6)
        for form in core.GIT_READS:
            args = [*form, "a.txt"] if form[-1] == "--" else form
            with self.subTest(form=form):
                out = core.run_git(self.root, *args, timeout=60)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertFalse(self.ran(self.root / ".git"))

    def test_the_tool_reads_an_ordinary_repository_as_before(self):
        from bp import core
        self.git("remote", "add", "origin", "https://example.com/o/r.git")
        (self.root / "new.txt").write_text("n\n", encoding="utf-8")
        (self.root / "x.log").write_text("ignored\n", encoding="utf-8")
        self.assertEqual(core.git_ls_files(self.root), [".gitignore", "a.txt", "new.txt"])
        self.assertEqual(core._git(self.root, "config", "--get", "remote.origin.url"), "https://example.com/o/r.git")
        self.assertEqual(core.git_head(self.root), self.git("rev-parse", "--short", "HEAD"))
