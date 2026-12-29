"""study.compare: `study compare <S1> <S2>` (contract 6.9).

Reads only the two studies' stored files (study.json, evidence.jsonl, behaviours.json), never a target, and writes a
study of kind compare. Both stores can be edited or damaged by hand, so every value is type-checked before it is used,
a damaged file is bad-study, and nothing is reported as gone when the side that lacks it was not fully read without
saying so.
"""
import os
import re
import types

from bp import core, evidence
from bp.core import BlueprintError, emit, now_iso, run_hint
from bp.learn import redact
from bp.study import engine, safety
from bp.version import TOOL_VERSION

LANE = "compare"
KINDS = {
    "compare.added": "a fact recorded in the second study only",
    "compare.removed": "a fact recorded in the first study only",
    "compare.changed": "a fact recorded in both studies with different data",
    "compare.behaviour-added": "a behaviour trigger in the second study only",
    "compare.behaviour-removed": "a behaviour trigger in the first study only",
    "compare.behaviour-changed": "a behaviour trigger in both studies with a different given, when, then or mustNot",
}
LEFT_OUT_KINDS = ("trace.file",)        # what was traced depends on the seeds, not on the artifact
ID_PART = 21
STATEMENT_CUT = 180
STATEMENT_READ = 2_000                  # a longer statement was not written by the tool
SHOWN = 20
# the note of a study whose engine refused records (Emitter.finish): those facts are missing from it
REFUSED_NOTE = re.compile(r"\d+ records? that named a folder of this machine (?:was|were) not stored")
BEHAVIOUR_FIELDS = ("given", "when", "then", "mustNot")
PARTIAL_FILE_NOTE = "one of the studies did not read all of that file"
TRUNCATED_NOTE = "one side was truncated; a missing fact may only be unscanned"
UNREAD_NOTE = "the side without this fact did not read everything; it may only be unread"
FOLDER_STATEMENT = "statement not copied: it names a folder of this machine"
DAMAGED_NOTE = "one side holds evidence that cannot be read; a missing fact may only be unread"
CATEGORIES = ("added", "removed", "changed")


def _not_authorized(sid):
    return BlueprintError("not-authorized", f"study {sid} has no authorization statement, so it cannot be compared",
                          code=3, entry=f"study {sid}",
                          next="study it again with --authorization or --own, then run the same command again")


def _statement(study, sid, forms):
    """The stored statement, on one line and cut to 180 characters, scrubbed before and after the cut. One
    that names a folder of this machine is not copied: it is looked at as it was stored and as it will be written."""
    auth = study.get("authorization")
    text = auth.get("statement") if isinstance(auth, dict) else None
    if not isinstance(text, str) or len(text) > STATEMENT_READ or not any(c.isalnum() for c in text):
        raise _not_authorized(sid)      # invisible characters and punctuation say nothing
    if evidence.names_folder(text, forms):
        return FOLDER_STATEMENT
    text = redact(safety.final(safety.one_line(safety.clean_text(text))))
    text = safety.final(safety.one_line(text)[:STATEMENT_CUT])
    # putting it on one line can make a folder of a text that held none
    return FOLDER_STATEMENT if evidence.names_folder(text, forms, len(text) >= STATEMENT_CUT - 1) else text


def _joined(a, b, statements, forms):
    """The statement of the comparison. It is looked at once more as it will be written: a folder's name can end in a
    bracket, and the one put after a statement here can complete it. Then neither statement is copied."""
    for first, second in (statements, (FOLDER_STATEMENT, FOLDER_STATEMENT)):
        text = safety.final(f"comparison of {a} ({first}) and {b} ({second})")
        if not evidence.names_folder(text, forms):
            break
    return text


def _incomplete(study):
    """(truncated, something was not read): a value that cannot be told counts as yes."""
    coverage = study.get("coverage")
    if not isinstance(coverage, dict):
        return True, True
    truncated = coverage.get("truncated") is not False
    skipped = coverage.get("skipped")
    unread = not isinstance(skipped, dict) or any(k != "unsupported" for k in skipped)
    notes = coverage.get("notes")
    unread = unread or not isinstance(notes, list) or any(isinstance(n, str) and REFUSED_NOTE.fullmatch(n)
                                                          for n in notes)
    return truncated, truncated or unread


