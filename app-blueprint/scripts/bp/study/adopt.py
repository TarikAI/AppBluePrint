"""study.adopt: `study adopt` (contract 6.13): reviewed behaviours of a study become draft features and unknowns.

Only a behaviour that is `reviewed`, passes study check (synth.judge, the same judgement) and whose evidence is not all
stale or missing is adopted; every other one is listed under `skipped` with its reason. Without --write the change is
shown and nothing is written.

With --write everything slow (hashing, the copied-text check) happens before the lock. Inside core.state_lock the plan
is read again and the change is computed on what it holds now, so an edit made meanwhile is kept; then it is written
once, atomically, with the log line in the same hold. Nothing to adopt: nothing is written and nothing is logged, so a
second run changes no byte.

Text goes into the plan as the behaviour has it or not at all: a behaviour whose text holds a credential, an e-mail
address, a path of this machine, a control character, a format character that is no spelling (JOINERS) or, in its
title or area, a line break is skipped. One thing is left out of a text, and a note says so: the direction marks
U+200E and U+200F next to Hebrew or Arabic (_unmarked()), which editors put there. Secrets, addresses and names are
looked for with every character removed that shows nothing (synth.bare), and in the text as it is stored and as it
was written. What is not caught is said in LIMIT_OF_NAMES:
"password: at least 8 characters" is a rule and not a password. The texts made by joining (the
statement, the question) are judged as well, before and after they are cut.
A change that would give the plan a new validation error is refused, and so is one that would put two areas into one
feature because their names give the same id.

Adopted is what the plan holds: a behaviour whose criterion was deleted from the plan by hand is adopted again by the
next run, unless its status is set to rejected.
"""
import json
import re
import sys
import unicodedata

from bp import core, evidence, features, unknowns
from bp import plan as bplan
from bp.core import BlueprintError, emit, run_hint
from bp.migrate import plan_version
from bp.study import jsscan, safety, synth

LEVEL_OF = {"endpoint": "integration", "ipc": "integration", "command": "integration", "route": "e2e",
            "screen": "e2e", "deeplink": "e2e", "event": "unit", "other": "unit"}
TEXT_MAX = 300
SHOWN = 5  # files, ids or errors a message names before "and N more"
LAST_CRITERION = 999  # C[0-9]{1,3}
CLASH = "area-clash"  # two areas whose names give one feature id
# a name that announces a credential, then : or = and a value. Token forms are safety.SECRET_PATTERNS, not here.
# Patterns as text: safety.finditer runs them window by window. A name ends where its word ends: "secretary" is none,
# "clientSecret", "secretKey", "tokens" and "PGPASSWORD" are
_END = r"(?![a-z])(?!(?<=[A-Z])[A-Z])"
_MORE = r"(?i:keys?|values?|names?|hash|code|ids?|s)?" + _END
_GAP = r"""[\w-]{0,40}["'`\\]{0,4}\s{0,200}(?:[:=]|%3[aAdD])"""
_HEADER = r"(?i:authorization|cookie)" + _MORE + _GAP
_AUTH = (r"(?i)authorization[\s,;:(]{1,8}(?:header[\s,;:(]{1,8})?(?:basic|bearer|digest)[\s.,;:)]{1,8}"
         r"(?=\S{8})")
_NAMED = (r"(?:(?i:passw(?:or)?d|passphrase|passcode|secret|token|api[_ -]?key|access[_ -]?key|private[_ -]?key"
          r"|credential|session[_ -]?id)" + _MORE
          + r"|(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z]))(?i:pwd|pass|pin|otp)" + _END + ")" + _GAP)
SCHEMES = ("basic", "bearer", "digest", "token")
QUOTES = "\"'`\\"
SIGNS = QUOTES + " ,.;:()[]"
TOKEN = 20  # letters in a row that are no word
LOOK = 200  # characters after a name that are judged
LIMIT_OF_NAMES = (
    "a password, key or token written as plain words after 'password:' is not recognised, nor one without ':' or '=' "
    "right after its name ('password is ...', '**password**: ...', 'password (admin): ...'), with full-width signs, or "
    "with accents or look-alike letters in it; and a short note such as 'Password: required' is left out as if it were "
    "one")
