"""study.adopt: `study adopt` (contract 6.13): reviewed behaviours of a study become draft features and unknowns.

Only a behaviour that is `reviewed`, passes study check (synth.judge, the same judgement) and whose evidence is not all
stale or missing is adopted; every other one is listed under `skipped` with its reason. Without --write the change is
shown and nothing is written.

With --write everything slow (hashing, the copied-text check) happens before the lock. Inside core.state_lock the plan
is read again and the change is computed on what it holds now, so an edit made meanwhile is kept; then it is written
once, atomically, with the log line in the same hold. Nothing to adopt: nothing is written and nothing is logged, so a
second run changes no byte.

Text goes into the plan as the behaviour has it or not at all: a behaviour whose text holds a credential-like string, a
path of this machine or a control character is skipped, never rewritten. The texts made by joining (the statement, the
question) are judged as well, before and after they are cut. A change that would give the plan a new validation error
is refused.
"""
import json
import sys

from bp import core, evidence, features, unknowns
from bp import plan as bplan
from bp.core import BlueprintError, emit, run_hint
from bp.migrate import plan_version
from bp.study import safety, synth

LEVEL_OF = {"endpoint": "integration", "ipc": "integration", "command": "integration", "route": "e2e",
            "screen": "e2e", "deeplink": "e2e", "event": "unit", "other": "unit"}
TEXT_MAX = 300
SHOWN = 5  # files, ids or errors a message names before "and N more"
LAST_CRITERION = 999  # C[0-9]{1,3}
REVIEW = 'Next: review the draft features, plan their files, remove "draft", then run '


# ------------------------------------------------------------------------------------------------ what may be adopted

def _unfit(root, *texts):
    """Why texts may not go into the plan, or None: judged one by one, joined, and as JSON writes them."""
    for t in (*texts, "".join(texts), " ".join(texts)):
        if safety.scrub(t)[1] or safety.scrub(json.dumps(t))[1]:
            return "its text holds a credential-like string; remove it from behaviours.json"
    if evidence.typed_path(root, "\n".join(texts)):  # behaviours.json is typed by a person or an agent
        return "its text holds a path of this machine; remove it from behaviours.json"
    if any(synth.has_control(t, "\n\r\t") for t in texts):
        return "its text holds a control character; remove it from behaviours.json"
    return None


def _question(f):
    return "Confirm: WHEN " + f["when"] + " THEN " + (f["then"] or "?")


def _uncertain(f):
    return f["basis"] == "inferred" or f["uncertainty"] == "high"


def judged_items(root, study, behaviours, resolvers):
    """(items, CopyCheck): per behaviour its fields, its name, `early` (why it is no input at all) and `refused` (why
    it may not be adopted). Everything here is done before the lock."""
    j = synth.judge(root, study, behaviours, resolvers)
    items, judged = [], {}
    for i, f in enumerate(j.fields):
        early = refused = None
        if f["status"] != "reviewed":
            known = f["status"] in evidence.BEHAVIOUR_STATUSES
            early = f"status is {f['status']}, not reviewed" if known else "status is not reviewed"
        elif j.codes.get(i):
            refused = "study check: " + ", ".join(dict.fromkeys(j.codes[i]))
        elif i in j.stale:
            refused = "all its evidence is stale or missing"
        else:
            words = (*(f[k] for k in ("area", "title", "given", "when", "then", "mustNot") if f[k]), _question(f),
                     _question(f)[:TEXT_MAX])
            if words not in judged:
                judged[words] = _unfit(root, *words)
            refused = judged[words]
            if not refused and not any(c.isascii() and c.isalnum() for c in f["area"]):
                refused = ("its area has no letter a to z and no digit to make a feature id from; rename the area in "
                           "behaviours.json")
        items.append({"name": j.names[i], "fields": f, "early": early, "refused": refused})
    return items, j.copies


# ------------------------------------------------------------------------------------------------ the change (6.13)

def _section(plan, name):
    v = plan.get(name)
    return v if isinstance(v, list) else []


def _adopted(plan):
    """Every `from` of the criteria and unknowns of a plan (check_plan made sure that each one is text)."""
    out = set()
    for f in _section(plan, "features"):
        out.update(c.get("from") for c in _section(f, "criteria"))
    out.update(u.get("from") for u in _section(plan, "unknowns"))
    return out