def _regular(root, sid, name, required):
    """A named study's file must be a regular file that can be opened (bad-study else); a missing evidence.jsonl is
    damage too, since the tool always writes one."""
    path = evidence.study_dir(root, sid) / name
    problem = None
    if not os.path.lexists(path):
        problem = "is missing" if required else None
    else:
        try:
            safety.read_head(path, 1, safety.Budget())
        except safety.Skip:
            problem = "is not a regular file that can be read"
    if problem:
        raise BlueprintError("bad-study", f".blueprint/studies/{sid}/{name} {problem}; nothing was changed",
                             entry=f".blueprint/studies/{sid}/{name}",
                             next="study the target again with --replace, then run the same command again")


def _canonical(data):
    try:
        return core.canonical_json(data)
    except (TypeError, ValueError, RecursionError):
        return None


def _source(rec):
    """The source of a record with only well-formed values, or None when it cannot name a place."""
    src = rec["source"]
    artifact, path, digest = src.get("artifact"), src.get("path"), src.get("digest")
    line, offset, excerpt = src.get("line"), src.get("offset"), src.get("excerpt")
    if not isinstance(artifact, str) or not artifact or "/" in artifact or "\\" in artifact:
        return None
    if path is not None and not evidence.safe_rel(path):
        return None
    return {"artifact": artifact, "path": path,
            "line": line if type(line) is int and line >= 1 else None,
            "offset": offset if type(offset) is int and offset >= 0 else None,
            "digest": digest if isinstance(digest, str) and evidence.DIGEST.fullmatch(digest) else None,
            "excerpt": excerpt if isinstance(excerpt, str) else None}


CUT_NOTES = {evidence.KEY_CUT, evidence.CLAIM_CUT, evidence.DATA_TRIMMED}     # a record whose texts end in a cut
LEFT_OUT_LIMITATION = "a difference of this kind named a folder of this machine and was left out"


def _facts(root, study):
    """({(kind, key, path): [(canonical data, id, data, source, was a text of it cut)]}, lines that could not be used,
    the paths of files the study did not read in full). A study whose count of records differs from what its
    evidence.jsonl yields is damaged: facts that were lost would be reported as removed."""
    sid = study["id"]
    _regular(root, sid, evidence.EVIDENCE_FILE, True)
    records, bad = evidence.load_info(root, sid)
    counts = study.get("counts")
    counted = counts.get("evidence") if isinstance(counts, dict) else None
    if type(counted) is not int or counted != evidence.counts_of(records)["evidence"]:
        entry = f".blueprint/studies/{sid}/{evidence.EVIDENCE_FILE}"
        raise BlueprintError("bad-study", f"{entry} does not hold the number of records that study.json counts; "
                             "nothing was changed", entry=entry,
                             next="study the target again with --replace, then run the same command again")
    out, partial = {}, set()
    for rec in records:
        if rec.get("superseded") is True or rec["kind"] in LEFT_OUT_KINDS:
            continue
        data = rec.get("data", {})
        source = _source(rec)
        if source is not None and source["path"] is not None and rec.get("coverage") != "complete":
            partial.add(source["path"])
        canonical = _canonical(data) if isinstance(data, dict) else None
        if source is None or canonical is None:
            bad += 1
            continue
        lims = rec.get("limitations")
        cut = isinstance(lims, list) and any(isinstance(x, str) and x in CUT_NOTES for x in lims)
        out.setdefault((rec["kind"], rec["key"], source["path"]), []).append((canonical, rec["id"], data, source, cut))
    return out, bad, partial