# U+200C and U+200D are spelling after a letter or sign of a script that uses them, before another one of that script or
# at the end of the word, and between a digit and such a letter. The standard library has no joining data, so by block:
# the Arabic script, and the ten Indic blocks (Devanagari to Sinhala), 128 characters each
JOINERS = "\u200c\u200d"
ARABIC = ((0x600, 0x6FF), (0x750, 0x77F), (0x870, 0x8FF))
INDIC = (0x900, 0xDFF)
MARKS = "\u200e\u200f"  # left-to-right and right-to-left mark
FIELDS = ("area", "title", "given", "when", "then", "mustNot")  # what goes into the plan
# what stands for a value: {token}, ${token}, {{ token }}, <your token>; letters, _, - and spaces, so {hunter2} is one
_AFTER = r"""(?=[\s.,;)"'`\\]|$)"""
_ANGLED = r"<(?:[^\W\d]|[ -]){1,40}>" + _AFTER
_HOLE = r"(?:\$?\{{1,2}(?:[^\W\d]|[ -]){1,40}\}{1,2}" + _AFTER + "|" + _ANGLED + ")"
CREDENTIAL = ("its text holds a credential-like string (a known form, or a value after a name such as password or "
              "token); remove it from behaviours.json")
REVIEW = 'Next: review the draft features, plan their files, remove "draft", then run '


# ------------------------------------------------------------------------------------------------ what may be adopted

def _credential(text):
    """Whether text holds a value after a name that announces a credential."""
    for rx, strict in ((_HEADER, True), (_AUTH, True), (_NAMED, False)):
        for at, m in safety.finditer(rx, text):
            start = at + m.end() - m.start()
            while text[start:start + LOOK].isspace():  # any run of blanks may stand before the value
                start += LOOK
            value = text[start:start + LOOK].lstrip()
            if value and _is_value(value, strict):
                return True
    return False


def _word(text):
    """The first word of text that holds a letter or a digit, without the signs around it, or None."""
    for word in text.split():
        shown = [i for i, c in enumerate(word) if c.isalnum()]
        if shown:
            return word[shown[0]:shown[-1] + 1]
    return None


def _mixed(word):
    """Upper and lower case in one word; a capital at the start is none."""
    return word != word.upper() and word[1:] != word[1:].lower()


def _is_value(text, strict):
    """Whether what stands after a name is a value. A placeholder is none; after it only a word with a digit among
    letters, mixed case or TOKEN characters is one. The name of a scheme is none; what follows it is judged. Then, when
    strict, everything is a value; else a first token that is no plain word (it holds a digit, a sign, a quote or mixed
    case, or is long), or a word with nothing after it on its line. A plain word that others follow is prose
    ("password: at least 8 characters")."""
    line = text if strict else text.splitlines()[0]
    quoted = line[0] in QUOTES
    while True:
        line = line.lstrip(SIGNS if strict else QUOTES)
        hole = re.match(_HOLE, line[:60])
        if hole:
            w = _word(line[hole.end():])
            return w is not None and (_mixed(w) or len(w) >= TOKEN
                                      or any(c.isdigit() for c in w) and any(c.isalpha() for c in w))
        parts = line.split(None, 1)
        if not parts or parts[0].strip(SIGNS).lower() not in SCHEMES:
            break
        line = parts[1] if len(parts) > 1 else ""
    if strict or not parts:
        return _word(line) is not None
    word = parts[0].rstrip(",.;)")
    if quoted or not word:
        return bool(word)
    return (len(parts) == 1 or len(word) >= TOKEN or any(unicodedata.category(c)[0] not in "LM" for c in word)
            or _mixed(word))


