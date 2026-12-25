"""study.trace: `study trace <seed> --study S [--depth N]` (contract 6.4). From a route, a path, a symbol or a literal
it walks the import graph of a source study: what the seed files use, what uses them, which tests reach them, and the
environment variables and tables they touch.

graph.json, study.json and evidence.jsonl are files a user can edit or damage, so every value read here is type-checked
(1.8 rule 10): a graph that is no JSON object is bad-study, a wrong type inside it is read as empty and said in the
limitations. Reading the graph, looking for the seed and walking the graph each stop at the time limit of 6.2, with a
limitation. Everything is computed first; then one hold of core.state_lock checks that the graph is still the one that
was read and writes traces/<slug>-<hash>.json, the new trace.file records, the counts of the study and the log line.
"""
import hashlib
import os
import re
import stat
from pathlib import Path

from bp import core, evidence
from bp.core import BlueprintError
from bp.study import engine, jsscan, keys, safety
from bp.version import TOOL_VERSION

KINDS = {"trace.file": "a file a traced seed uses, is used by, or is tested by"}
ROLES = ("seed", "uses", "used-by", "test")
GRAPH = "graph.json"
DEPTH_MAX = 6
USED_BY_DEPTH = 2
TEST_DEPTH = 2
SEEDS_MAX = 20
LINKS_MAX = 20         # route records a trace.file record links to
SEED_LEN = 500
PATH_MAX = 4096
DEFINITION = r"\b(?:def|function|fn|class|func|const|let|var|interface|type|struct)\s+"  # then the seed, whole
# the files a symbol (code only) and a literal are looked for in: what the source lane reads. A lane is never imported
# (1.2), so the list stands here too; a test compares the two.
CODE_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".rs", ".go", ".rb", ".php", ".java", ".kt", ".cs",
            ".sql", ".prisma", ".vue", ".svelte", ".swift", ".dart", ".ex", ".exs", ".scala")
TEXT_EXT = CODE_EXT + (".json", ".toml", ".yaml", ".yml", ".gradle", ".kts", ".xml", ".html", ".md")
TEXT_NAMES = ("Gemfile", "go.mod", "pubspec.yaml")
_ROUTE = re.compile(r"(?:([A-Za-z]{1,10})[ \t]{1,20})?(/\S{0,500})")
_PARAMETER = re.compile(r"\{[^{}/*]{0,500}(\*?)\}")


def command(sub, args, root):
    """`study trace` (commands/study.py calls it)."""
    result, lines = trace(Path(root), args.seed, args.study, args.depth)
    core.emit(args, getattr(args, "cmd", None) or f"study {sub}", result, lines)


def trace(root, seed, sid, depth=3):
    """(the object of traces/<slug>-<hash>.json, the lines to print); writes the trace."""
    if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= DEPTH_MAX:
        raise _usage(f"--depth must be a whole number from 1 to {DEPTH_MAX}")
    seed = safety.clean_text(seed).strip() if isinstance(seed, str) else ""
    if not seed or len(seed) > SEED_LEN or evidence.CONTROL.search(seed):
        raise _usage(f"the seed must be one line of 1 to {SEED_LEN} characters: a route, a path, a symbol or a text")
    if evidence.machine_path(root, seed):  # a studied folder outside the project is not known here, nor is it searched
        raise _usage("the seed names a path on this machine; give a path relative to the studied folder")
    study = evidence.load_study(root, sid)
    graph = _Graph(root, sid, study)
    records = [r for r in evidence.load(root, sid) if r.get("superseded") is not True]
    limits = list(graph.limits)
    coverage = study.get("coverage")
    if isinstance(coverage, dict) and coverage.get("truncated") is True:
        limits.append("the study was stopped by a limit, so its import graph may not be complete")

    route_keys = _route_keys(graph, seed, limits)
    seeds = sorted(p for p, found in graph.routes.items() if route_keys & set(found))
    if not seeds:
        seeds = _path_seed(graph, study, seed)
    if not seeds:
        seeds = _search(root, study, graph, seed, _digests(records), limits)
    if not seeds:
        raise BlueprintError("seed-not-found", f"no route, path, symbol or text of study {sid} matches the seed"
                             + (f" ({'; '.join(limits)})" if limits else ""), entry=f"study {sid}",
                             next=f"{core.AGAIN} with another seed")
    if len(seeds) > SEEDS_MAX:
        limits.append(f"{len(seeds)} files match the seed; only the first {SEEDS_MAX} were traced")
        seeds = seeds[:SEEDS_MAX]

    files = _walk(graph, seeds, depth, limits)
    inside = {f["path"] for f in files if f["role"] != "test"}
    cut = bool(limits)  # an import that names a package is no gap in the trace; what stands so far is
    missing = sum(graph.unresolved.get(p, 0) for p in inside)
    if missing:
        limits.append(f"{missing} imports of these files name no file of the target (packages, standard libraries or "
                      "files that are not there)")
    # an e-mail address, a query value or a password in the seed is looked for and not stored (jsscan.mask)
    shown = safety.final(jsscan.mask(seed))
    result = {"seed": shown, "files": files, "env": _touched(records, "source.env", inside),
              "tables": _touched(records, "source.table", inside), "limitations": limits}
    new = _records(sid, shown, files, records, route_keys, limits, cut)
    rel = f"traces/{_file_name(shown)}"
    _write(root, sid, graph, rel, result, new)
    return result, _lines(sid, result, f".blueprint/studies/{sid}/{rel}")


