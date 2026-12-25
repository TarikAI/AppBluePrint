"""study.engine: the study record, Target, Emitter, run_study() and manifest_facts() (contract 6.1, 6.3).

A study reads one target (a folder or a file) with one or more lanes and stores what it found as evidence. The order
is fixed by the one write rule (1.8 rule 7, decision 39): everything is read, parsed and hashed first, with no lock
held; then one short step under core.state_lock re-reads what it merges with (the records cited by behaviours or
unknowns, for --replace) and writes evidence.jsonl, study.json and the sharing .gitignore atomically, and the log line.

Lanes are passed in by the commands layer (`lanes`, objects or modules with LANE, KINDS, detect(path) and
run(target, em, opts)); nothing in study/ imports a lane, so loading one never loads another and a lane that is not
built is simply not passed. This module never runs, loads or imports the target, and never calls git or a
subprocess: whether a folder is tracked by git is decided by the caller (`tracked`).
"""
import hashlib
import math
import os
import re
import secrets
import stat
import unicodedata
from pathlib import Path

from bp import core, evidence
from bp.core import BlueprintError, now_iso, sha256_bytes
from bp.learn import redact
from bp.study import keys, safety
from bp.version import TOOL_VERSION

LANE_KINDS = ("source", "web", "desktop", "mobile", "data")  # study kinds run by run_study from a target path
OWN_STATEMENT = "the user's own software"                    # --own
PROJECT_STATEMENT = "own project"                            # the source lane on the project or a tracked folder in it
AUTHORIZATION_MIN = 15
STATEMENT_MAX = 500
LANE_FILES = {"graph.json": "source"}   # the files a lane may hand over (Emitter.file) and the lane each belongs to
LANE_FILE_DEPTH = 40
NOTES_MAX = 200
ARTIFACT_MAX = 255
NOTE_LEN = 300
NOT_AUTHORIZED = ('State that you may analyse this target: --authorization "I wrote this app" or "the vendor\'s '
                  'licence allows analysis" (or --own).')


def proof_digest_bytes(data):
    """core.proof_digest of a file, computed from bytes already read (4.5): text (UTF-8, no NUL) with CRLF and lone CR
    as LF, anything else raw. Lanes read a file once and hash what they read."""
    text = b"\x00" not in data
    if text:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            text = False
    if text:
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return sha256_bytes(data)


def _file_digest(path, budget=None):
    """(raw sha256 digest, size) of a file, streamed; the target as a whole (5.1). With a budget the bytes count in
    bytes_hashed (coverage.bytesHashed, not the read budget) and the time limit is checked per MiB."""
    h, size = hashlib.sha256(), 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
            if budget is not None:
                budget.bytes_hashed += len(chunk)
                budget.check_time()
    return "sha256:" + h.hexdigest(), size


class Target:
    """What a lane reads (6.3). kind "folder" or "file"; name the basename; path the real path on this machine (never
    stored); digest and size for a file target (raw sha256 of the whole file, 5.1). files() lists a folder's files
    (safe, sorted: safety.walk, never .git, .hg, .svn; on the project root without .blueprint/); read(rel, cap)
    reads one (rel "." is a file target itself); zip() opens a file
    target that is an archive (SafeZip); digest_of(rel, data) is the digest rule of 5.1 for what was read.
    Every read counts in the study budget; skips found while listing go to on_skip(rel, reason, note).
    folders holds the target's path on this machine, as typed and resolved: a lane gives it to evidence.machine_path
    (the engine uses it itself for all that is stored)."""

    def __init__(self, path, budget, root=None, is_project_root=False, typed=None):
        self.path = Path(path)
        self.budget = budget
        self.root = Path(root) if root is not None else None
        self.is_project_root = is_project_root
        self.folders = tuple(dict.fromkeys(os.path.abspath(p) for p in (typed or path, path)))
        self.kind = "folder" if self.path.is_dir() else "file"
        self.name = self.path.name or "."
        self.digest = self.size = None
        self.hash_stopped = False
        if self.kind == "file":
            limit = budget.limits["hashBytes"]
            self.size = self.path.stat().st_size
            if self.size > limit:
                raise BlueprintError("target-unsupported", f"the target is larger than {limit // 2 ** 30} GiB, the "
                                     "largest file a study hashes and reads", next=f"{core.AGAIN} with a smaller target")
            try:
                self.digest, self.size = _file_digest(self.path, budget)
            except safety.Stop:
                self.hash_stopped = True  # no digest: freshness then works member by member
        self.on_skip = None
        self.on_note = None
        self._zip = None
        self.listed = set()  # the paths files() gave: Emitter.file tells a path from other text by them
        self.pruned = 0      # folders the last files() left out because of prune

    def files(self, prune=()):
        """The paths of a folder target, sorted. prune is a set of folder names (node_modules): such a folder, at any
        depth, is not entered, and its files do not count against the file limit. How many were left out is in pruned
        as soon as the first path is given, or when the listing ends or is stopped: say so in a note."""
        if isinstance(prune, str):
            raise TypeError("prune is a set of folder names, not one text")
        if self.kind != "folder":
            return
        self.pruned = 0
        # the project's own .blueprint folder (the plan, state, studies) is never part of what a study reads
        for rel in safety.walk(self.path, self.budget, skip=self._skip, note=self._note,
                               prune=(".blueprint",) if self.is_project_root else (), names=frozenset(prune),
                               left_out=self._left_out):
            self.listed.add(rel)
            yield rel

    def _left_out(self, rel):
        self.pruned += 1

    def _skip(self, rel, reason, note=None):
        if self.on_skip is not None:
            self.on_skip(rel, reason, note)

    def _note(self, text):
        if self.on_note is not None:
            self.on_note(text)

    def _locate(self, rel):
        """The real path of rel ("." is a file target itself), or the Skip every way of looking at it gives; checks
        the time limit."""
        if self.kind == "file":
            if rel != ".":
                raise safety.Skip(safety.MISSING)
            self.budget.check_time()
            return self.path
        if not evidence.safe_rel(rel) or rel == ".":
            raise safety.Skip("unsafe-path")
        full = self.path / rel
        real = os.path.normcase(os.path.realpath(full))
        base = os.path.normcase(os.path.realpath(self.path))
        if not real.startswith(base.rstrip(os.sep) + os.sep):
            raise safety.Skip("unsafe-path")
        self.budget.check_time()
        return full

    def read(self, rel, cap):
        return safety.read_file(self._locate(rel), cap, self.budget)

    def head(self, rel, n):
        """The first n bytes of a file, at most 64 KiB, whatever its size (6.3 G2). The bytes count in bytesRead, and
        a later read counts them again; the file is not counted as scanned."""
        return safety.read_head(self._locate(rel), max(0, min(int(n), self.budget.limits["headBytes"])), self.budget)

    def size_of(self, rel):
        """The size of a file in bytes (6.3 G2): opens nothing and counts nothing."""
        return safety.file_size(self._locate(rel))

    def zip(self):
        if self.kind != "file":
            raise safety.Skip("unsupported", "a folder is not an archive")
        if self._zip is None:
            self._zip = safety.SafeZip(self.path, self.budget)
        return self._zip

    def digest_of(self, rel, data):
        """The digest a record from rel carries (5.1): a file in a folder target by the proof rule; the single-file
        target itself ('.') its raw digest; an archive member (any depth) its raw bytes."""
        if self.kind == "folder" and "!/" not in rel:
            return proof_digest_bytes(data)
        if self.kind == "file" and rel == ".":
            return self.digest
        return sha256_bytes(data)

    def close(self):
        if self._zip is not None:
            self._zip.close()
            self._zip = None