def _next_number(feature):
    ids = [c.get("id") for c in _section(feature, "criteria")]
    return max((int(i[1:]) for i in ids if isinstance(i, str) and features.CRITERION_ID.fullmatch(i)), default=0) + 1


def change(raw, study, items, owner, milestone, bad_text):
    """(the plan with the adoption, {"features", "unknowns", "skipped"}) from a raw plan that passed check_plan, by the
    six rules of 6.13. raw is not touched. bad_text(text) says why a joined text may not be written, or None."""
    sid, own = study["id"], study["target"].get("own") is True
    plan = core.copy_json(raw)
    done, skipped, groups = _adopted(plan), [], {}

    def skip(item, reason):
        skipped.append({"behaviour": item["name"], "reason": reason})

    for item in items:
        f = item["fields"]
        reason = item["early"] or ("already adopted" if f"{sid}/{f['id']}" in done else item["refused"])
        if reason:
            skip(item, reason)
        else:
            groups.setdefault("F-" + core.slug(f["area"]), []).append(item)
    where = {}
    for f in _section(plan, "features"):
        if isinstance(f.get("id"), str):
            where.setdefault(f["id"], []).append(f)
    taken = {u.get("id") for u in _section(plan, "unknowns")}
    suffix, touched, new_unknowns = {}, [], []
    for fid, group in groups.items():
        there = where.get(fid, [])
        if len(there) > 1:
            why = f"the plan has {len(there)} features with the id {fid}; rename one"
        elif there and there[0].get("draft") is not True:
            why = f"feature {fid} exists and is not a draft; add criteria by hand"
        else:
            why = None
        if why:
            for item in group:
                skip(item, why)
            continue
        number = _next_number(there[0]) if there else 1
        used, made = [], []
        for item in group:
            f = item["fields"]
            if not _uncertain(f):
                if number + len(made) > LAST_CRITERION:
                    skip(item, f"feature {fid} has no criterion number left (C{LAST_CRITERION} is the last)")
                    continue
                made.append(_criterion(sid, number + len(made), f))
            used.append(item)
        statement = f"Learned from study {sid}: " + "; ".join(i["fields"]["title"] for i in used)
        if not there:
            why = bad_text(statement) or bad_text(statement[:TEXT_MAX])
            if why:
                for item in used:
                    skip(item, why)
                continue
        if there:
            feature = there[0]
            if made:
                feature["criteria"] = _section(feature, "criteria") + made
                touched.append(feature)
        else:
            area = used[0]["fields"]["area"].strip()
            feature = {"id": fid, "title": area[0].upper() + area[1:], "statement": statement[:TEXT_MAX],
                       "kind": "change" if own else "add", "owner": owner}
            if milestone is not None:
                feature["milestone"] = milestone
            feature.update({"level": max((c["level"] for c in made), key=features.LEVEL_RANK.get, default="unit"),
                            "criteria": made, "draft": True,
                            "source": {"study": sid, "behaviours": [i["fields"]["id"] for i in used]}})
            plan["features"] = _section(plan, "features")
            plan["features"].append(feature)
            touched.append(feature)
        new_unknowns += [_unknown(sid, fid, i["fields"], taken, suffix) for i in used if _uncertain(i["fields"])]
    if new_unknowns:
        plan["unknowns"] = _section(plan, "unknowns") + new_unknowns
    return plan, {"features": touched, "unknowns": new_unknowns, "skipped": skipped}


def _criterion(sid, number, f):
    c = {"id": f"C{number}", "scenario": f["given"] or "Any state", "action": f["when"], "expected": f["then"]}
    if f["mustNot"]:
        c["mustNot"] = f["mustNot"]
    c.update({"level": LEVEL_OF[f["triggerKind"]], "from": f"{sid}/{f['id']}"})
    return c


def _unknown(sid, fid, f, taken, suffix):
    base = "U-" + core.slug(f["title"])
    uid, n = base, suffix.get(base, 1)
    while uid in taken:
        n += 1
        uid = f"{base}-{n}"
    suffix[base] = n
    taken.add(uid)
    return {"id": uid, "question": _question(f)[:TEXT_MAX], "severity": "medium", "status": "open", "blocks": [fid],
            "evidenceFor": list(f["evidence"]), "evidenceAgainst": [], "from": f"{sid}/{f['id']}"}