def _usage(message):
    return BlueprintError("usage", message, code=64, next=f"{core.AGAIN} with another value")


# ------------------------------------------------------------------------------------------------ the graph

class _Graph:
    """graph.json, type-checked: only relative paths as the tool stores them, and text where text is expected."""

    def __init__(self, root, sid, study):
        self.path = evidence.study_dir(root, sid) / GRAPH
        self.stamp = _stamp(self.path)
        if self.stamp is None:
            refused = _refused_graph(study)
            if refused:
                raise BlueprintError("target-unsupported", f"study {sid} has no import graph: {refused[0]}",
                                     entry=f"study {sid}", next=refused[1])
            raise BlueprintError("target-unsupported", f"study {sid} has no import graph; run study source on its "
                                 "target first", entry=f"study {sid}",
                                 next="run study source on the studied folder, then run the same command again")
        cap = safety.LIMITS["laneFileBytes"]
        try:
            if stat.S_ISREG(self.stamp[0]) and self.stamp[1] > cap:
                raise ValueError(f"is larger than {cap // safety.MIB} MiB")
            data = evidence.read_bytes(self.path)
            obj = evidence.loads(data.decode("utf-8")) if data is not None else None
        except UnicodeDecodeError:
            raise evidence.bad_study(root, sid, GRAPH, "is not UTF-8 text") from None
        except ValueError as e:
            why = str(e)
            raise evidence.bad_study(root, sid, GRAPH, why if why.startswith(("is ", "cannot ")) else
                                      "is not valid JSON") from None
        if not isinstance(obj, dict):
            raise evidence.bad_study(root, sid, GRAPH, "is not a JSON object")
        self.damaged, self._good, self._budget, stopped = False, {}, safety.Budget(), []
        self.imports, self.routes, self.unresolved, self.tests, self.files = {}, {}, {}, set(), set()
        try:
            self._fill(obj)
        except safety.Stop as e:
            stopped.append(f"the reading of the import graph was stopped by the {e.stoppedBy}")
        self.files.update(self.imports, self.routes, self.tests, *self.imports.values())
        self.limits = stopped + (["parts of graph.json have a wrong type and were read as empty"] if self.damaged
                                 else [])

    def _fill(self, obj):
        self.imports = self._map(obj.get("imports"), self._path)
        self.routes = self._map(obj.get("routes"), self._text)
        self.tests = set(self._list(obj.get("tests"), self._path))
        self.unresolved = {p: len(v) for p, v in self._map(obj.get("unresolved"), self._text).items()}
        self.files = set(self._list(obj.get("files"), self._path))

    def _text(self, v):
        return isinstance(v, str)

    def _path(self, v):
        if not isinstance(v, str) or len(v) > PATH_MAX:
            return False
        if v not in self._good:
            self._budget.check_time()
            self._good[v] = (evidence.safe_rel(v) and v != "." and not evidence.DRIVE_PATH.search(v)
                             and safety.final(safety.clean_text(v)) == v)
        return self._good[v]

    def _list(self, v, good):
        items = v if isinstance(v, list) else []
        kept = [x for x in items if good(x)]
        if not isinstance(v, list) or len(kept) < len(items):
            self.damaged = True
        return sorted(set(kept))

    def _map(self, v, good):
        out = {}
        for path, items in v.items() if isinstance(v, dict) else ():
            if self._path(path):
                out[path] = self._list(items, good)
            else:
                self.damaged = True
        if not isinstance(v, dict):
            self.damaged = True
        return out