def _whole_note(text):
    return safety.one_line(redact(safety.scrub(safety.clean_text(str(text)))[0]))


def _note_text(text):
    """A study note as stored: secrets scrubbed, paths, URLs, e-mails and tokens redacted (6.2: learn.redact applies to
    notes), one line, at most 300 characters."""
    return _whole_note(text)[:NOTE_LEN]


def _bare_name(v):
    """True for a value that can be a file's name (6.3 G3): not blank once spaces and format characters are taken out,
    not "." or "..", no drive prefix, at most 255 characters. Separators are refused by the record rules."""
    if not isinstance(v, str) or len(v) > ARTIFACT_MAX or v in (".", "..") or re.match(r"[A-Za-z]:", v):
        return False
    return not all(c.isspace() or unicodedata.category(c) == "Cf" for c in v)


class _TooLarge(Exception):
    """A lane's file is over its cap (Emitter.file)."""


class Emitter:
    """What a lane writes through (6.3). emit() builds a record with evidence.make_record and returns its id (the
    first of two records with one id wins, but for an excerpt it lacks); skip() counts a unit not read, by reason;
    note() adds a study note; missing() names an expected part that is absent. Records are kept in memory until the
    study is written; the caps of 6.2 keep the records with the lowest ids per kind and per study, so the kept set
    never depends on scan order."""

    def __init__(self, study_id, artifact, budget, by):
        self.study = study_id
        self.artifact = artifact
        self.budget = budget
        self.by = by
        self.records = {}
        self._kinds = {}
        self._over = set()
        self._limit = {}
        self._texts = {}
        self._alias = {}
        self._taken = {}
        self._notes = set()
        self._dropped = set()
        self._scrubbed_path = False
        self.lane = None       # the lane that is running (run_study): Emitter.file checks it
        self.target = None     # the target it reads
        self.lane_files = {}   # {name: text} for commit
        self._named = set()
        self._forms = None     # (target, the known folders' forms)
        self._refused = set()  # ids of records that named a folder of this machine
        self._bare = set()     # ids of records stored without their excerpt, which did
        self._unsaid = set()   # notes and missing parts that did
        self.coverage = evidence.empty_coverage()

    def text(self, path, text):
        """Register the text of the file at path once (safety.Prepared, linear); later emits for that path take
        their excerpt from it by line= (or col=, a character offset), in time proportional to the line. A line
        inside a private-key block gives <secret:private-key>. The last few texts are kept."""
        if len(self._texts) >= 4:
            self._texts.pop(next(iter(self._texts)))
        self._texts[path] = safety.Prepared(text)

    def prepared(self, path):
        """The prepared text (safety.Prepared) registered for path by text(), or None: the last few are kept."""
        return self._texts.get(path)

    def _on_machine(self, text, cut=False):
        """True when a text to be stored names a folder of this machine: the project root, the studied folder, the home
        or the temp folder (evidence.machine_path, its folders resolved once for a study). cut: the engine cut it."""
        if self._forms is None or self._forms[0] is not self.target:
            t = self.target
            self._forms = (t, evidence.known_folders(t.root if t else None, t.folders if t else ()))
        return evidence.names_folder(text, self._forms[1], cut)

    def _names_machine(self, rec):
        """True when anything of a record but its excerpt names a folder of this machine."""
        lims = rec["limitations"]
        ends = [rec["key"]] if evidence.KEY_CUT in lims else []  # the texts that were cut
        ends += [rec["claim"]] if evidence.CLAIM_CUT in lims else []
        ends += [v for v in rec["data"].values() if isinstance(v, str)] if evidence.DATA_TRIMMED in lims else []
        if any(self._on_machine(v, True) for v in ends):
            return True
        stack = [rec["key"], rec["claim"], rec["by"], lims, rec["data"]]
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                if self._on_machine(v):
                    return True
            elif isinstance(v, dict):
                stack.extend(v)
                stack.extend(v.values())
            elif isinstance(v, list):
                stack.extend(v)
        return False

    def shown_path(self, path):
        """The path as stored: a path holding a credential-like string is stored with the match replaced, and a
        second path that scrubs to the same text gets ~2 after its first placeholder (~3, ...), in the order the lane
        emits them (sorted, 6.3): two files never collapse into one, and nothing of the secret is stored."""
        if not isinstance(path, str):
            return path
        shown = self._alias.get(path)
        if shown is None:
            scrubbed = safety.final(safety.clean_text(path))
            if scrubbed == safety.clean_text(path):
                return path
            n = self._taken[scrubbed] = self._taken.get(scrubbed, 0) + 1
            shown = scrubbed if n == 1 else scrubbed.replace(">", f">~{n}", 1)
            self._alias[path] = shown
            if not self._scrubbed_path:
                self._scrubbed_path = True
                self.note("a path held a credential-like string; it is stored with the match replaced")
        return shown

    _shown_path = shown_path  # as in safety: until the lanes have moved

    def emit(self, kind, key, claim, *, path, digest, basis="observed", line=None, offset=None, excerpt=None,
             data=None, limitations=(), coverage="complete", links=(), by=None, col=None, artifact=None):
        """Store one record and return its id, or None when the record rules refuse a value or when its key, claim,
        limitations, data or by, as they would be stored, name a folder of this machine (counted; one study note at
        the end; another record with the same id is judged by itself). When only its excerpt names one, the record is
        stored without the excerpt (counted in a note of its own): the line and the digest still say where. The first of
        two records with one id stays, but takes the other's clean excerpt when it has none. This is the last guard: a lane leaves such a fact out itself, or changes it. artifact (importers
        only, 6.3 G3) is stored as source.artifact in place of the target's name: a bare name (_bare_name); anything else is
        refused like any bad value, never cut."""
        ready = cut = False
        prepared = self.prepared(path) if excerpt is None else None
        if prepared is not None and (line is not None or col is not None):
            try:
                excerpt, cut = prepared.excerpt_at(col) if col is not None else prepared.excerpt_of(line)
                excerpt, ready = excerpt or None, True
            except (TypeError, ValueError):
                excerpt = None
        name = self.artifact
        if artifact is not None:
            name = artifact if _bare_name(artifact) else None  # None is refused below
        src = {"artifact": name, "path": self.shown_path(path), "line": line, "offset": offset,
               "digest": digest, "excerpt": excerpt}
        try:
            rec = evidence.make_record(self.study, kind, key, claim, basis, src, data, limitations, coverage, links,
                                       by=by or self.by, excerpt_ready=ready)
        except (ValueError, TypeError):
            # a value the record rules refuse (an empty key, a path that is not relative, ...) never ends the study;
            # the note never quotes the value
            valid = isinstance(kind, str) and evidence.KIND.fullmatch(kind)
            self.skip(".", "malformed", f"a {kind} record was not stored: a value the record rules refuse" if valid
                      else "a record with an invalid kind was not stored")
            return None
        rid, stored = rec["id"], rec["source"]["excerpt"]
        if stored and not ready:  # the lane's text, one character less when a space at its end was dropped
            cut = len(stored) >= safety.LIMITS["excerpt"] - 1
        if self._names_machine(rec):
            self._refused.add(rid)
            return None
        old = self.records.get(rid)
        if old is not None:  # the first one stays; only an excerpt it lacks is taken, so their order does not count
            if stored and old["source"]["excerpt"] is None:
                if self._on_machine(stored, cut):
                    self._bare.add(rid)
                else:
                    old["source"]["excerpt"] = stored
                    self._bare.discard(rid)
            return rid
        cap = self.budget.limits["evidencePerKind"]
        if kind in self._limit and rid > self._limit[kind]:
            return rid  # past the per-kind cap and above every kept id: it can never be kept
        self.budget.evidence(kind)
        if stored and self._on_machine(stored, cut):  # a neighbour on the line of a bundle: the fact itself is good
            rec["source"]["excerpt"] = None
            self._bare.add(rid)
        self.records[rid] = rec
        ids = self._kinds.setdefault(kind, [])
        ids.append(rid)
        if len(ids) > 2 * cap:
            self._prune(kind, cap)
        return rid

    def file(self, name, data):
        """Hand the engine a JSON object to store beside the study's records (6.3 G1): written by commit in the same
        locked step. True when it will be stored; False, with a study note, when it is over 32 MiB or
        when any string in it, as it would be stored, names a folder of this machine; a path that Target.files gave is
        relative to the target and is not checked, as source.path is not. Every string in it,
        keys included, is scrubbed like any stored string, and a path is named as emit names it. A name off the list,
        the wrong lane, a second call with one name, or a value that is not a JSON object is a bug of the lane."""
        if not isinstance(name, str) or LANE_FILES.get(name) is None or LANE_FILES[name] != self.lane:
            raise RuntimeError(f"the lane {self.lane!r} may not store the file {name!r}")
        if name in self._named:
            raise RuntimeError(f"the lane handed over {name} twice")
        self._named.add(name)
        if not isinstance(data, dict):
            raise RuntimeError(f"{name} must be a JSON object")
        cap = self.budget.limits["laneFileBytes"]
        room, seen = [cap - 1], {}  # what is left of the cap; the file ends with a line feed
        listed = self.target.listed if self.target is not None else ()
        bad, first = [0], []  # strings that name a folder of this machine; the file whose entry held the first one

        def spend(n):  # at least this many bytes of the file
            room[0] -= n
            if room[0] < 0:
                raise _TooLarge

        def spend_brackets(count, depth, more):  # brackets, line feeds, indentation and commas, as dump_json writes them
            spend(2 + (count * (2 * depth + 2 + more) + 2 * (depth - 1) if count else 0))

        def text(s, entry):
            spend(len(s) + 2)
            if s not in seen:
                path = s in self._alias or s in listed
                out = safety.clean_text(self.shown_path(s)) if path else safety.final(safety.clean_text(s))
                seen[s] = out, s not in listed and self._on_machine(out)
            out, names = seen[s]
            if names:
                bad[0] += 1
                if entry is not None and not first:
                    first.append(text(entry, None))
            return out

        def clean(v, depth, entry=None):
            if depth > LANE_FILE_DEPTH:
                raise RuntimeError(f"{name} is nested deeper than {LANE_FILE_DEPTH} levels")
            if isinstance(v, str):
                return text(v, entry)
            if isinstance(v, dict):
                spend_brackets(len(v), depth, 2)  # and ": " after each key
                out, used = {}, {}
                for k, x in v.items():
                    if not isinstance(k, str):
                        raise RuntimeError(f"{name} holds a key that is not text")
                    key = plain = text(k, entry)
                    while key in out:  # two keys that scrub to one text: both are kept
                        n = used[plain] = used.get(plain, 1) + 1
                        key = f"{plain}~{n}"
                    out[key] = clean(x, depth + 1, k if k in listed else entry)
                return out
            if isinstance(v, (list, tuple)):
                spend_brackets(len(v), depth, 0)
                return [clean(x, depth + 1, entry) for x in v]
            spend(1)
            if v is None or isinstance(v, (bool, int)):
                return v
            if isinstance(v, float):
                return v if math.isfinite(v) else None
            raise RuntimeError(f"{name} holds a {type(v).__name__}, which is not JSON")
        try:
            cleaned = clean(data, 1)
            try:
                body = evidence.dump_json(cleaned)
                size = len(body.encode("utf-8"))
            except ValueError as e:  # a whole number too long to write: not a parse error of the target
                raise RuntimeError(f"{name} holds a value that is too long to write ({type(e).__name__})") from None
            if size > cap:
                raise _TooLarge
        except _TooLarge:
            self.note(f"{name} is larger than {cap // safety.MIB} MiB and was not stored", force=True)
            return False
        if bad[0]:
            where = f", the first in the entry of {first[0]}" if first else ""
            self._add_note(_note_text(f"{name} named a folder of this machine in {bad[0]} "
                                      f"string{'s' if bad[0] != 1 else ''}{where}, and was not stored"), True)
            return False
        self.lane_files[name] = body
        return True

    def _prune(self, kind, cap):
        ids = sorted(self._kinds[kind])
        for rid in ids[cap:]:
            del self.records[rid]
        self._kinds[kind] = ids[:cap]
        self._limit[kind] = ids[cap - 1]
        self._over.add(kind)

    def skip(self, path, reason, note=None):
        if reason == safety.MISSING:  # what a read raises when the file went away after it was listed
            reason, note = "error", note or "disappeared while reading"
        if reason not in safety.SKIP_REASONS:
            raise ValueError(f"unknown skip reason {reason!r}")
        cov = self.coverage
        cov["filesSkipped"] += 1
        cov["skipped"][reason] = cov["skipped"].get(reason, 0) + 1
        if note:
            self.note(note)

    def note(self, text, force=False):
        """Add a study note; one that names a folder of this machine is counted instead."""
        self._add_note(self._sayable(text), force)

    def _sayable(self, text):
        """The text of a note or missing part as stored, or "" (and counted) when it names a folder of this machine."""
        whole = _whole_note(text)
        if self._on_machine(whole[:NOTE_LEN], len(whole) > NOTE_LEN):
            self._unsaid.add(whole)
            return ""
        return whole[:NOTE_LEN]

    def _add_note(self, text, force):
        if not text or text in self._notes:
            return
        if len(self._notes) >= NOTES_MAX and not force:
            self._dropped.add(text)
            return
        self._notes.add(text)
        self.coverage["notes"].append(text)

    def missing(self, part):
        part = self._sayable(part)
        if part and part not in self.coverage["missing"]:
            self.coverage["missing"].append(part)

    def finish(self):
        """The records to store (sorted by id, after the caps) and the coverage."""
        cap, total = self.budget.limits["evidencePerKind"], self.budget.limits["evidence"]
        cov = self.coverage
        for kind in sorted(self._kinds):
            if len(self._kinds[kind]) > cap:
                self._prune(kind, cap)
            if kind in self._over:
                self.note(f"{kind}: more than {cap} records; the {cap} with the lowest ids were kept", force=True)
        kept = sorted(self.records)
        if len(kept) > total:
            for rid in kept[total:]:
                del self.records[rid]
            kept = kept[:total]
            self.note(f"more than {total} records; the {total} with the lowest ids were kept", force=True)
            self._over.add("*")
        if self._over:
            cov["truncated"] = True
            cov["stoppedBy"] = cov["stoppedBy"] or "evidence-limit"
        cov["bytesHashed"] = self.budget.bytes_hashed
        cov["filesSeen"] = self.budget.files_seen
        cov["filesScanned"] = self.budget.files_scanned
        cov["bytesRead"] = self.budget.bytes_read
        cov["skipped"] = dict(sorted(cov["skipped"].items()))
        if self.budget.hardlinks:
            self.note(f"{self.budget.hardlinks} file(s) read have more than one hard link (another name may be "
                      "outside the target)", force=True)
        if self._refused:
            n = len(self._refused)
            self.note(f"{n} record{'s' if n != 1 else ''} that named a folder of this machine "
                      f"{'were' if n != 1 else 'was'} not stored", force=True)
        n = len(self._bare.intersection(kept))
        if n:
            self.note(f"{n} excerpt{'s' if n != 1 else ''} named a folder of this machine and "
                      f"{'were' if n != 1 else 'was'} left out", force=True)
        if self._unsaid:
            n = len(self._unsaid)
            self.note(f"{n} study note{'s' if n != 1 else ''} or missing part{'s' if n != 1 else ''} that named a folder "
                      f"of this machine {'were' if n != 1 else 'was'} not stored", force=True)
        if self._dropped:
            cov["notes"].append(f"{len(self._dropped)} more notes not kept")
        return [self.records[r] for r in kept], cov