def _behaviours(root, sid):
    """({(trigger kind, trigger key): [(canonical data, "", data)]}, behaviours that could not be used). What is
    compared is given, when, then and mustNot; the status goes with the data, so a rejected behaviour shows as one."""
    if os.path.lexists(evidence.study_dir(root, sid) / evidence.BEHAVIOURS_FILE):
        _regular(root, sid, evidence.BEHAVIOURS_FILE, False)
    behaviours, problem = evidence.read_behaviours(root, sid)
    if problem:
        raise BlueprintError("bad-study", f".blueprint/studies/{sid}/{evidence.BEHAVIOURS_FILE} {problem}; nothing "
                             "was changed", entry=f".blueprint/studies/{sid}/{evidence.BEHAVIOURS_FILE}",
                             next="fix that file, then run the same command again")
    out, bad = {}, 0
    for b in behaviours:
        trigger = b.get("trigger") if isinstance(b, dict) else None
        kind = trigger.get("kind") if isinstance(trigger, dict) else None
        key = trigger.get("key") if isinstance(trigger, dict) else None
        if not (isinstance(kind, str) and kind.strip() and isinstance(key, str) and key.strip()):
            bad += 1
            continue
        data = {}
        for name in BEHAVIOUR_FIELDS:
            value = b.get(name)
            data[name] = value if isinstance(value, str) else None
        status = b.get("status")
        shown = dict(data, status=status if isinstance(status, str) else None)
        out.setdefault((kind, key), []).append((_canonical(data), "", shown))
    return out, bad


def _pairs(old, new):
    """(added, removed, changed) of the records that share one identity: equal data cancels out, what is left on both
    sides is changed pair by pair, the rest is added or removed. The order never depends on file order."""
    old = sorted(old, key=lambda r: (r[0], r[1]))
    new = sorted(new, key=lambda r: (r[0], r[1]))
    unmatched = {}
    for r in old:
        unmatched.setdefault(r[0], []).append(r)
    left_new = []
    for r in new:
        same = unmatched.get(r[0])
        if same:
            same.pop(0)
        else:
            left_new.append(r)
    left_old = sorted((r for rest in unmatched.values() for r in rest), key=lambda r: (r[0], r[1]))
    n = min(len(left_old), len(left_new))
    return left_new[n:], left_old[n:], list(zip(left_old[:n], left_new[:n]))


def _diff(first, second):
    """[(category, identity, record of the first study or None, of the second or None)] in identity order."""
    out = []
    for identity in sorted(set(first) | set(second), key=lambda k: tuple("" if x is None else x for x in k)):
        added, removed, changed = _pairs(first.get(identity, []), second.get(identity, []))
        out += [("added", identity, None, r) for r in added]
        out += [("removed", identity, r, None) for r in removed]
        out += [("changed", identity, a, b) for a, b in changed]
    return out


def _claim(category, what, a, b):
    if category == "added":
        return f"Recorded in {b} and not in {a}: {what}."
    if category == "removed":
        return f"Recorded in {a} and not in {b}: {what}."
    return f"Recorded differently in {a} and {b}: {what}."


def _names_machine(forms, values, cut):
    """True when a text in values (also in their lists and objects, keys too) names a folder of this machine."""
    stack = list(values)
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            if evidence.names_folder(v, forms, cut):
                return True
        elif isinstance(v, dict):
            stack.extend(v)
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
    return False