def _refused_graph(study):
    """(why, what to do) when the notes of the study say that its graph was made and not stored, else None. The words
    are ours: study.json is a file a user can edit, and its note stands there to be read."""
    coverage = study.get("coverage")
    notes = coverage.get("notes") if isinstance(coverage, dict) else None
    for note in notes if isinstance(notes, list) else ():
        if isinstance(note, str) and note.startswith(GRAPH + " ") and note.endswith(" was not stored"):
            if " named a folder of this machine in " in note:
                return ("it named a folder of this machine and was not stored; the notes of the study say where",
                        "take the folder's path out of that file (or study a copy in another folder), run study source "
                        "again, then run the same command again")
            if " is larger than " in note:
                return (f"it was larger than {safety.LIMITS['laneFileBytes'] // safety.MIB} MiB and was not stored",
                        "run study source on a part of the folder, then trace in that study")
    return None


def _stamp(path):
    """What tells one version of a file from another, or None when nothing is there."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino


# ------------------------------------------------------------------------------------------------ seeds

def _template(path):
    return _PARAMETER.sub(r"{\1}", path)


def _route_keys(graph, seed, limits):
    """The route keys of the graph the seed names: the same path, whatever its parameters are called; a method, when
    given, must be the same or the route's must be ANY."""
    m = _ROUTE.fullmatch(seed)
    method = m.group(1).upper() if m and m.group(1) else None
    if m is None or method not in (None, "ANY") + keys.METHODS:
        return set()
    path, out, budget = _template(keys.path_template(m.group(2))), set(), safety.Budget()
    try:
        for found in graph.routes.values():
            for n, key in enumerate(found):
                if not n & 255:
                    budget.check_time()
                has, _, where = key.partition(" ")
                if _template(where) == path and (method is None or has in (method, "ANY")):
                    out.add(key)
    except safety.Stop as e:
        limits.append(f"the search for the route was stopped by the {e.stoppedBy}")
    return out


def _path_seed(graph, study, seed):
    """[path] for a seed that is a file of the graph: as stored, with ./ or backslashes, or taken from the project's
    root when the studied folder lies in it."""
    target = study.get("target")
    inside = target.get("path") if isinstance(target, dict) else None
    tries = [seed, core.norm(seed)]
    if isinstance(inside, str) and inside != "." and tries[1].startswith(inside + "/"):
        tries.append(tries[1][len(inside) + 1:])
    return next(([t] for t in tries if t in graph.files), [])


def _located(root, study):
    """The studied folder when it is still in the project (evidence.locate), else None."""
    found = evidence.locate(root, study)
    if found is None or not os.path.isdir(found):
        return None
    base, real = (os.path.normcase(os.path.realpath(p)) for p in (root, found))
    return found if real == base or real.startswith(base.rstrip(os.sep) + os.sep) else None