# ------------------------------------------------------------------------------------------------ authorization

def check_statement(root, authorization):
    """Refuse an --authorization statement that names a place on this machine (usage, 64): it is stored in study.json
    and shown in the map (R4-m4). The commands call it for every subcommand that takes a statement."""
    if isinstance(authorization, str) and evidence.typed_path(root, authorization):
        raise BlueprintError("usage", "the --authorization statement holds a path on this machine; nothing was stored. "
                             "State the permission in words", code=64, next=f"{core.AGAIN} with the permission in words")


def authorize(kind, target_is_root, tracked, authorization=None, own=False, root=None):
    """The authorization of a study (6.1) as stored, and whether the target is the user's own. Only the source lane
    on the project root, or on a folder inside it that git tracks (`tracked`, decided by the caller), is implicitly
    the user's own. Anything else needs --own or an --authorization statement of at least 15 characters (stored with
    learn.redact and secrets scrubbed, otherwise verbatim); without one: not-authorized (exit 3). With a root the
    statement must not name a place on this machine (check_statement)."""
    if root is not None:
        check_statement(root, authorization)
    statement = safety.one_line(authorization) if isinstance(authorization, str) else None
    if statement is not None and len(statement) > STATEMENT_MAX:
        raise BlueprintError("usage", f"the --authorization statement must be at most {STATEMENT_MAX} characters",
                             code=64, next=f"{core.AGAIN} with a shorter statement")
    implicit = kind == "source" and (target_is_root or tracked)
    if statement is not None and len(statement.strip()) < AUTHORIZATION_MIN:
        raise BlueprintError("not-authorized", f"the --authorization statement must be at least {AUTHORIZATION_MIN} "
                             "characters, in the user's own words. " + NOT_AUTHORIZED, code=3,
                             next=f'{core.AGAIN} with --authorization "<what the user said>" or --own')
    if own:
        text, mine = OWN_STATEMENT, True
    elif statement is not None:
        # scrubbed before redact too: it takes a URL apart, and its password would no longer be seen
        text, mine = safety.scrub(redact(safety.scrub(safety.clean_text(statement))[0]))[0], implicit
    elif implicit:
        text, mine = PROJECT_STATEMENT, True
    else:
        raise BlueprintError("not-authorized", NOT_AUTHORIZED, code=3,
                             next=f'{core.AGAIN} with --authorization "<what the user said>" or --own')
    return {"statement": text, "by": None, "at": now_iso()}, mine