class _Output:
    """The compare records, under the caps of 6.2: the lowest ids per kind and per study. A record that names a folder
    of this machine is not stored: compare builds its records itself, so the engine's check never sees them. As in the
    engine, source.path is not looked at: a path a study listed is the target's own content."""

    def __init__(self, study, root):
        self.study = study
        self.forms = evidence.known_folders(root)
        self.records = {}
        self.about = {}         # id of a record: the kind of fact it is a difference of
        self.cut = {}           # id of a record: was a text of one of its two facts cut
        self.thin = set()       # the kinds of which a difference was left out
        self.left_out = 0
        self.refused = 0

    def _fails(self, values, excerpt, cut):
        """The one check, of the texts as they came and of a record as it will be written."""
        return _names_machine(self.forms, values, cut) or isinstance(excerpt, str) \
            and _names_machine(self.forms, [excerpt], len(excerpt) >= safety.LIMITS["excerpt"] - 1)

    def _leave_out(self, about):
        self.thin.add(about)
        self.left_out += 1

    def add(self, about, cut, kind, key, claim, source, data, limitations, links):
        """One difference of a fact of the kind `about`. cut: a text of one of the two records had been cut."""
        # as the texts came: a cut or a mask of make_record can hide a folder from the last check
        if self._fails([key, claim, data, limitations], source.get("excerpt"), cut):
            self._leave_out(about)
            return
        try:
            rec = evidence.make_record(self.study, kind, key, claim, "derived", source, data, limitations,
                                       "partial" if limitations else "complete", links,
                                       by=f"tool:{LANE}@{TOOL_VERSION}")
        except (ValueError, TypeError, RecursionError):
            self.refused += 1
            return
        self.records.setdefault(rec["id"], rec)
        self.about.setdefault(rec["id"], about)
        self.cut.setdefault(rec["id"], cut)

    def _gate(self):
        """The last check, of every record exactly as it will be written: make_record turns control characters and runs
        of white space into single spaces, which can make a folder of a text that held none. Nothing of a record is
        changed after it has passed, so one that is marked here is checked again."""
        while True:
            for rid, rec in self.records.items():
                if self.about[rid] in self.thin and LEFT_OUT_LIMITATION not in rec["limitations"]:
                    rec["coverage"] = "partial"        # the list of this kind is not all there
                    rec["limitations"] = [*rec["limitations"], LEFT_OUT_LIMITATION]
            bad = [rid for rid, rec in self.records.items() if self._fails(
                [*(v for k, v in rec.items() if k != "source"),
                 *(v for k, v in rec["source"].items() if k not in ("path", "excerpt"))],
                rec["source"]["excerpt"], self.cut[rid] or not CUT_NOTES.isdisjoint(rec["limitations"]))]
            if not bad:
                return
            for rid in bad:
                del self.records[rid]
                self._leave_out(self.about[rid])

    def finish(self, coverage):
        self._gate()
        coverage["missing"] += sorted(self.thin)
        if self.left_out:       # the engine's own words, which a later comparison reads (REFUSED_NOTE)
            one = self.left_out == 1
            coverage["notes"].append(f"{self.left_out} record{'' if one else 's'} that named a folder of this machine "
                                     f"{'was' if one else 'were'} not stored")
        cap, total = safety.LIMITS["evidencePerKind"], safety.LIMITS["evidence"]
        by_kind = {}
        for rid in sorted(self.records):
            by_kind.setdefault(self.records[rid]["kind"], []).append(rid)
        kept, over = [], False
        for kind in sorted(by_kind):
            if len(by_kind[kind]) > cap:
                over = True
                coverage["notes"].append(f"{kind}: more than {cap} records; the {cap} with the lowest ids were kept")
            kept += by_kind[kind][:cap]
        kept.sort()
        if len(kept) > total:
            over = True
            coverage["notes"].append(f"more than {total} records; the {total} with the lowest ids were kept")
            kept = kept[:total]
        if over:
            coverage["truncated"] = True
            coverage["stoppedBy"] = "evidence-limit"
        if self.refused:
            coverage["notes"].append(f"{self.refused} difference(s) were not stored: a value the record rules refuse")
        return [self.records[r] for r in kept]


def _compare(root, a, b, sid):
    """(records, coverage)."""
    sides = []
    for study in (a, b):
        facts, bad_facts, unread_files = _facts(root, study)
        behaviours, bad_behaviours = _behaviours(root, study["id"])
        truncated, unread = _incomplete(study)
        sides.append(types.SimpleNamespace(facts=facts, behaviours=behaviours, bad_facts=bad_facts,
                                           bad_behaviours=bad_behaviours, truncated=truncated, unread=unread,
                                           unread_files=unread_files))
    first, second = sides
    ida, idb = a["id"], b["id"]
    coverage = evidence.empty_coverage()
    truncated = first.truncated or second.truncated
    coverage["truncated"] = truncated
    damaged = first.bad_facts or second.bad_facts
    for study, side in ((a, first), (b, second)):
        if side.bad_facts:
            coverage["notes"].append(f"{side.bad_facts} line(s) of the evidence of {study['id']} could not be used")
        if side.bad_behaviours:
            coverage["notes"].append(f"{side.bad_behaviours} behaviour(s) of {study['id']} without a usable trigger "
                                     "were not compared")
    out = _Output(sid, root)
    unread_files = first.unread_files | second.unread_files
    marked = set()          # the files of which a difference may only be what was not read

    def limits(category, path=None):
        found = [TRUNCATED_NOTE] if truncated else []
        lacking = first if category == "added" else second if category == "removed" else None
        if lacking is not None and lacking.unread and not truncated:
            found.append(UNREAD_NOTE)
        if damaged:
            found.append(DAMAGED_NOTE)
        if path in unread_files:
            found.append(PARTIAL_FILE_NOTE)
            marked.add(path)
        return found

    for category, (kind, key, path), old, new in _diff(first.facts, second.facts):
        what = f"{kind} {key}"
        links = [r[1] for r in (old, new) if r is not None]
        source = (new or old)[3]
        out.add(kind, any(r is not None and r[4] for r in (old, new)), f"compare.{category}", what,
                _claim(category, what, ida, idb), source,
                {"before": old[2] if old else None, "after": new[2] if new else None}, limits(category, path), links)
    for category, (kind, key), old, new in _diff(first.behaviours, second.behaviours):
        what = f"{kind} {key}"
        source = {"artifact": ".", "path": None, "line": None, "offset": None, "digest": None, "excerpt": None}
        out.add("behaviour", False, f"compare.behaviour-{category}", what,
                _claim(category, "the behaviour " + what, ida, idb), source,
                {"before": old[2] if old else None, "after": new[2] if new else None}, limits(category), [])
    if marked:
        coverage["notes"].append(f"{len(marked)} file(s) with differences: {PARTIAL_FILE_NOTE}")
    return out.finish(coverage), coverage