# ------------------------------------------------------------------------------------------------ the plan

def _check_target(root, plan, owner, milestone):
    """--owner and --milestone against the plan. What the caller typed is never repeated."""
    roster = list(bplan.section_index(plan, "roster"))
    if owner not in roster:
        raise BlueprintError("unknown-roster", "the --owner given is not in the roster ("
                             + (safety.one_line(", ".join(roster[:20])) or "it is empty") + ")", entry="roster",
                             next=f"{core.AGAIN} with --owner and a roster id" if roster else
                             f"add the owner to roster[] in .blueprint/blueprint.json, then {core.AGAIN}")
    known = list(bplan.section_index(plan, "milestones"))
    if milestone is None:
        if known:
            raise BlueprintError("usage", "this plan has milestones, so --milestone is required ("
                                 + safety.one_line(", ".join(known[:20])) + ")", code=64,
                                 next=f"{core.AGAIN} with --milestone and one of those ids")
    elif milestone not in known:
        raise BlueprintError("unknown-milestone", "the --milestone given is not in the plan ("
                             + (safety.one_line(", ".join(known[:20])) or "it has none") + ")", entry="milestones",
                             next=f"{core.AGAIN} with a milestone of the plan" if known else
                             f"{core.AGAIN} without --milestone")


def _errors(plan, root):
    """{(code, entry): message} of the feature and unknown rules of validate."""
    out = {}

    def E(message, *, code=None, entry=None, next=None):  # noqa: A002, N802 (the names of 1.4)
        out.setdefault((code, entry), message)
    try:
        for module in (features, unknowns):
            module.validate(plan, E, lambda *a, **k: None, {"root": root})
    except RecursionError:  # a dependency chain validate itself cannot follow; adopt adds no dependency
        pass
    return out


def _some(texts):
    more = f" and {len(texts) - SHOWN} more" if len(texts) > SHOWN else ""
    return ", ".join(safety.one_line(t) for t in texts[:SHOWN]) + more


def _new_errors(root, before, after):
    """What a change adds to the errors of a plan (both as check_plan returns them), as texts: the files and patterns
    that would lack a feature in one text with their number, every other error in its own."""
    old = _errors(before, root)
    new = {k: m for k, m in _errors(after, root).items() if k not in old}
    bare = [entry for code, entry in new if code == "file-no-feature"]
    return ([f"{len(bare)} planned files and patterns name no feature and are not infrastructure: {_some(bare)}"]
            if bare else []) + [safety.one_line(m) for (code, _), m in new.items() if code != "file-no-feature"]


def _way_out(root, out):
    """How to make a refused change valid. No command marks files, so this is an edit, then a command that checks it."""
    ids = _some(list(dict.fromkeys([f["id"] for f in out["features"]] + [b for u in out["unknowns"]
                                                                         for b in u["blocks"]])))
    return (f'in .blueprint/blueprint.json give each of those files and patterns "features": ["F-..."] (this adoption '
            f'has {ids}) or "infrastructure": true, and fix any other error named; then {core.AGAIN}, and after it: '
            + run_hint(root, "validate"))


def _refuse_invalid(root, out, problems):
    return BlueprintError("plan-invalid", f"the plan would no longer pass validate: {'; '.join(problems[:SHOWN])}; "
                          "nothing was written", entry="blueprint.json", next=_way_out(root, out))


def _wanted(args):
    out = list(dict.fromkeys(args.behaviour or []))
    if any(not evidence.BEHAVIOUR_ID.fullmatch(b) for b in out):
        raise BlueprintError("usage", "a --behaviour value is not a behaviour id (B- then lowercase letters, digits "
                             "and hyphens)", code=64, next=f"{core.AGAIN} with ids from behaviours.json")
    return out