# ------------------------------------------------------------------------------------------------ the study record

def default_id(target_path):
    """S- + slug of the target's basename without its extension (6.1)."""
    p = Path(target_path)
    name = p.stem if p.is_file() else p.name
    return "S-" + core.slug(safety.scrub(safety.clean_text(name))[0] or "project")


def check_new_id(root, sid, replace):
    """The id a new study may take: a study id (whole value), not S-notes, and not taken unless replace."""
    if not evidence.is_study_id(sid):
        raise BlueprintError("usage", "--id must be S- then lowercase letters, digits and hyphens (at most 50 "
                             "characters)", code=64, next=f"{core.AGAIN} with a valid --id")
    if sid == evidence.NOTES:
        raise BlueprintError("usage", "S-notes is reserved for evidence add; choose another --id", code=64,
                             next=f"{core.AGAIN} with another --id")
    folder = evidence.studies_dir(root) / sid
    if not replace and (folder / evidence.STUDY_FILE).exists():
        raise BlueprintError("study-exists", f"study {sid} exists already", entry=f"study {sid}",
                             next=f"{core.AGAIN} with --replace to study it again, or with another --id")
    return sid


def study_record(sid, kind, target, authorization, own, lanes, limits, coverage, records, at=None):
    """study.json (6.1)."""
    rel = None
    if target.root is not None:
        try:
            r = os.path.relpath(os.path.realpath(target.path), os.path.realpath(target.root))
            if not (r == ".." or r.startswith(".." + os.sep) or os.path.isabs(r)):
                rel = safety.final(safety.clean_text(r.replace(os.sep, "/")))  # as every stored path (R4-m3)
        except ValueError:
            rel = None
    return {"id": sid, "kind": kind,
            "target": {"name": safety.scrub(safety.clean_text(target.name))[0], "path": rel, "digest": target.digest,
                       "size": target.size, "own": own},
            "authorization": authorization, "tool": TOOL_VERSION, "at": at or now_iso(),
            "lanes": list(lanes), "limits": dict(limits), "coverage": coverage,
            "counts": evidence.counts_of(records)}