def _search(root, study, graph, seed, digests, limits):
    """The files that define the symbol, else the files that hold the text. Each file is read once, in sorted order."""
    folder = _located(root, study)
    if folder is None:
        limits.append("the studied folder is not in this project, so symbols and texts could not be looked for")
        return []
    is_root = study["target"].get("path") == "."
    target = engine.Target(folder, safety.Budget(), root=root, is_project_root=is_root)
    rx = re.compile(DEFINITION + re.escape(seed) + r"(?!\w)")
    defined, holding, unread, changed = [], [], 0, set()
    try:
        for rel in sorted(graph.files):
            name, suffix = rel.rpartition("/")[2], os.path.splitext(rel)[1].lower()
            if not (suffix in TEXT_EXT or name in TEXT_NAMES or name.startswith("build.gradle")
                    or (name.startswith("requirements") and suffix == ".txt")) \
                    or (is_root and rel.startswith(".blueprint/")) or set(rel.split("/")) & set(safety.VCS_FOLDERS):
                continue
            try:
                raw = target.read(rel, target.budget.limits["textBytes"])
                text = safety.decode_text(raw)[0]
            except safety.Skip:
                unread += 1
                continue
            if seed not in text:
                continue
            holding.append(rel)
            if suffix in CODE_EXT and next(safety.finditer(rx, text), None) is not None:
                defined.append(rel)
            if digests.get(rel) not in (None, target.digest_of(rel, raw)):
                changed.add(rel)
    except safety.Stop as e:
        limits.append(f"the search for the seed was stopped by the {e.stoppedBy}")
    if unread:
        limits.append(f"{unread} files could not be read when the seed was looked for")
    found = defined or holding
    if changed & set(found):
        limits.append(f"{len(changed & set(found))} files that match the seed changed after the study")
    return found


# ------------------------------------------------------------------------------------------------ the walk

def _reach(seen, starts, step, depth, budget):
    """Fill seen with {path: distance} of what step leads to from starts, breadth first, at most depth steps; True when
    more lies beyond. When the time is up, seen holds what was reached so far."""
    edge = sorted(starts)
    seen.update(dict.fromkeys(edge, 0))
    for distance in range(1, depth + 1):
        found = set()
        for p in edge:
            budget.check_time()
            found.update(n for n in step(p) if n not in seen)
        edge = sorted(found)
        seen.update(dict.fromkeys(edge, distance))
    for p in edge:
        budget.check_time()
        if any(n not in seen for n in step(p)):
            return True
    return False


def _walk(graph, seeds, depth, limits):
    budget, importers, uses, used_by, reached = safety.Budget(), {}, dict.fromkeys(seeds, 0), {}, {}
    try:
        if _reach(uses, seeds, lambda p: graph.imports.get(p, ()), depth, budget):
            limits.append(f"imports deeper than {depth} steps were not followed")
        for path, found in graph.imports.items():
            budget.check_time()
            for to in found:
                importers.setdefault(to, []).append(path)
        if _reach(used_by, seeds, lambda p: [x for x in importers.get(p, ()) if x not in graph.tests], USED_BY_DEPTH,
                  budget):
            limits.append(f"files that use the seed over more than {USED_BY_DEPTH} steps were not followed")
        _reach(reached, sorted({*uses, *used_by}), lambda p: importers.get(p, ()), TEST_DEPTH, budget)
    except safety.Stop as e:
        limits.append(f"the walk over the import graph was stopped by the {e.stoppedBy}")
    roles = {p: ("used-by", d) for p, d in used_by.items()}
    roles.update({p: ("uses", d) for p, d in uses.items()})
    roles.update({p: ("seed", 0) for p in seeds})
    roles.update({p: ("test", d) for p, d in reached.items() if p in graph.tests and p not in roles})
    order = sorted(roles, key=lambda p: (ROLES.index(roles[p][0]), roles[p][1], p))
    return [{"path": p, "role": roles[p][0], "depth": roles[p][1]} for p in order]


# ------------------------------------------------------------------------------------------------ evidence

def _path_of(rec):
    path = rec["source"].get("path")
    return path if isinstance(path, str) else None


def _digests(records):
    """{path: the digest the study's records give the file}."""
    out = {}
    for rec in records:
        path, digest = _path_of(rec), evidence.digest_of(rec)
        if path is not None and digest is not None and rec["kind"] != "trace.file":
            out.setdefault(path, digest)
    return out


def _touched(records, kind, paths):
    return sorted({safety.final(safety.clean_text(r["key"])) for r in records
                   if r["kind"] == kind and _path_of(r) in paths})