def _default_id(a, b):
    return "S-" + "-vs-".join(sid[2:][:ID_PART].rstrip("-") for sid in (a, b))


def _lines(root, study, records, counts):
    lines = [f"Compared {study['target']['name']}: " + ", ".join(f"{counts[c]} {c}" for c in CATEGORIES)
             + f". Stored in {study['id']}."]
    for category in CATEGORIES:
        rows = sorted((r["key"], r["source"]["path"] or "", r["kind"]) for r in records
                      if r["kind"].endswith(category))
        if not rows:
            continue
        lines.append(f"{category} ({len(rows)}):")
        lines += ["  " + safety.one_line(("behaviour " if "behaviour-" in kind else "") + key
                                         + (f"  ({path})" if path not in ("", ".") else ""))
                  for key, path, kind in rows[:SHOWN]]
        if len(rows) > SHOWN:
            lines.append(f"  and {len(rows) - SHOWN} more")
    lines += ["Left out: " + n + "." for n in study["coverage"]["notes"] if REFUSED_NOTE.fullmatch(n)]
    if study["coverage"]["truncated"]:
        lines.append("Truncated: " + TRUNCATED_NOTE + ".")
    lines.append("Every record: " + run_hint(root, f"evidence list --study {study['id']}", "commands/evidence"))
    if not study["target"]["own"]:
        lines.append("Not committed: remove .gitignore in the study folder to share it.")
    return lines


def command(sub, args, root):
    """Everything is read and computed first; engine.commit writes it in one locked step."""
    started = now_iso()
    a = evidence.load_study(root, args.study1)
    b = evidence.load_study(root, args.study2)
    ida, idb = a["id"], b["id"]
    if a["kind"] != b["kind"]:
        raise BlueprintError("compare-mismatch", f"study {ida} is a {a['kind']} study and {idb} a {b['kind']} study; "
                             "only studies of one kind can be compared",
                             next=f"{core.AGAIN} with two studies of one kind")
    forms = evidence.known_folders(root)
    statements = _statement(a, ida, forms), _statement(b, idb, forms)
    wanted = args.id if args.id is not None else _default_id(ida, idb)
    if wanted in (ida, idb):
        raise BlueprintError("usage", "--id names one of the two studies compared, which the comparison would "
                             "overwrite", code=64, next=f"{core.AGAIN} with another --id")
    sid = engine.check_new_id(root, wanted, args.replace)
    records, coverage = _compare(root, a, b, sid)
    target = types.SimpleNamespace(root=None, path=None, name=f"{ida} vs {idb}", digest=None, size=None)
    own = a["target"]["own"] is True and b["target"]["own"] is True
    authorization = {"statement": _joined(ida, idb, statements, forms), "by": None, "at": started}
    study = engine.study_record(sid, LANE, target, authorization, own, [LANE], safety.LIMITS, coverage, records,
                                at=started)
    study = engine.commit(root, study, records, replace=args.replace)
    counts = {c: sum(1 for r in records if r["kind"].endswith(c)) for c in CATEGORIES}
    emit(args, args.cmd, dict(counts, study=study), _lines(root, study, records, counts))
    return 0