def _cited(root):
    """Evidence ids cited by any behaviours.json and by unknowns[].evidenceFor/evidenceAgainst of the plan; None when
    one of them cannot be read (then every old record is kept, superseded: fail closed, 5.5)."""
    cited = set()
    plan, problem = evidence._read_json_file(core.bp_dir(Path(root)) / "blueprint.json")
    if problem:
        return None
    for u in (plan.get("unknowns") if isinstance(plan, dict) and isinstance(plan.get("unknowns"), list) else []):
        for key in ("evidenceFor", "evidenceAgainst"):
            vals = u.get(key) if isinstance(u, dict) else None
            if isinstance(vals, list):
                cited.update(x for x in vals if isinstance(x, str))
    for sid in evidence.study_ids(root):
        beh, problem = evidence.read_behaviours(root, sid)
        if problem:
            return None
        for b in beh:
            ev = b.get("evidence") if isinstance(b, dict) else None
            if isinstance(ev, list):
                cited.update(x for x in ev if isinstance(x, str))
    return cited


def _lane_file_path(folder, name):
    """Where a lane's file goes. A folder in its place is write-failed, before anything is written; a link or a named
    pipe there is removed itself, never opened or followed."""
    path = folder / name
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return path
    if stat.S_ISDIR(mode) and not safety.is_link(path):
        label = f".blueprint/studies/{folder.name}/{name}"
        raise BlueprintError("write-failed", f"{label} is a folder; nothing was written", entry=label,
                             next=f"move it away, then {core.AGAIN}")
    return path


