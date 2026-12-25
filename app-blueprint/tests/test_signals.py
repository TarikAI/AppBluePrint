"""W3-L: automatic loop signals (contract 9.4, 1.8 rules 1, 2, 3, 4, 6, 9; maintainers/SPEC.md "Automatic signals").

Every test points the store (APP_BLUEPRINT_HOME) and HOME/USERPROFILE at a temp folder and never touches the real
~/.app-blueprint. The CLI tests run a copy of the skill that holds the core plus signals.py (test_validate's
hermetic_skill, then the one module under test added back), so they hold whichever sibling modules exist.

Run: python -m unittest discover -s app-blueprint/tests -p "test_signals.py"
"""
import atexit
import contextlib
import copy
import errno
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import support as S
from test_validate import hermetic_skill, v1_plan

from bp import learn, signals

GUARD_CODES = ("guard-unplanned", "guard-wrong-owner", "guard-protected")
VERIFY_CODES = ("verify-fail", "verify-timeout", "verify-error")
ALL = [("guard", c) for c in GUARD_CODES] + [("verify", c) for c in VERIFY_CODES]
FIELDS = {"id", "at", "tool", "codes", "signal", "projectId"}


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8")


HAVE_GIT = shutil.which("git") is not None

_SKILL = {}


def signals_launcher():
    """The launcher of a skill copy holding the core and signals.py only, made once per test process."""
    if "launcher" not in _SKILL:
        base = Path(tempfile.mkdtemp(prefix="bp-signals-skill-"))
        atexit.register(shutil.rmtree, base, True)
        launcher = hermetic_skill(base / "skill")
        shutil.copy2(S.PACKAGE / "signals.py", launcher.parent / "bp" / "signals.py")
        _SKILL["launcher"] = launcher
    return _SKILL["launcher"]


class Sandbox(unittest.TestCase):
    """A temp folder holding: a project (with a plan), a store, and a home folder. Env points the tool at them."""

    def setUp(self):
        super().setUp()
        self.base = Path(tempfile.mkdtemp(prefix="bp sig "))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = self.base / "home-zqhome"
        self.home.mkdir()
        self.store = self.base / "store"
        self.root = self.base / "proj-zqsecret client"
        (self.root / ".blueprint").mkdir(parents=True)
        (self.root / ".blueprint" / "blueprint.json").write_text("{}", encoding="utf-8")
        env = {"APP_BLUEPRINT_HOME": str(self.store), "HOME": str(self.home), "USERPROFILE": str(self.home)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(learn.NO_CAPTURE_ENV, None)

    def lines(self, name="friction.jsonl"):
        p = self.store / name
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]

    def stamp(self):
        return json.loads((self.store / signals.STAMP_FILE).read_text(encoding="utf-8"))

    def other_project(self, name="other"):
        d = self.base / name
        (d / ".blueprint").mkdir(parents=True)
        (d / ".blueprint" / "blueprint.json").write_text("{}", encoding="utf-8")
        return d