def _named_forms(text):
    """The forms of a text in which a name and its value are looked for: as written, decoded with tags kept, and
    decoded with tags dropped, where a placeholder such as <your token> is no tag."""
    kept = synth.decode(text, tags=True)
    out, pos = [], 0
    for at, m in safety.finditer(_ANGLED, kept):
        out += [kept[pos:at], "{x}"]
        pos = at + len(m.group())
    return [text, kept, synth.decode("".join(out) + kept[pos:])]


def _script(c, classes="LM"):
    """The script of a letter or a sign on one, when words of that script are spelled with joiners, else None."""
    o = ord(c)
    if unicodedata.category(c)[0] not in classes:
        return None
    if any(a <= o <= b for a, b in ARABIC):
        return "Arabic"
    return o >> 7 if INDIC[0] <= o <= INDIC[1] else None


def _spelling(before, after):
    """Whether a joiner between these two characters ("" for none) is spelling."""
    here, there = before and _script(before), after and _script(after)
    if here:
        return here == there or not after or after.isspace() or unicodedata.category(after)[0] in "PSZ"
    if there and before and unicodedata.category(before) == "Nd":
        return before.isascii() or _script(before, "N") == there
    return False


def _hidden(text):
    """The format characters of text that are no spelling, as U+XXXX, each once."""
    if text.isascii():
        return []
    return [f"U+{ord(c):04X}" for c in dict.fromkeys(
        c for i, c in enumerate(text) if unicodedata.category(c) == "Cf"
        and not (c in JOINERS and _spelling(text[i - 1:i], text[i + 1:i + 2])))]


def _unmarked(text):
    """(text without the direction marks whose nearest letter to the left or right is Hebrew or Arabic, those marks as
    U+XXXX). They set the order of what stands around them on the screen and are no part of a word."""
    if not any(m in text for m in MARKS):
        return text, []
    out = bytearray(len(text))
    for places in (range(len(text)), range(len(text) - 1, -1, -1)):
        beside = False
        for i in places:
            c = text[i]
            if c.isalpha():
                beside = c >= "\u0590" and unicodedata.name(c, "").startswith(("HEBREW", "ARABIC"))
            elif beside and c in MARKS:
                out[i] = 1
    gone = sorted({f"U+{ord(c):04X}" for c, o in zip(text, out) if o})
    return "".join(c for c, o in zip(text, out) if not o), gone


def _cut(text, length=TEXT_MAX):
    return text if len(text) <= length else text[:length].rstrip(JOINERS)


def _unfit(root, texts, made=(), raw=()):
    """Why texts, {field: text as it is stored}, may not go into the plan, or None: judged one by one, joined, as JSON
    writes them, and as a person would read them (decoded), without characters that show nothing and with them. made:
    what was put together from fields and maybe cut; a name and its value are looked for in the fields, where the end
    of a text is known. raw: the fields as they were written."""
    names, texts = list(texts), list(texts.values())
    fields = [safety.clean_text(synth.bare(t)) for t in texts]
    shown = fields + [safety.clean_text(synth.bare(t)) for t in made]
    fields += [safety.clean_text(t) for t in dict.fromkeys((*texts, *raw)) if synth.bare(t) != t]
    shown += fields[len(texts):]
    named = fields + ["\n".join(fields[:len(texts)])]  # a value may stand in the field after its name
    named = [form for t in named for form in _named_forms(t)]
    whole = "".join(shown)  # a token may be cut in two; a name and its value are not glued to other words
    for t in dict.fromkeys((*shown, whole, " ".join(shown), *(form for t in shown for form in synth.forms(t)), *named)):
        if safety.scrub(t)[1] or safety.scrub(json.dumps(t))[1]:
            return CREDENTIAL
        if jsscan.hide_emails(t) != t:
            return "its text holds an e-mail address; remove it from behaviours.json"
    if any(map(_credential, dict.fromkeys(named))):
        return CREDENTIAL
    if evidence.typed_path(root, "\n".join((*texts, *raw, *made, *shown))):  # typed by a person or an agent
        return "its text holds a path of this machine; remove it from behaviours.json"
    if any(synth.has_control(t, "\n\r\t") for t in (*texts, *made)):
        return "its text holds a control character; remove it from behaviours.json"
    odd = [f"{_some(codes)} in {name}" for name, codes in zip(names, map(_hidden, texts)) if codes]
    odd = odd or [_some(codes) for codes in map(_hidden, made) if codes]
    if odd:
        return f"its text holds a format character that shows nothing: {'; '.join(odd)}; remove it from behaviours.json"
    return None