def _remove_held(path):
    try:
        core._retry_windows(os.unlink, path)
    except FileNotFoundError:
        pass
    except OSError as e:
        label = f".blueprint/studies/{path.parent.name}/{path.name}"
        raise BlueprintError("write-failed", f"cannot remove the old {label} ({e.strerror or e}); nothing was "
                             "written", entry=label, next=f"make it writable, then {core.AGAIN}") from None


TRACES = "traces"  # what study trace writes, from the graph (6.4)
_OLD_TRACES = re.compile(r"traces\.[0-9]{1,20}-[0-9a-f]{8}\.tmp")  # the names _set_aside gives


def _set_aside(folder):
    """Take the old traces out of a study in one step, by renaming their folder to a name git ignores: it is gone, or,
    when that fails, untouched. The new path, or None when there were none."""
    path, aside = folder / TRACES, folder / f"{TRACES}.{os.getpid()}-{secrets.token_hex(4)}.tmp"
    if not os.path.lexists(path):
        return None
    try:
        core._retry_windows(os.rename, path, aside)
    except OSError as e:
        label = f".blueprint/studies/{folder.name}/{TRACES}"
        raise BlueprintError("write-failed", f"cannot remove the old {label} ({e.strerror or e}); nothing was written",
                             entry=label, next=f"close what uses it, then {core.AGAIN}") from None
    return aside


def _drop(path):
    """Delete a folder set aside, read-only files too; a link in it is removed itself, never followed. A file's mode is
    changed only when its removal was refused and it has no other name (a hard link shares its mode with a file that
    may lie outside the study). What cannot be deleted stays under its .tmp name, which nothing reads, until the next
    study."""
    todo, folders = [path], []
    while todo:
        p = todo.pop()
        try:
            if safety.is_link(p):
                os.unlink(p)
            elif os.path.isdir(p):
                folders.append(p)
                todo.extend(e.path for e in os.scandir(p))
            else:
                try:
                    os.unlink(p)
                except PermissionError:
                    if os.lstat(p).st_nlink > 1:
                        raise
                    os.chmod(p, stat.S_IREAD | stat.S_IWRITE)
                    os.unlink(p)
        except OSError:
            continue
    for p in reversed(folders):
        try:
            os.rmdir(p)
        except OSError:
            continue


def commit(root, study, records, replace=False, files=None):
    """Write a study in one step under core.state_lock (5.5): with replace, the old records that are cited (or all of
    them, when a citation source cannot be read) and not emitted again are kept with superseded: true; then
    evidence.jsonl, study.json (last, so a study.json always describes complete evidence) and the sharing
    .gitignore are written atomically, and the log line appended. A study that exists without replace is
    study-exists, checked again inside the lock. files ({name: text}, the names of LANE_FILES) are a lane's own files:
    written after evidence.jsonl and before study.json. An old file of that list is removed before anything is written,
    given again or not, so at no point does an old one stand beside new evidence; when it cannot be removed, nothing
    is written and the old study is whole. The study's traces/ goes in the same step, by the same rule: it describes
    the old graph. A traces that is a link is refused before anything is changed."""
    files = dict(files or {})
    if not set(files) <= set(LANE_FILES):
        raise RuntimeError("commit() takes only the files of LANE_FILES")
    sid = study["id"]
    new = {r["id"]: r for r in records}
    with core.state_lock(root):
        folder = evidence.studies_dir(root) / sid
        if (folder / evidence.STUDY_FILE).exists() and not replace:
            raise BlueprintError("study-exists", f"study {sid} exists already", entry=f"study {sid}",
                                 next=f"{core.AGAIN} with --replace to study it again, or with another --id")
        places = {name: _lane_file_path(folder, name) for name in sorted(LANE_FILES)}
        if safety.is_link(folder / TRACES):
            label = f".blueprint/studies/{sid}/{TRACES}"
            raise BlueprintError("write-failed", f"{label} is a link; nothing was written", entry=label,
                                 next=f"move it away, then {core.AGAIN}")
        if replace and folder.is_dir():
            cited = _cited(root)
            for old in evidence.load(root, sid):
                if old["id"] in new or (cited is not None and old["id"] not in cited):
                    continue
                new[old["id"]] = dict(old, superseded=True)
        out = evidence.sort_records(list(new.values()))
        study = dict(study, counts=evidence.counts_of(out))
        evidence.ensure_dir(root, sid)  # a study folder that is a link is refused before anything in it is removed
        aside = _set_aside(folder)
        try:
            for path in places.values():
                _remove_held(path)
        except BaseException as e:
            if aside is not None:
                try:
                    core._retry_windows(os.rename, aside, folder / TRACES)
                except OSError:  # it stays under its .tmp name: say so
                    if isinstance(e, BlueprintError):
                        raise BlueprintError(
                            e.error, e.message.replace("nothing was written", "the study's records were not changed, but "
                                                       f"its {TRACES} could not be put back and are in {aside.name}"),
                            entry=e.entry, next=f"rename {aside.name} back to {TRACES}, make {e.entry} writable, then "
                                                f"{core.AGAIN}") from None
            raise
        try:
            evidence.write_records_held(root, sid, out)
            for name in sorted(files):
                evidence.write_text(places[name], files[name])
            evidence.write_study_held(root, study)
            evidence.sharing_held(root, sid, study["target"]["own"] is True)
        finally:
            for path in sorted(folder.glob(TRACES + ".*.tmp")):  # also what an interrupted study left
                if _OLD_TRACES.fullmatch(path.name):
                    _drop(path)
        core.append_log(root, {"event": "study", "study": sid, "kind": study["kind"], "lanes": study["lanes"],
                               "evidence": study["counts"]["evidence"]})
    return study