class RecordTest(Sandbox):
    def test_each_signal_writes_one_friction_record(self):
        for signal, code in ALL:
            with self.subTest(code=code):
                shutil.rmtree(self.store, ignore_errors=True)
                rid = signals.record(self.root, signal, code)
                recs = self.lines()
                self.assertEqual(len(recs), 1)
                rec = recs[0]
                self.assertEqual(rid, rec["id"])
                self.assertEqual(set(rec), FIELDS)
                self.assertEqual(rec["codes"], {code: 1})
                self.assertEqual(rec["signal"], signal)
                self.assertRegex(rec["id"], r"[0-9a-f]{12}")
                self.assertRegex(rec["at"], r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
                self.assertEqual(rec["tool"], learn.TOOL_VERSION)
                self.assertEqual(rec["projectId"], learn.project_ident(self.root)[0])
                self.assertEqual(self.stamp(), {f"{rec['projectId']}:{code}": rec["at"]})

    def test_whole_values_only(self):
        bad = [("guard", "guard-unplanned\n"), ("guard\n", "guard-unplanned"), ("Guard", "guard-unplanned"),
               ("guard", "GUARD-UNPLANNED"), ("guard", " guard-unplanned"), ("guard", "verify-fail"),
               ("verify", "guard-protected"), ("", ""), ("guard", ""), ("other", "guard-unplanned"),
               ("guard", "guard-unplanned-extra"), (None, None), (1, 2), (["guard"], ["guard-unplanned"]),
               ("source", "guard-unplanned")]
        for signal, code in bad:
            with self.subTest(signal=signal, code=code):
                self.assertIsNone(signals.record(self.root, signal, code))
        self.assertFalse(self.store.exists())

    def test_no_capture_writes_nothing_and_creates_no_folder(self):
        for value in ("1", "yes", "0"):  # any non-empty value, as learn.capture_on reads it
            with self.subTest(value=value), mock.patch.dict(os.environ, {learn.NO_CAPTURE_ENV: value}):
                for signal, code in ALL:
                    self.assertIsNone(signals.record(self.root, signal, code))
                self.assertFalse(self.store.exists())
                self.assertEqual(os.listdir(self.home), [])

    def test_no_plan_no_record(self):
        bare = self.base / "bare"
        bare.mkdir()
        self.assertIsNone(signals.record(bare, "guard", "guard-unplanned"))
        self.assertFalse(self.store.exists())

    def test_never_raises_on_odd_roots(self):
        for root in (None, 5, "", "no/such/dir", self.base / "missing", str(self.root), [1], b"x"):
            with self.subTest(root=repr(root)):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    signals.record(root, "guard", "guard-unplanned")
                self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_a_root_given_as_text_works(self):
        self.assertIsNotNone(signals.record(str(self.root), "verify", "verify-fail"))

    def test_the_stamp_file_has_the_contract_shape(self):
        signals.record(self.root, "guard", "guard-unplanned")
        signals.record(self.root, "verify", "verify-fail")
        stamp = self.stamp()
        pid = learn.project_ident(self.root)[0]
        self.assertEqual(sorted(stamp), [f"{pid}:guard-unplanned", f"{pid}:verify-fail"])
        for at in stamp.values():
            self.assertRegex(at, r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


class RateLimitTest(Sandbox):
    def test_one_record_per_project_and_code_per_hour(self):
        self.assertIsNotNone(signals.record(self.root, "guard", "guard-unplanned"))
        for _ in range(30):
            self.assertIsNone(signals.record(self.root, "guard", "guard-unplanned"))
        self.assertEqual(len(self.lines()), 1)
        self.assertIsNotNone(signals.record(self.root, "guard", "guard-wrong-owner"))  # another code
        self.assertIsNotNone(signals.record(self.other_project(), "guard", "guard-unplanned"))  # another project
        self.assertEqual(len(self.lines()), 3)

    def test_after_an_hour_it_records_again(self):
        signals.record(self.root, "guard", "guard-unplanned")
        pid = learn.project_ident(self.root)[0]
        key = f"{pid}:guard-unplanned"
        old = signals._iso(time.time() - 3601)
        (self.store / signals.STAMP_FILE).write_text(json.dumps({key: old}), encoding="utf-8")
        self.assertIsNotNone(signals.record(self.root, "guard", "guard-unplanned"))
        self.assertEqual(len(self.lines()), 2)
        fresh = signals._iso(time.time() - 3500)
        (self.store / signals.STAMP_FILE).write_text(json.dumps({key: fresh}), encoding="utf-8")
        self.assertIsNone(signals.record(self.root, "guard", "guard-unplanned"))

    def test_old_stamps_are_pruned_and_the_file_stays_small(self):
        signals.record(self.root, "guard", "guard-unplanned")
        old = signals._iso(time.time() - 10000)
        stale = {f"{i:012x}:verify-fail": old for i in range(500)}
        stale.update(self.stamp())
        (self.store / signals.STAMP_FILE).write_text(json.dumps(stale), encoding="utf-8")
        signals.record(self.root, "verify", "verify-fail")
        self.assertEqual(len(self.stamp()), 2)

    def test_the_stamp_is_capped(self):
        fresh = signals._iso(time.time() - 60)
        crowd = {f"{i:012x}:verify-fail": fresh for i in range(1000)}
        (self.store).mkdir()
        (self.store / signals.STAMP_FILE).write_text(json.dumps(crowd), encoding="utf-8")
        self.assertLessEqual(os.path.getsize(self.store / signals.STAMP_FILE), signals.MAX_STAMP_BYTES + 10_000)
        signals.record(self.root, "guard", "guard-unplanned")
        self.assertLessEqual(len(self.stamp()), signals.MAX_STAMP_ENTRIES)

    def test_a_stamp_file_that_is_damaged_never_lets_a_burst_through(self):
        pid = learn.project_ident(self.root)[0]
        key = f"{pid}:guard-unplanned"
        future = signals._iso(time.time() + 86400 * 30)
        cases = {
            "garbage": b"\x00\xff not json {{{", "empty": b"", "a list": b"[1, 2]", "a number": b"7", "null": b"null",
            "huge": b"{" + b'"x": 1,' * 20000 + b'"y": 1}', "truncated": b'{"' + key.encode() + b'": "2026-',
            "wrong types": json.dumps({key: 5, "x": [1]}).encode(), "bad time": json.dumps({key: "yesterday"}).encode(),
            "future": json.dumps({key: future}).encode(), "newline time": json.dumps({key: "2026-01-01T00:00:00Z\n"}).encode(),
            "deep": b"[" * 5000 + b"]" * 5000, "bom": b"\xef\xbb\xbf{}", "utf16": "{}".encode("utf-16"),
        }
        for name, raw in cases.items():
            with self.subTest(case=name):
                shutil.rmtree(self.store, ignore_errors=True)
                self.store.mkdir()
                (self.store / signals.STAMP_FILE).write_bytes(raw)
                for _ in range(15):
                    signals.record(self.root, "guard", "guard-unplanned")
                self.assertLessEqual(len(self.lines()), 1)
                self.assertIsInstance(self.stamp(), dict)  # rewritten whole: valid JSON again

    def test_a_hand_edited_stamp_for_this_key_records_nothing_this_time(self):
        pid = learn.project_ident(self.root)[0]
        key = f"{pid}:guard-unplanned"
        self.store.mkdir()
        for bad in ("soon", "9999-01-01T00:00:00Z", 12, "2026-13-45T99:99:99Z"):
            with self.subTest(bad=bad):
                (self.store / signals.STAMP_FILE).write_text(json.dumps({key: bad}), encoding="utf-8")
                self.assertIsNone(signals.record(self.root, "guard", "guard-unplanned"))
                self.assertIsNotNone(signals._parse_at(self.stamp()[key]))  # healed
                self.assertEqual(self.lines(), [])

    def test_another_code_recording_first_does_not_clear_a_hand_edit(self):
        """Review M2: the rewrite for one code must not drop another code's future or damaged entry."""
        pid = learn.project_ident(self.root)[0]
        key = f"{pid}:guard-unplanned"
        for bad in (signals._iso(time.time() + 7200), "soon", 12, "9999-01-01T00:00:00Z"):
            with self.subTest(bad=bad):
                shutil.rmtree(self.store, ignore_errors=True)
                self.store.mkdir()
                (self.store / signals.STAMP_FILE).write_text(json.dumps({key: bad}), encoding="utf-8")
                self.assertIsNotNone(signals.record(self.root, "guard", "guard-wrong-owner"))
                repaired = signals._parse_at(self.stamp()[key])  # already repaired, before its own code is recorded
                self.assertIsNotNone(repaired)
                self.assertLessEqual(repaired, time.time() + 5)
                self.assertIsNone(signals.record(self.root, "guard", "guard-unplanned"))
                self.assertEqual([list(r["codes"]) for r in self.lines()], [["guard-wrong-owner"]])
                healed = signals._parse_at(self.stamp()[key])
                self.assertLessEqual(healed, time.time() + 5)  # repaired: it silences an hour, not for ever

    def test_a_far_future_stamp_is_repaired_to_now(self):
        pid = learn.project_ident(self.root)[0]
        key = f"{pid}:guard-unplanned"
        self.store.mkdir()
        (self.store / signals.STAMP_FILE).write_text(json.dumps({key: signals._iso(time.time() + 86400)}), encoding="utf-8")
        self.assertIsNone(signals.record(self.root, "guard", "guard-unplanned"))
        self.assertLessEqual(signals._parse_at(self.stamp()[key]), time.time() + 5)

    def test_a_small_clock_difference_is_left_as_it_is(self):
        pid = learn.project_ident(self.root)[0]
        key = f"{pid}:guard-unplanned"
        self.store.mkdir()
        ahead = signals._iso(time.time() + 60)
        (self.store / signals.STAMP_FILE).write_text(json.dumps({key: ahead}), encoding="utf-8")
        self.assertIsNone(signals.record(self.root, "guard", "guard-unplanned"))
        self.assertEqual(self.stamp()[key], ahead)
        self.assertIsNotNone(signals.record(self.root, "guard", "guard-wrong-owner"))  # another code's rewrite keeps it
        self.assertEqual(self.stamp()[key], ahead)

    def test_many_commands_in_a_row(self):
        for _ in range(60):
            signals.record(self.root, "verify", "verify-timeout")
        self.assertEqual(len(self.lines()), 1)

    def _burst(self, n, codes, cwd=None):
        """n processes at once, released together, each recording one of `codes` for the same project."""
        go = self.base / "go"
        go.unlink() if go.exists() else None
        code = ("import sys,time,os\nsys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\nfrom bp import signals\n"
                "go=Path(sys.argv[3])\nwhile not go.exists(): time.sleep(0.001)\n"
                "signals.record(Path(sys.argv[2]), sys.argv[4], sys.argv[5])\n")
        env = dict(os.environ, PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1")  # no __pycache__ inside scripts/bp
        procs = []
        for i in range(n):
            signal, c = codes[i % len(codes)]
            procs.append(subprocess.Popen([S.PY, "-c", code, str(S.SCRIPTS), str(self.root), str(go), signal, c], env=env,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        time.sleep(1.0)
        go.write_text("go")
        for p in procs:
            out, err = p.communicate(timeout=120)
            self.assertEqual((p.returncode, out, err), (0, b"", b""))

    def check_no_line_lost_or_doubled(self):
        """Under load a writer may give up on the lock and record nothing (allowed). What must hold: every stamped
        key has its record (no line was overwritten) and no key has two."""
        got = [f"{r['projectId']}:{next(iter(r['codes']))}" for r in self.lines()]
        self.assertEqual(len(got), len(set(got)), got)
        self.assertEqual(sorted(got), sorted(self.stamp()))
        for rec in self.lines():  # every line whole
            self.assertEqual(set(rec), FIELDS)
        return got

    def test_parallel_processes_share_one_limit(self):
        for rnd in range(3):
            shutil.rmtree(self.store, ignore_errors=True)
            self._burst(14, [("guard", "guard-unplanned")])
            self.assertEqual(len(self.check_no_line_lost_or_doubled()), 1, f"round {rnd}")

    def test_parallel_processes_with_several_codes_record_each_code_once(self):
        shutil.rmtree(self.store, ignore_errors=True)
        self._burst(18, ALL)
        self.assertTrue(self.check_no_line_lost_or_doubled())
        for signal, code in ALL:  # one more command each: whoever gave up under load records now, nobody twice
            signals.record(self.root, signal, code)
        got = self.check_no_line_lost_or_doubled()
        self.assertEqual(sorted(k.split(":")[1] for k in got), sorted(c for _, c in ALL))

    def test_the_parallel_processes_leave_no_bytecode(self):
        before = sorted(S.PACKAGE.rglob("*.pyc"))
        self._burst(2, [("guard", "guard-unplanned")])
        self.assertEqual(sorted(S.PACKAGE.rglob("*.pyc")), before)

    def test_the_record_is_appended_while_the_lock_is_held(self):
        """Appends are not atomic between processes on Windows (O_APPEND is a seek and then a write)."""
        real = signals._append_line
        held = []

        def probe(path, line):
            other = signals._take_lock(self.store)
            held.append(other is None)
            if other is not None:
                signals._drop_lock(other)
            return real(path, line)

        with mock.patch.object(signals, "_append_line", probe):
            self.assertIsNotNone(signals.record(self.root, "guard", "guard-unplanned"))
        self.assertEqual(held, [True])

    def test_a_held_lock_records_nothing_and_does_not_hang(self):
        self.store.mkdir()
        held = signals._take_lock(self.store)
        self.assertIsNotNone(held)
        try:
            began = time.monotonic()
            self.assertIsNone(signals.record(self.root, "guard", "guard-unplanned"))
            self.assertLess(time.monotonic() - began, 3)
        finally:
            signals._drop_lock(held)
        self.assertEqual(self.lines(), [])
        self.assertFalse((self.store / signals.STAMP_FILE).exists())
        self.assertIsNotNone(signals.record(self.root, "guard", "guard-unplanned"))  # the lock was released


class StoreProblemsTest(Sandbox):
    def quiet_record(self, signal="guard", code="guard-unplanned"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = signals.record(self.root, signal, code)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        return result

    def test_a_store_that_is_a_file(self):
        self.store.write_text("not a folder", encoding="utf-8")
        self.assertIsNone(self.quiet_record())
        self.assertEqual(self.store.read_text(encoding="utf-8"), "not a folder")

    def test_the_parent_of_the_store_is_a_file(self):
        parent = self.base / "parent-file"
        parent.write_text("x", encoding="utf-8")
        with mock.patch.dict(os.environ, {"APP_BLUEPRINT_HOME": str(parent / "inner")}):
            self.assertIsNone(self.quiet_record())

    def test_a_full_disk(self):
        real_write = os.write

        def full(fd, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        for target in ("write",):
            with mock.patch("os." + target, side_effect=full):
                self.assertIsNone(self.quiet_record())
        self.assertEqual(self.lines(), [])
        self.assertIsNotNone(os.write is real_write)

    def test_a_full_disk_on_the_record_loses_one_record_not_the_limit(self):
        """The stamp is written first: when the record cannot be written, the hour's limit still holds."""
        real_append = signals._append_line
        with mock.patch.object(signals, "_append_line", return_value=False):
            self.assertIsNone(self.quiet_record())
        self.assertEqual(len(self.stamp()), 1)
        self.assertIsNone(self.quiet_record())
        self.assertEqual(self.lines(), [])
        self.assertIs(signals._append_line, real_append)

    def test_open_and_replace_failures(self):
        for name in ("open", "replace"):
            with self.subTest(failing=name):
                shutil.rmtree(self.store, ignore_errors=True)
                with mock.patch("os." + name, side_effect=PermissionError(errno.EACCES, "denied")):
                    self.assertIsNone(self.quiet_record())
                self.assertEqual(self.lines(), [])

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores permission bits")
    def test_a_read_only_store(self):
        self.store.mkdir()
        os.chmod(self.store, 0o500)
        self.addCleanup(os.chmod, self.store, 0o700)
        self.assertIsNone(self.quiet_record())
        self.assertEqual(os.listdir(self.store), [])

    def make_dir_link(self, link, target):
        """A symlink (or, on Windows without the privilege, a junction) to a folder; None when neither can be made."""
        try:
            os.symlink(str(target), str(link), target_is_directory=True)
            return True
        except (OSError, NotImplementedError):
            pass
        if os.name == "nt":
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
            return r.returncode == 0
        return False

    def test_a_store_that_is_a_link(self):
        real = self.base / "real-store"
        real.mkdir()
        if not self.make_dir_link(self.store, real):
            self.skipTest("cannot make a folder link here")
        self.assertIsNone(self.quiet_record())
        self.assertEqual(os.listdir(real), [])

    def test_files_that_are_links_are_not_followed(self):
        target = self.base / "target.txt"
        target.write_text("keep\n", encoding="utf-8")
        for name in (signals.FRICTION_FILE, signals.STAMP_FILE, signals.LOCK_FILE):
            shutil.rmtree(self.store, ignore_errors=True)
            self.store.mkdir()
            link = self.store / name
            try:
                os.symlink(str(target), str(link))
            except (OSError, NotImplementedError):
                self.skipTest("cannot make a file symlink here")
            with self.subTest(link=name):
                self.assertIsNone(self.quiet_record())
                self.assertEqual(target.read_text(encoding="utf-8"), "keep\n")
                self.assertTrue(os.path.islink(link))

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "no O_NOFOLLOW here")
    def test_the_stamp_is_never_read_through_a_link(self):
        """The open itself refuses, for a link put there after the check."""
        pid = "0" * 12
        target = self.base / "elsewhere.json"
        target.write_text(json.dumps({f"{pid}:verify-fail": "2026-01-01T00:00:00Z"}), encoding="utf-8")
        self.assertTrue(signals._read_stamp(target))
        os.symlink(str(target), str(self.base / "link.json"))
        self.assertEqual(signals._read_stamp(self.base / "link.json"), {})

    def test_files_that_are_folders(self):
        for name in (signals.FRICTION_FILE, signals.STAMP_FILE):
            self.store.mkdir()
            (self.store / name).mkdir()
            with self.subTest(folder=name):
                self.assertIsNone(self.quiet_record())
            shutil.rmtree(self.store)

    def test_a_friction_file_cut_short_gets_the_new_line_on_its_own_line(self):
        self.store.mkdir()
        (self.store / "friction.jsonl").write_bytes(b'{"id": "aaaaaaaaaaaa", "codes": {"x"')  # no final newline
        self.assertIsNotNone(self.quiet_record())
        raw = (self.store / "friction.jsonl").read_bytes().split(b"\n")
        self.assertEqual(json.loads(raw[1])["signal"], "guard")
        self.assertEqual(raw[2:], [b""])

    def test_a_friction_file_with_binary_garbage_is_left_alone(self):
        self.store.mkdir()
        junk = b"\x00\xff\xfe garbage \x80\n"
        (self.store / "friction.jsonl").write_bytes(junk)
        self.assertIsNotNone(self.quiet_record())
        self.assertTrue((self.store / "friction.jsonl").read_bytes().startswith(junk))
        self.assertEqual(len(self.lines_tolerant()), 1)

    def lines_tolerant(self):
        out = []
        for raw in (self.store / "friction.jsonl").read_bytes().split(b"\n"):
            try:
                out.append(json.loads(raw.decode("utf-8")))
            except ValueError:
                pass
        return out

    def test_nothing_else_is_left_in_the_store(self):
        self.quiet_record()
        self.assertEqual(sorted(os.listdir(self.store)), sorted(["friction.jsonl", signals.STAMP_FILE, signals.LOCK_FILE]))


class LeakTest(Sandbox):
    """1.8 rule 1: a signal identifies neither the user nor the project. The scanner has a positive control."""

    def leak_forms(self):
        forms = set()
        for p in (self.root, self.base, self.home, self.store):
            s = str(p)
            forms.update({s, s.replace("\\", "/"), s.replace("/", "\\"), json.dumps(s)[1:-1],
                          os.path.realpath(s), str(Path(os.path.realpath(s)).as_posix())})
        forms.update({self.root.name, self.home.name, "zqsecret", "zqhome"})
        for var in ("USERNAME", "USER", "LOGNAME"):
            if os.environ.get(var) and len(os.environ[var]) > 3:
                forms.add(os.environ[var])
        return sorted(f for f in forms if f)

    def scan(self, text):
        """The leak forms found in `text`, plus a pattern check for drive paths, UNC paths and rooted POSIX paths."""
        found = [f for f in self.leak_forms() if f in text]
        for rx in (r"(?<![A-Za-z])[A-Za-z]:[\\/]", r"\\\\\\\\[A-Za-z0-9]", r"(?<![\w.])/(?:home|Users|tmp|var|root|mnt)/"):
            if re.search(rx, text):
                found.append(rx)
        return found

    def test_the_scanner_can_fail(self):  # positive control: each form is found, clean text is not
        for form in self.leak_forms():
            with self.subTest(form=form):
                self.assertTrue(self.scan(f"codes: {form} ok"), form)
        for text in ("C:\\x\\y", "C:/x/y", "\\\\\\\\server\\\\share", "/home/someone/x", "/Users/a", "/tmp/x"):  # scan-private: allow
            self.assertTrue(self.scan(text), text)
        for clean in ('{"codes": {"guard-unplanned": 1}, "signal": "guard", "projectId": "2d64fd6d2722"}',
                      "https://example.com/a/b", "apps/web/src/Inbox.tsx", "2026-11-21T19:03:03Z", "F-login M1 U-x"):
            self.assertEqual(self.scan(clean), [], clean)

    def test_nothing_in_the_store_names_the_user_or_the_project(self):
        for signal, code in ALL:
            signals.record(self.root, signal, code)
        signals.record(self.other_project("proj-zqsecret second"), "guard", "guard-unplanned")
        files = sorted(os.listdir(self.store))
        self.assertTrue(files)
        for name in files:
            raw = (self.store / name).read_bytes().decode("utf-8", "replace")
            with self.subTest(file=name):
                self.assertEqual(self.scan(raw), [])
        self.assertEqual(os.listdir(self.home), [])
        for rec in self.lines():
            self.assertNotIn("project", rec)

    def test_a_project_in_a_git_repo_with_a_private_remote_is_recorded_as_a_hash_only(self):
        if not HAVE_GIT:
            self.skipTest("git is not installed")
        git(self.root, "init", "-q")
        git(self.root, "remote", "add", "origin", "https://user:tok3n@github.com/acme-zqsecret/private-repo.git")  # scan-private: allow
        signals.record(self.root, "guard", "guard-unplanned")
        raw = "".join((self.store / n).read_text(encoding="utf-8") for n in os.listdir(self.store))
        for word in ("acme", "zqsecret", "private-repo", "tok3n", "github"):
            self.assertNotIn(word, raw)

    def test_the_record_goes_through_the_tools_redaction(self):
        with mock.patch.object(learn, "redact", side_effect=lambda text, root=None: "<path>"):
            self.assertIsNone(signals.record(self.root, "guard", "guard-unplanned"))  # a changed code is never stored
        self.assertFalse(self.store.exists())


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class IdentityTest(Sandbox):
    """The fast fingerprint equals learn.project_ident in every layout it handles, and falls back otherwise."""

    def project(self, parent, name="app"):
        d = Path(parent) / name
        (d / ".blueprint").mkdir(parents=True, exist_ok=True)
        (d / ".blueprint" / "blueprint.json").write_text("{}", encoding="utf-8")
        return d

    def check(self, root):
        self.assertEqual(signals.project_id(root), learn.project_ident(root)[0], str(root))

    def test_no_repository(self):
        self.check(self.root)

    def test_a_repository_without_a_remote(self):
        git(self.root, "init", "-q")
        self.check(self.root)

    def test_remote_spellings(self):
        git(self.root, "init", "-q")
        for url in ("https://github.com/Owner/Repo.git", "git@github.com:Owner/Repo.git", "ssh://git@host:2222/o/r.git",  # scan-private: allow
                    "https://user:secret@Example.COM/o/r/", "file:///x/y", "C:/local/repo", "../relative/repo", "host:o/r"):  # scan-private: allow
            with self.subTest(url=url):
                git(self.root, "config", "remote.origin.url", url)
                self.check(self.root)

    def test_a_folder_inside_the_repository(self):
        git(self.base, "init", "-q")
        git(self.base, "remote", "add", "origin", "https://github.com/o/r.git")
        for rel in ("sub", "a/b c/d"):
            with self.subTest(rel=rel):
                self.check(self.project(self.base / rel))

    def test_a_linked_worktree(self):
        main = self.base / "main-repo"
        main.mkdir()
        git(main, "init", "-q")
        git(main, "-c", "user.name=t", "-c", "user.email=t@users.noreply.github.com", "commit", "-q", "--allow-empty", "-m", "x")
        git(main, "remote", "add", "origin", "https://github.com/o/r.git")
        wt = self.base / "wt"
        self.assertEqual(git(main, "worktree", "add", "-q", str(wt)).returncode, 0)
        self.check(self.project(wt, "pkg"))

    def test_unusual_configs_fall_back_to_git(self):
        git(self.root, "init", "-q")
        cfg = self.root / ".git" / "config"
        base = cfg.read_text(encoding="utf-8")
        git(self.root, "config", "remote.origin.url", "https://github.com/o/r.git")
        for extra in ('[include]\n\tpath = other\n', '[remote "origin"]\n\turl = "https://github.com/a/b.git"\n',
                      '[remote "origin"]\n\turl = https://github.com/a/b.git # note\n', '[odd section\n'):
            with self.subTest(extra=extra):
                cfg.write_text(base + "[remote \"origin\"]\n\turl = https://github.com/o/r.git\n" + extra, encoding="utf-8")
                self.assertIsNone(signals._origin_url(cfg)) if extra.startswith(("[include", "[odd")) else None
                self.check(self.root)

    def test_layouts_where_reading_the_file_would_differ_from_git(self):
        git(self.base, "init", "-q")
        git(self.base, "remote", "add", "origin", "https://github.com/o/outer.git")
        inner = self.project(self.base, "inner")
        (inner / ".git").mkdir()  # an empty .git folder: git looks further up
        self.check(inner)
        legacy = self.project(self.base, "legacy")
        git(legacy, "init", "-q")
        with open(legacy / ".git" / "config", "a", encoding="utf-8") as f:
            f.write("[remote.origin]\n\turl = https://github.com/o/legacy.git\n")
        self.check(legacy)
        per_tree = self.project(self.base, "per-tree")
        git(per_tree, "init", "-q")
        git(per_tree, "config", "remote.origin.url", "https://github.com/o/a.git")
        git(per_tree, "config", "extensions.worktreeConfig", "true")
        git(per_tree, "config", "--worktree", "remote.origin.url", "https://github.com/o/b.git")
        self.check(per_tree)

    def test_git_environment_variables_are_honoured(self):
        other = self.base / "elsewhere"
        other.mkdir()
        git(other, "init", "-q")
        git(other, "remote", "add", "origin", "https://github.com/o/from-env.git")
        git(self.root, "init", "-q")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
            self.check(self.root)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes here")
    def test_a_config_that_is_a_pipe_is_never_opened_here(self):
        git(self.root, "init", "-q")
        (self.root / ".git" / "config").unlink()
        os.mkfifo(self.root / ".git" / "config")
        self.assertIsNone(signals._origin_url(self.root / ".git" / "config"))

    def processes_started(self, root):
        """The programs one recorded signal and one limited repeat start."""
        real, started = subprocess.Popen, []

        def counting(*args, **kwargs):
            started.append(list(args[0] if args else kwargs["args"]))
            return real(*args, **kwargs)

        shutil.rmtree(self.store, ignore_errors=True)
        with mock.patch.object(subprocess, "Popen", counting):
            self.assertIsNotNone(signals.record(root, "verify", "verify-fail"))
            first = len(started)
            self.assertIsNone(signals.record(root, "verify", "verify-fail"))
        return started[:first], started[first:]

    def test_a_repository_starts_no_process_unless_its_config_has_an_include(self):
        """Review M3: a change that asks git in every repository must fail here."""
        git(self.root, "init", "-q")
        git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        self.assertEqual(self.processes_started(self.root), ([], []))
        with open(self.root / ".git" / "config", "a", encoding="utf-8") as f:
            f.write("[include]\n\tpath = none\n")
        first, repeat = self.processes_started(self.root)
        for started in (first, repeat):  # the fingerprint is needed to know a repeat is one
            self.assertEqual([(Path(argv[0]).stem.lower(), [w for w in argv[1:] if w in ("config", "rev-parse")])
                              for argv in started], [("git", ["config"]), ("git", ["rev-parse"])])
        self.check(self.root)

    def test_a_config_over_the_size_cap_is_left_to_git(self):
        git(self.root, "init", "-q")
        cfg = self.root / ".git" / "config"
        with open(cfg, "a", encoding="utf-8") as f:
            f.write("# " + "x" * 1_100_000 + "\n")
        self.assertIsNone(signals._origin_url(cfg))

    def test_a_damaged_git_file_or_config(self):
        (self.root / ".git").write_text("gitdir: nowhere/at/all\n", encoding="utf-8")
        self.check(self.root)
        (self.root / ".git").unlink()
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_bytes(b"\xff\xfe\x00 not text")
        self.assertIsNotNone(signals.project_id(self.root))  # never raises, still a fingerprint


class CliTest(Sandbox):
    """Through the real launcher: a signal never changes what a command prints or returns."""

    def setUp(self):
        super().setUp()
        plan = v1_plan()
        self.plan = plan
        (self.root / ".blueprint" / "blueprint.json").write_text(json.dumps(plan), encoding="utf-8")
        self.owned = next(f["path"] for f in plan["files"] if f["path"].startswith("apps/web/"))

    def run_cli(self, *args, capture=True, **extra):
        env = S.tool_env(APP_BLUEPRINT_HOME=str(self.store), HOME=str(self.home), USERPROFILE=str(self.home), **extra)
        if capture:
            env.pop("APP_BLUEPRINT_NO_CAPTURE")
        return S.run_script(signals_launcher(), [*args, "--root", self.root], self.root, env=env)

    def same_either_way(self, *args):
        on = self.run_cli(*args, capture=True)
        shutil.rmtree(self.store, ignore_errors=True)
        off = self.run_cli(*args, capture=False)
        self.assertEqual((on.returncode, on.stdout, on.stderr), (off.returncode, off.stdout, off.stderr))
        self.assertFalse(self.store.exists())
        return on

    def test_a_guard_denial_of_an_unplanned_file(self):
        on = self.run_cli("guard", "no/such/file.ts", capture=True)
        self.assertEqual(on.returncode, 2)
        recs = self.lines()
        self.assertEqual([(r["signal"], list(r["codes"])) for r in recs], [("guard", ["guard-unplanned"])])
        self.same_either_way("guard", "no/such/file.ts")

    def test_a_guard_denial_for_the_wrong_owner(self):
        on = self.run_cli("guard", self.owned, "--by", "backend-lead", capture=True)
        self.assertEqual(on.returncode, 2, on.stderr)
        self.assertEqual([list(r["codes"]) for r in self.lines()], [["guard-wrong-owner"]])
        self.same_either_way("guard", self.owned, "--by", "backend-lead")

    def test_an_allowed_write_records_nothing(self):
        r = self.run_cli("guard", self.owned, "--by", "frontend-engineer", capture=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.store.exists())

    def test_the_hook_denial_is_recorded_too(self):
        payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(self.root / "no" / "such.ts")}})
        env = S.tool_env(APP_BLUEPRINT_HOME=str(self.store), HOME=str(self.home), USERPROFILE=str(self.home),
                         BLUEPRINT_GUARD="block")
        env.pop("APP_BLUEPRINT_NO_CAPTURE")
        r = S.run_script(signals_launcher(), ["hook", "pre"], self.root, stdin=payload, env=env)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual([list(x["codes"]) for x in self.lines()], [["guard-unplanned"]])

    def test_repeated_denials_are_one_record(self):
        for _ in range(6):
            self.assertEqual(self.run_cli("guard", "no/such/file.ts", capture=True).returncode, 2)
        self.assertEqual(len(self.lines()), 1)

    def verify_plan(self, cmd):
        plan = copy.deepcopy(self.plan)
        plan["modules"] = [m for m in plan["modules"]][:1]
        mod = plan["modules"][0]
        mod["verify"] = cmd
        plan["files"] = [f for f in plan["files"] if f["module"] == mod["id"]][:1]
        for f in plan["files"]:
            f.pop("verify", None)
        (self.root / ".blueprint" / "blueprint.json").write_text(json.dumps(plan), encoding="utf-8")
        for f in plan["files"]:
            p = self.root / f["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n", encoding="utf-8")

    def test_a_failing_verify_command(self):
        self.verify_plan("exit 1")
        on = self.run_cli("verify", "--run", capture=True)
        self.assertEqual(on.returncode, 1, on.stdout + on.stderr)
        self.assertEqual([(r["signal"], list(r["codes"])) for r in self.lines()], [("verify", ["verify-fail"])])
        self.same_either_way("verify", "--run")

    def test_a_passing_verify_command_records_nothing(self):
        self.verify_plan("exit 0")
        self.assertEqual(self.run_cli("verify", "--run", capture=True).returncode, 0)
        self.assertFalse(self.store.exists())

    def test_a_verify_timeout(self):
        self.verify_plan(f'"{S.PY}" -c "import time; time.sleep(30)"')
        on = self.run_cli("verify", "--run", "--timeout", "1", capture=True)
        self.assertEqual(on.returncode, 1, on.stdout + on.stderr)
        self.assertEqual([list(r["codes"]) for r in self.lines()], [["verify-timeout"]])

    def test_the_protected_write_signal(self):
        from bp import registry
        from bp.commands import progress
        with mock.patch.object(registry, "refusal", return_value=("no, protected", "x", "y")):
            msg = progress._write_refusal(mock.Mock(), self.root, {}, "some/path", None)
        self.assertEqual(msg, "no, protected")
        self.assertEqual([(r["signal"], list(r["codes"])) for r in self.lines()], [("guard", ["guard-protected"])])

    def test_a_broken_store_changes_no_exit_code_or_output(self):
        self.store.write_text("a file where the store should be", encoding="utf-8")
        r = self.run_cli("guard", "no/such/file.ts", capture=True)
        shutil.rmtree(self.store, ignore_errors=True) if self.store.is_dir() else self.store.unlink()
        off = self.run_cli("guard", "no/such/file.ts", capture=False)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (off.returncode, off.stdout, off.stderr))

    def test_no_capture_creates_no_store_for_any_command(self):
        for args in (("guard", "no/such/file.ts"), ("guard", self.owned, "--by", "backend-lead")):
            self.run_cli(*args, capture=False)
        self.assertFalse(self.store.exists())

    def test_a_signal_starts_no_process_and_a_repeat_writes_nothing(self):
        """What keeps the overhead small, checked without a clock: no git process in the usual layouts (one spawn
        costs more than the whole 20 ms budget on Windows), and a limited repeat takes no lock and writes nothing."""
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("a process was started")):
            self.assertIsNotNone(signals.record(self.root, "verify", "verify-fail"))
            for name in ("_take_lock", "_write_atomic", "_append_line"):
                with mock.patch.object(signals, name, side_effect=AssertionError(name)) as never:
                    self.assertIsNone(signals.record(self.root, "verify", "verify-fail"))
                    never.assert_not_called()

    def test_the_overhead_in_process(self):
        """Best of several runs, so scheduler and virus-scanner noise does not count. The budget is 20 ms (a few ms
        measured on a developer machine). A recorded signal, at most one an hour per project and code, creates and
        renames files, which has taken 40 ms on a shared Windows CI runner: its bound here only catches a hang."""
        recorded, repeat = [], []
        signals.record(self.root, "guard", "guard-unplanned")  # the store exists, as it does after the first ever
        for _ in range(15):
            (self.store / signals.STAMP_FILE).unlink()
            for bucket in (recorded, repeat):
                t = time.perf_counter()
                signals.record(self.root, "verify", "verify-fail")
                bucket.append(time.perf_counter() - t)
        self.assertLess(min(repeat), 0.020, f"limited call {min(repeat) * 1000:.1f} ms")
        self.assertLess(min(recorded), 0.200, f"recorded call {min(recorded) * 1000:.1f} ms")


class ModuleShapeTest(unittest.TestCase):
    def test_no_forbidden_imports(self):  # 1.2: a domain module imports no registry, validate, views, commands or cli
        text = (S.PACKAGE / "signals.py").read_text(encoding="utf-8")
        for name in ("registry", "validate", "views", "commands", "cli"):
            self.assertNotRegex(text, rf"(?m)^\s*(from|import)\s+bp(\.|\s+import\s+){name}\b")
        self.assertNotIn("subprocess", text)

    def test_the_registry_reaches_it(self):
        from bp import registry
        self.assertIs(registry.load("signals"), signals)

    def test_codes_match_what_the_core_sends(self):
        text = (S.PACKAGE / "commands" / "progress.py").read_text(encoding="utf-8")
        sent = set(re.findall(r'"(guard-[a-z-]+)"', text)) | {"verify-" + w for w in ("fail", "timeout", "error")}
        self.assertEqual(sent, set(GUARD_CODES) | set(VERIFY_CODES))


if __name__ == "__main__":
    unittest.main()