def _question(f):
    return "Confirm: WHEN " + f["when"] + " THEN " + (f["then"] or "?")


def _uncertain(f):
    return f["basis"] == "inferred" or f["uncertainty"] == "high"


def judged_items(root, study, behaviours, resolvers):
    """(items, Judgement): per behaviour its fields as the plan gets them, its name, `early` (why it is no input at
    all), `refused` (why it may not be adopted) and `note` (what was left out of its text, or None). Everything here
    is done before the lock."""
    j = synth.judge(root, study, behaviours, resolvers)
    items, judged = [], {}
    for i, f in enumerate(j.fields):
        early = refused = note = None
        if f["status"] != "reviewed":
            known = f["status"] in evidence.BEHAVIOUR_STATUSES
            early = f"status is {f['status']}, not reviewed" if known else "status is not reviewed"
        elif j.codes.get(i):
            refused = "study check: " + ", ".join(dict.fromkeys(j.codes[i]))
        elif i in j.stale:
            refused = "all its evidence is stale or missing"
        else:
            raw = tuple(f[k] for k in FIELDS)
            clean = {k: _unmarked(v) for k, v in zip(FIELDS, raw) if v}
            f = dict(f, **{k: text for k, (text, _) in clean.items()})
            gone = sorted({c for _, codes in clean.values() for c in codes})
            if gone:
                note = (f"behaviour {j.names[i]}: left out direction marks that show nothing ({', '.join(gone)}) in "
                        + ", ".join(k for k, (_, codes) in clean.items() if codes))
            if raw not in judged:
                judged[raw] = _unfit(root, {k: f[k] for k in clean}, (_question(f), _cut(_question(f))),
                                     [v for v in raw if v])
            refused = judged[raw]
            if not refused and any(synth.has_control(f[k]) for k in ("area", "title")):
                refused = "its title or area holds a line break or a tab; put it on one line in behaviours.json"
            if not refused and not any(c.isascii() and c.isalnum() for c in f["area"]):
                refused = ("its area has no letter a to z and no digit to make a feature id from; rename the area in "
                           "behaviours.json")
        items.append({"name": j.names[i], "fields": f, "early": early, "refused": refused, "note": note})
    return items, j


def _same_id(items):
    """{feature id: the areas that give it} where areas with different names give one id. Case, spaces and punctuation
    make no other name. Only areas that may stand in the plan are named."""
    areas = {}
    for item in items:
        f = item["fields"]
        if item["early"] is None and item["refused"] is None:
            name = " ".join("".join(c if c.isalnum() else " " for c in synth.bare(f["area"]).casefold()).split())
            areas.setdefault("F-" + core.slug(f["area"]), {}).setdefault(name, safety.one_line(f["area"])[:80])
    return {fid: sorted(names.values()) for fid, names in areas.items() if len(names) > 1}


def _notes(items, clashes):
    """What the author of the adopted items should know: marks left out of a text, and areas that differ in their
    signs only ("C", "C++") and go into one feature."""
    notes, areas = [i["note"] for i in items if i["note"]], {}
    for area in (i["fields"]["area"] for i in items):
        name = " ".join(area.casefold().replace("-", " ").replace("_", " ").split())
        areas.setdefault("F-" + core.slug(area), {}).setdefault(name, safety.one_line(area)[:80])
    return notes + [f"the areas {_some(sorted(names.values()))} go into one feature, {fid}"
                    for fid, names in areas.items() if len(names) > 1 and fid not in clashes]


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