def run_study(root, kind, target_path, study_id=None, authorization=None, own=False, replace=False,
              time_limit=300, lanes=None, *, tracked=False, opts=None, clock=None):
    """Study a target and store the result (6.3): the target is checked (target-not-found; a link is
    target-unsupported), authorized (6.1), read by every lane in order with one Budget (a Stop sets stoppedBy and
    truncated and ends the reading), and the records are written in one locked step (commit). Returns the study
    record. `lanes` are lane objects (LANE, detect, run); `tracked` says the target is a folder git tracks inside the
    project (decided by the caller, which may run git); `opts` is passed to every lane, with projectRoot,
    isProjectRoot and study added."""
    started = now_iso()
    root = Path(root)
    lanes = list(lanes or [])
    raw = Path(target_path)
    if not os.path.lexists(raw):
        raise BlueprintError("target-not-found", "nothing exists at the target path given",
                             next=f"{core.AGAIN} with the path of a folder or file that exists")
    if safety.is_link(raw) and os.path.normcase(os.path.realpath(raw)) != os.path.normcase(os.path.realpath(root)):
        raise BlueprintError("target-unsupported", "the target is a link; links are never followed. Give the path "
                             "of the folder or file itself", next=f"{core.AGAIN} with the real path")
    real = Path(os.path.realpath(raw))
    if not (real.is_dir() or real.is_file()):
        raise BlueprintError("target-unsupported", "the target is neither a folder nor a regular file",
                             next=f"{core.AGAIN} with the path of a folder or file")
    is_root = os.path.normcase(str(real)) == os.path.normcase(os.path.realpath(root))
    try:
        t = int(time_limit)
    except (TypeError, ValueError, OverflowError):
        t = -1
    if not (0 < t <= safety.LIMITS["timeLimitMax"]):
        raise BlueprintError("usage", f"--time-limit must be a whole number of seconds from 1 to "
                             f"{safety.LIMITS['timeLimitMax']}", code=64, next=f"{core.AGAIN} with another value")
    auth, mine = authorize(kind, is_root, tracked, authorization, own, root)
    for lane in lanes:
        detect = getattr(lane, "detect", None)
        if callable(detect) and not detect(real):
            name = getattr(lane, "LANE", None) or kind
            formats = getattr(lane, "FORMATS", None)
            raise BlueprintError("target-unsupported", f"the {name} lane does not recognise this target"
                                 + (f"; it reads {formats}" if isinstance(formats, str) and formats else "")
                                 + ". For other apps use the tier C import: study import <path> --from "
                                 "rea|jadx|apktool", next=f"{core.AGAIN} with a target this lane reads")
    sid = check_new_id(root, study_id or default_id(real), replace)
    limits = dict(safety.LIMITS, timeLimit=t)
    budget = safety.Budget(limits, clock=clock) if clock is not None else safety.Budget(limits)
    target = Target(real, budget, root=root, is_project_root=is_root, typed=raw)
    lane_names = [getattr(lane, "LANE", None) or getattr(lane, "__name__", "lane").rsplit(".", 1)[-1]
                  for lane in lanes]
    em = Emitter(sid, "." if target.kind == "folder" else target.name, budget,
                 f"tool:{lane_names[0] if lane_names else kind}@{TOOL_VERSION}")
    em.target = target
    target.on_skip = em.skip
    target.on_note = em.note
    if target.hash_stopped:
        em.note("the time limit was reached while the target was hashed; it has no digest, so freshness is checked "
                "member by member", force=True)
    if safety.scrub(safety.clean_text(target.name))[1]:
        em.note("the target's name held a credential-like string; it is stored with the match replaced")
    run_opts = dict(opts or {}, projectRoot=root, isProjectRoot=is_root, study=sid)
    try:
        for lane, name in zip(lanes, lane_names):
            em.by = getattr(lane, "BY", None) or f"tool:{name}@{TOOL_VERSION}"
            em.lane = name
            try:
                lane.run(target, em, run_opts)
            except safety.Skip as e:
                em.skip(".", e.reason if e.reason in safety.SKIP_REASONS else "error", e.note)
            except safety.PARSE_ERRORS as e:  # a lane that let a parser error escape: its unit, not the study, is lost
                em.skip(".", "malformed", f"the {name} lane stopped on malformed input ({type(e).__name__})")
    except safety.Stop as e:
        em.coverage["truncated"] = True
        em.coverage["stoppedBy"] = e.stoppedBy
        em.note(f"stopped by the {e.stoppedBy}; what was read before is kept", force=True)
    finally:
        target.close()
    records, coverage = em.finish()
    study = study_record(sid, kind, target, auth, mine, lane_names, limits, coverage, records, at=started)
    return commit(root, study, records, replace, em.lane_files)


# ------------------------------------------------------------------------------------------------ manifest_facts

_MAIN, _LAUNCHER = "android.intent.action.MAIN", "android.intent.category.LAUNCHER"
_VIEW, _BROWSABLE = "android.intent.action.VIEW", "android.intent.category.BROWSABLE"
SETTINGS = ("usesCleartextTraffic", "debuggable", "allowBackup", "networkSecurityConfig")