def _write(root, plan, event):
    """Replace blueprint.json, then log. Call holding core.state_lock."""
    path = core.bp_dir(root) / "blueprint.json"
    if safety.is_link(path):
        raise BlueprintError("write-failed", ".blueprint/blueprint.json is a link; nothing was written",
                             entry="blueprint.json", next=f"put the file itself in its place, then {core.AGAIN}")
    try:
        core.write_json(path, plan)
    except OSError as e:
        raise BlueprintError("write-failed", f"cannot write .blueprint/blueprint.json ({e.strerror or 'error'}); "
                             "nothing was changed", entry="blueprint.json",
                             next=f"make the file and its folder writable, then {core.AGAIN}") from None
    try:
        core.append_log(root, event)
    except OSError as e:  # the plan is whole and written: as migrate, say so and go on
        print(f"warning: the adoption was not logged: {e.strerror or 'error'}", file=sys.stderr)


def command(sub, args, root):
    """`study adopt <S> --owner ID [--milestone M] [--behaviour B ...] [--write]` (6.13)."""
    study = evidence.load_study(root, args.study)
    sid, wanted = study["id"], _wanted(args)
    behaviours = synth.read_list(root, sid)

    def read_plan():
        raw = bplan.load_raw_plan(root)
        plan = bplan.check_plan(raw, root)
        if args.write and plan_version(raw) == 1:
            raise BlueprintError("schema-v1-write", "blueprint.json is schema version 1; features and unknowns need "
                                 "version 2; nothing was written", entry="blueprint.json",
                                 next=run_hint(root, "migrate", "commands/migrate"))
        _check_target(root, plan, args.owner, args.milestone)
        return raw, plan

    raw, plan = read_plan()  # refusals that need no hashing come first
    items, copies = judged_items(root, study, behaviours, getattr(args, "resolvers", None))
    if wanted:
        have = {i["name"] for i in items}
        items = [i for i in items if i["name"] in wanted]
        items += [{"name": b, "fields": None, "early": "the study has no such behaviour", "refused": None}
                  for b in wanted if b not in have]
    verdicts = {}

    def bad_text(text):
        if text not in verdicts:
            why = _unfit(root, text)
            try:
                if not why and copies.text(text):
                    why = ("the titles of its area, read one after another, repeat text of the studied app; reword "
                           "them")
            except safety.Stop:
                why = synth.UNFINISHED
            verdicts[text] = why
        return verdicts[text]

    def compute(raw, plan):
        new, out = change(raw, study, items, args.owner, args.milestone, bad_text)
        changed = bool(out["features"] or out["unknowns"])
        return new, out, changed, _new_errors(root, plan, bplan.check_plan(new, root)) if changed else []

    new, out, changed, problems = compute(raw, plan)  # also warms bad_text, so the hold below stays short
    written = False
    if args.write and changed:
        with core.state_lock(root):
            new, out, changed, problems = compute(*read_plan())
            if problems:
                raise _refuse_invalid(root, out, problems)
            if changed:
                _write(root, new, {"event": "adopt", "study": sid, "features": [f["id"] for f in out["features"]],
                                   "unknowns": [u["id"] for u in out["unknowns"]]})
                written = True
    emit(args, args.cmd, dict(out, written=written, problems=problems), _lines(root, out, changed, written, problems))


def _lines(root, out, changed, written, problems):
    def one(v):  # an existing draft is hand-edited, so its title or a criterion may be anything
        return safety.one_line(v) if isinstance(v, str) else ""
    lines = []
    for f in out["features"]:
        lines.append(f"feature {f['id']} (draft): {one(f.get('title'))}")
        lines += [f"  {c.get('id')} WHEN {one(c.get('action'))} THEN {one(c.get('expected'))}"
                  for c in _section(f, "criteria")]
    lines += [f"unknown {u['id']}: {one(u['question'])}" for u in out["unknowns"]]
    lines += [f"skipped {s['behaviour']}: {s['reason']}" for s in out["skipped"]]
    if written:
        lines.append(f"Written to blueprint.json: {len(out['features'])} features, {len(out['unknowns'])} unknowns.")
    elif changed:
        lines.append(f"Not written: {len(out['features'])} features, {len(out['unknowns'])} unknowns. Add --write to "
                     "write them into blueprint.json.")
        if problems:
            lines += [f"--write would refuse this: {p}" for p in problems] + ["To fix it: " + _way_out(root, out)]
            return lines
    else:
        lines.append("Nothing to adopt; nothing was written.")
    if changed:
        lines.append(REVIEW + run_hint(root, "validate") + ".")
    return lines