def change(raw, study, items, owner, milestone, bad_titles):
    """(the plan with the adoption, {"features", "unknowns", "skipped"}) from a raw plan that passed check_plan, by the
    six rules of 6.13. raw is not touched. bad_titles(fields, whole, cut) says why joined titles may not be
    written, or None."""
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
        titles, lead = "; ".join(i["fields"]["title"] for i in used), f"Learned from study {sid}: "
        statement = lead + titles
        if not there:
            why = bad_titles([i["fields"] for i in used], titles, _cut(titles, TEXT_MAX - len(lead)))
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
            feature = {"id": fid, "title": area[0].upper() + area[1:], "statement": _cut(statement),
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
    return {"id": uid, "question": _cut(_question(f)), "severity": "medium", "status": "open", "blocks": [fid],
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


class Refusal:
    """What keeps a change out of the plan, for the preview and the write alike: code (None when nothing does),
    problems (texts), files (every entry that would lack a feature) and next (the way out)."""

    def __init__(self, root, before, after, out, clashes):
        """before and after as check_plan returns them; clashes: _same_id() of the features the change touches."""
        old = _errors(before, root)
        new = {k: m for k, m in _errors(after, root).items() if k not in old}
        ids = list(dict.fromkeys([f["id"] for f in out["features"]]
                                 + [b for u in out["unknowns"] for b in u["blocks"]]))
        self.files = [entry for code, entry in new if code == "file-no-feature"]
        ways, self.problems = [], []
        for fid, names in clashes.items():
            self.problems.append(f"the areas {_some(names)} all give the feature id {fid}")
        if clashes:
            ways.append("in behaviours.json give those behaviours one area, or areas whose ids differ")
        if self.files:
            self.problems.append(f"{len(self.files)} planned files and patterns name no feature and are not "
                                 f"infrastructure: {_some(self.files)}")
            ways.append('in .blueprint/blueprint.json give each of those files and patterns the feature it serves, '
                        f'such as "features": ["{ids[0]}"] (this adoption has {_some(ids)}), or "infrastructure": true')
        taken = [safety.one_line(m) for (code, _), m in new.items() if code == "unknown-blocks"]
        if taken:
            self.problems += taken
            ways.append("rename the area in behaviours.json: its feature id is the id of a phase or milestone")
        rest = [safety.one_line(m) for (code, _), m in new.items() if code not in ("file-no-feature", "unknown-blocks")]
        if rest:
            self.problems += rest
            ways.append("fix the errors named in .blueprint/blueprint.json")
        self.code = CLASH if clashes else "plan-invalid" if self.problems else None
        self.next = None
        if ways:
            self.next = f"{'; '.join(ways)}; then {core.AGAIN}, and after it: {run_hint(root, 'validate')}"

    def error(self):
        lead = "" if self.code == CLASH else "the plan would no longer pass validate: "
        return BlueprintError(self.code, f"{lead}{'; '.join(self.problems[:SHOWN])}; nothing was written",
                              entry="blueprint.json", next=self.next)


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
    behaviours = synth.read_limited(root, sid)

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
    items, j = judged_items(root, study, behaviours, getattr(args, "resolvers", None))
    same_id = _same_id(items)
    if wanted:
        have = {i["name"] for i in items}
        items = [i for i in items if i["name"] in wanted]
        items += [{"name": b, "fields": None, "early": "the study has no such behaviour", "refused": None,
                   "note": None}
                  for b in wanted if b not in have]
    asked, verdicts = {}, {}

    def ask(fields, whole, cut):  # one change that only notes which titles are joined, to judge them all at once
        asked[whole, tuple(f["id"] for f in fields)] = fields, cut

    def judge_titles():
        keys = [k for k in asked if k not in verdicts]
        verdicts.update({k: _unfit(root, {}, (k[0], asked[k][1])) for k in keys})
        keys = [k for k in keys if not verdicts[k]]
        try:
            for k, copied in zip(keys, j.copies.titles([asked[k][0] for k in keys])):
                if copied:
                    verdicts[k] = ("the titles of its area, read one after another, repeat text of the studied app; "
                                   "reword them")
        except safety.Stop:
            verdicts.update(dict.fromkeys(keys, synth.UNFINISHED))

    def bad_titles(fields, whole, cut):
        return verdicts[whole, tuple(f["id"] for f in fields)]

    def compute(raw, plan):
        change(raw, study, items, args.owner, args.milestone, ask)
        judge_titles()
        new, out = change(raw, study, items, args.owner, args.milestone, bad_titles)
        touched = {f["id"] for f in out["features"]} | {b for u in out["unknowns"] for b in u["blocks"]}
        return new, out, bool(touched), Refusal(root, plan, bplan.check_plan(new, root) if touched else plan, out,
                                                {k: v for k, v in same_id.items() if k in touched})

    new, out, changed, refusal = compute(raw, plan)  # also fills verdicts, so the hold below stays short
    written = False
    if args.write and changed:
        with core.state_lock(root):
            new, out, changed, refusal = compute(*read_plan())
            if refusal.code:
                raise refusal.error()
            if changed:
                _write(root, new, {"event": "adopt", "study": sid, "features": [f["id"] for f in out["features"]],
                                   "unknowns": [u["id"] for u in out["unknowns"]]})
                written = True
    taken = {i["name"] for i in items} - {s["behaviour"] for s in out["skipped"]}
    warnings = [w for w in j.warnings if w["code"] in (synth.REPEATED, synth.NOTHING)
                or w["entry"].removeprefix(f"behaviour {sid}/") in taken]
    notes = _notes([i for i in items if i["name"] in taken], same_id)
    emit(args, args.cmd, dict(out, warnings=warnings, notes=notes, written=written, refusal=refusal.code, problems=refusal.problems,
                              next=refusal.next, filesWithoutFeature=refusal.files, **synth.open_data(j)),
         _lines(root, out, changed, written, refusal, j, warnings, notes))


def _lines(root, out, changed, written, refusal, j, warnings, notes):
    def one(v):  # an existing draft is hand-edited, so its title or a criterion may be anything
        return safety.one_line(v) if isinstance(v, str) else ""
    lines = []
    for f in out["features"]:
        lines.append(f"feature {f['id']} (draft): {one(f.get('title'))}")
        lines += [f"  {c.get('id')} WHEN {one(c.get('action'))} THEN {one(c.get('expected'))}"
                  for c in _section(f, "criteria")]
    lines += [f"unknown {u['id']}: {one(u['question'])}" for u in out["unknowns"]]
    lines += [f"skipped {s['behaviour']}: {s['reason']}" for s in out["skipped"]]
    lines += [f"note: {n}" for n in notes]
    lines += [synth.finding_line(w) for w in warnings] + synth.open_lines(j)
    if j.compared and j.compared["excerpts"]:  # else a warning says so
        lines.append(synth.compared_line(j))
    if written:
        lines.append(f"Written to blueprint.json: {len(out['features'])} features, {len(out['unknowns'])} unknowns.")
    elif changed:
        lines.append(f"Not written: {len(out['features'])} features, {len(out['unknowns'])} unknowns. Add --write to "
                     "write them into blueprint.json.")
        if refusal.code:
            lines += [f"--write would refuse this: {p}" for p in refusal.problems] + ["To fix it: " + refusal.next]
            return lines
    else:
        lines.append("Nothing to adopt; nothing was written.")
    if changed:
        lines.append(f"Read the texts for passwords yourself: {LIMIT_OF_NAMES}.")
        lines.append(REVIEW + run_hint(root, "validate") + ".")
    return lines