def _records(sid, seed, files, records, route_keys, limits, cut):
    """The trace.file records, at most what the caps of 6.2 leave."""
    digests = _digests(records)
    seeds = {f["path"] for f in files if f["role"] == "seed"}
    links = sorted(r["id"] for r in records
                   if r["kind"] == "source.route" and r["key"] in route_keys and _path_of(r) in seeds)
    if len(links) > LINKS_MAX:              # every record holds them all
        limits.append(f"{len(links)} route records match the seed; each record links to the first {LINKS_MAX}")
        links = links[:LINKS_MAX]
    old = sum(r["kind"] == "trace.file" for r in records)
    room = max(0, min(safety.LIMITS["evidencePerKind"] - old, safety.LIMITS["evidence"] - len(records)))
    if len(files) > room:
        limits.append(f"only the first {room} files have a record: the study is at its evidence limit")
    out = []
    for f in files[:room]:
        path, role = f["path"], f["role"]
        name = seed if len(seed) + len(path) + 4 <= evidence.KEY_MAX else \
            seed[:max(20, evidence.KEY_MAX - len(path) - 7)] + "..."   # the path is the part that must survive the cut
        digest = digests.get(path)
        out.append(evidence.make_record(
            sid, "trace.file", f"{name} -> {path}", f"{path} is in the trace of {name} ({role}).", "derived",
            {"artifact": ".", "path": path, "line": None, "offset": None, "digest": digest, "excerpt": None},
            {"role": role, "depth": f["depth"]},
            [] if digest else ["no record of the study holds the digest of this file, so its freshness is unknown"],
            "partial" if cut else "complete", links, by=f"tool:trace@{TOOL_VERSION}"))
    return out


# ------------------------------------------------------------------------------------------------ writing

def _file_name(seed):
    """<slug>-<8 hex>.json: a slug alone is cut at 40 characters, so two long paths would share one file. seed is the
    text as stored: trimmed, and with its secrets replaced (not even a hash of one is kept)."""
    return f"{core.slug(seed)}-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:8]}.json"


def _refuse(sid, name):
    label = f".blueprint/studies/{sid}/{name}"
    return BlueprintError("write-failed", f"{label} is a link or something else is in its place; nothing was written",
                          entry=label, next=f"move {label} away, then {core.AGAIN}")


def _mode(path):
    stamp = _stamp(path)
    return stamp[0] if stamp else None


def _write(root, sid, graph, rel, result, new):
    body = evidence.dump_json(result)
    with core.state_lock(root):
        study = evidence.load_study(root, sid)
        if _stamp(graph.path) != graph.stamp:
            raise BlueprintError("state-busy", f"study {sid} was written again while it was traced; nothing was "
                                 "written",
                                 entry=f"study {sid}", next=core.AGAIN)
        folder = evidence.ensure_dir(root, sid)
        traces = folder / "traces"
        for path, name, good in ((folder / evidence.EVIDENCE_FILE, evidence.EVIDENCE_FILE, stat.S_ISREG),
                                 (traces, "traces", stat.S_ISDIR), (folder / rel, rel, stat.S_ISREG)):
            mode = _mode(path)
            if mode is not None and (not good(mode) or safety.is_link(path)):
                raise _refuse(sid, name)
        records = evidence.load(root, sid)
        stored = {r["id"] for r in records}
        new = [r for r in new if r["id"] not in stored]
        step = "traces"
        try:
            traces.mkdir(exist_ok=True)
            evidence.write_text(folder / rel, body)
            step = evidence.EVIDENCE_FILE
            if new:
                evidence.append_held(root, sid, new)
            evidence.write_study_held(root, dict(study, counts=evidence.counts_of(records + new)))
        except OSError as e:
            raise BlueprintError("write-failed", f"cannot write .blueprint/studies/{sid}/{step} "
                                 f"({e.strerror or type(e).__name__}); nothing more was written",
                                 entry=f".blueprint/studies/{sid}/{step}",
                                 next=f"make the folder writable, then {core.AGAIN}") from None
        core.append_log(root, {"event": "trace", "study": sid, "file": rel, "files": len(result["files"]),
                               "evidence": len(new)})


def _lines(sid, result, where):
    files = result["files"]
    out = [f"Trace of {result['seed']} in {sid}: {len(files)} file{'' if len(files) == 1 else 's'}."]
    for role in ROLES:
        found = [f for f in files if f["role"] == role]
        if found:
            out.append(f"{role}:")
            out += ["  " * max(1, f["depth"]) + f["path"] for f in found]
    for name in ("env", "tables"):
        if result[name]:
            out.append(f"{name}: " + ", ".join(result[name]))
    out += [f"Note: {x}." for x in result["limitations"]]
    return out + [f"Written to {where}."]