def _local(name):
    """An element or attribute name without its namespace: '{uri}name', 'android:name' and 'name' are 'name'."""
    s = str(name)
    if s.startswith("{") and "}" in s:
        s = s.split("}", 1)[1]
    return s.split(":", 1)[1] if ":" in s else s


def _as_text(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(int(v))
    return str(v)


def _as_int(v):
    """versionCode, minSdk, targetSdk (6.7): an integer when the value is all decimal digits, else the text as
    written; absent: None."""
    if v is None:
        return None
    if isinstance(v, int) and not isinstance(v, bool):
        return int(v)
    s = _as_text(v)
    return int(s) if s.isascii() and s.isdigit() else s


def _as_bool(v):
    """exported, launcher, autoVerify (6.7): a boolean when the value is true or false (any case), else None."""
    if isinstance(v, bool):
        return v
    s = v.lower() if isinstance(v, str) else None
    return {"true": True, "false": False}.get(s)


def _tree(elements):
    """Nodes {name, attrs, children} from [(depth, name, attrs)]; entries of another shape are left out."""
    nodes, stack = [], []
    for item in elements if isinstance(elements, (list, tuple)) else []:
        if not (isinstance(item, (list, tuple)) and len(item) == 3 and isinstance(item[0], int)
                and isinstance(item[1], str) and isinstance(item[2], dict)):
            continue
        depth, name, attrs = item
        node = {"name": _local(name), "attrs": {_local(k): v for k, v in attrs.items()}, "children": []}
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if stack:
            stack[-1][1]["children"].append(node)
        stack.append((depth, node))
        nodes.append(node)
    return nodes


def _qualify(name, package):
    """A component name resolved against the package: '.Name' and 'Name' (no dot) belong to it (6.7)."""
    if not isinstance(name, str) or not name:
        return None
    if name.startswith("."):
        return (package or "") + name
    if "." not in name and package:
        return f"{package}.{name}"
    return name


def _names(node, child):
    return [c["attrs"].get("name") for c in node["children"] if c["name"] == child]


def manifest_facts(elements, em, *, path, digest, by, basis="observed", limitations=()):
    """The Android rows of 6.7 (mobile.package, permission, screen, service, deeplink, setting) from manifest
    elements in the axml.parse shape [(depth, name, attrs)]: from AXML, aapt2 proto manifests and text manifests
    alike (attribute names with or without a namespace). Value types as 6.7 says. Returns the ids emitted."""
    nodes = _tree(elements)
    manifest = next((n for n in nodes if n["name"] == "manifest"), None)
    if manifest is None:
        return []
    out = []
    lims = list(limitations)

    def emit(kind, key, claim, data):  # a key the record rules refuse becomes a malformed skip (Emitter.emit)
        out.append(em.emit(kind, key, claim, path=path, digest=digest, basis=basis, data=data, limitations=lims,
                           by=by))

    attrs = manifest["attrs"]
    package = attrs.get("package") if isinstance(attrs.get("package"), str) else None
    sdk = next((c["attrs"] for c in manifest["children"] if c["name"] == "uses-sdk"), {})
    if package:
        emit("mobile.package", package, f"The Android app's package is {package}.",
             {"versionName": _as_text(attrs.get("versionName")), "versionCode": _as_int(attrs.get("versionCode")),
              "minSdk": _as_int(sdk.get("minSdkVersion")), "targetSdk": _as_int(sdk.get("targetSdkVersion"))})
    for name in _names(manifest, "uses-permission"):
        if isinstance(name, str):
            emit("mobile.permission", name, f"The app requests the permission {name}.", {})
    for app in (c for c in manifest["children"] if c["name"] == "application"):
        for setting in SETTINGS:
            if setting in app["attrs"]:
                value = _as_text(app["attrs"][setting])
                emit("mobile.setting", setting, f"The application sets {setting} to {value}.", {"value": value})
        for comp in app["children"]:
            cname = _qualify(comp["attrs"].get("name"), package)
            filters = [c for c in comp["children"] if c["name"] == "intent-filter"]
            exported = _as_bool(comp["attrs"].get("exported"))
            if comp["name"] in ("activity", "activity-alias") and cname:
                launcher = any(_MAIN in _names(f, "action") and _LAUNCHER in _names(f, "category") for f in filters)
                emit("mobile.screen", cname, f"The app has the screen {cname}.",
                     {"exported": exported, "launcher": launcher})
            elif comp["name"] in ("service", "receiver", "provider") and cname:
                emit("mobile.service", cname, f"The app declares the {comp['name']} {cname}.",
                     {"type": comp["name"], "exported": exported})
            for f in filters:
                if _VIEW not in _names(f, "action") or _BROWSABLE not in _names(f, "category"):
                    continue
                datas = [c["attrs"] for c in f["children"] if c["name"] == "data"]
                schemes = [d["scheme"] for d in datas if isinstance(d.get("scheme"), str) and d["scheme"]]
                hosts = [d["host"] for d in datas if isinstance(d.get("host"), str) and d["host"]]
                paths = [d[k] for d in datas for k in ("path", "pathPrefix", "pathPattern")
                         if isinstance(d.get(k), str) and d[k]]
                auto = _as_bool(f["attrs"].get("autoVerify"))
                for scheme in schemes:
                    for host in hosts or [None]:
                        for p in (paths if host else []) or [None]:
                            key = f"{scheme}://" + (host or "") + ("" if p is None else (p if p.startswith("/")
                                                                                          else "/" + p))
                            emit("mobile.deeplink", key, f"The app opens links to {key}.",
                                 {"activity": cname, "autoVerify": auto})
    return out
