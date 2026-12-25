"""study.synth: `study synth` and `study check` (contract 6.11, 6.12), and the judgement `study adopt` builds on.

`synth` turns the triggers in a study's evidence (routes, endpoints, screens, deep links, IPC channels, commands) into
candidate behaviours: one per trigger, WHEN filled in, THEN left to the agent. It adds, and never changes or deletes
what is in behaviours.json. `check` judges the behaviours of a study and writes nothing. judge() is the one judgement:
check prints it, adopt adopts only what passes it.

behaviours.json is edited by hand, so every field is read with read_fields(), where a value of the wrong type counts
as missing. Messages name a behaviour by its id only when the id has the right form, else by its place in the file,
and never repeat text of the file.

THE COPIED-TEXT CHECK (behaviour-copied-text). A study of an app the user does not own yields descriptions, never the
app's text. The text of each behaviour (title, given, when, then, mustNot, area, id, trigger.key, uncertaintyNote) is
compared with every excerpt of the study (superseded records too) and of the records it cites in other studies. 40
characters in a row are an error, looked for in three passes:
  1. the rule of 6.12: whitespace collapsed, case folded, every evidence key deleted from both sides;
  2. the text without its disguises: look-alike letters, accents, compatibility forms and invisible characters are
     folded too, and only keys of 40 characters or more that a tool wrote are deleted, so a note whose key is the
     copied sentence, or a cited key of two letters, hides nothing;
  3. letters and digits alone, so spacing and punctuation do not matter, also across any two fields of a behaviour,
     its fields in order, and the same field (or all fields) of neighbouring behaviours.
What is caught: a run of 40 or more characters (pass 3: letters and digits) of an excerpt, under those disguises.
What is NOT caught: a paraphrase; a translation; a copy shorter than 40 characters; a copy cut into pieces with other
words between them; text of the app of which the store holds no excerpt (an excerpt is one line of at most 160
characters, and most facts have none); a text that matches only after different evidence keys are deleted from it and
from the excerpt, when a key the behaviour does not cite cuts the match below 40 (pass 1 deletes every key in scope);
and text that is an evidence key a tool wrote, because naming a route or a
class is no copy. A clean check is therefore no proof that a text is the author's own.
When the check cannot finish inside its time limit, every behaviour it did not clear is an error (fail closed).
"""
import bisect
import os
import unicodedata

from bp import core, evidence
from bp.core import BlueprintError, emit, run_hint
from bp.study import keys, safety

TRIGGER_KINDS = ("route", "endpoint", "screen", "deeplink", "ipc", "command", "event", "other")
UNCERTAINTIES = ("low", "medium", "high")
NOTE = "Written by synth from the trigger only; the agent must state the result."
# evidence kind -> trigger kind (6.12 step 1); source.entry only when its data says bin
TRIGGERS = {"source.route": "route", "web.route": "route", "web.endpoint": "endpoint", "web.api-call": "endpoint",
            "data.endpoint": "endpoint", "data.rpc": "endpoint", "mobile.endpoint": "endpoint",
            "mobile.screen": "screen", "flow.screen": "screen", "mobile.deeplink": "deeplink",
            "desktop.protocol": "deeplink", "desktop.ipc": "ipc", "source.entry": "command"}
SCREEN_ENDINGS = ("ViewController", "Controller", "Activity", "Fragment", "Screen", "Page", "View")
WINDOW = 40        # characters in a row that make a copy (6.12)
KEY_MAX = 200      # evidence.make_record cuts keys to this; a longer one was not written by the tool
MAX_NAMED = 5      # ids a message names before "and N more"
NOT_CAUGHT = ("Not caught by the copied-text check: a paraphrase, a translation, a copy shorter than 40 characters or with "
              "other words between its parts, text of the app the store has no excerpt of, text that differs from it in "
              "evidence keys, and evidence keys a tool wrote.")
UNFINISHED = "the copied-text check did not finish in its time limit"


# ------------------------------------------------------------------------------------------------ reading

def _visible(c):
    return not c.isspace() and unicodedata.category(c) not in ("Cf", "Cc", "Cs", "Mn")


def _text(v):
    """A text value that shows something, else None (another type, empty, or only blanks and invisible characters)."""
    return v if isinstance(v, str) and any(_visible(c) for c in v) else None


def read_fields(b):
    """The fields of a behaviour (6.11) that check and adopt use. A value of the wrong type is None, as if missing."""
    b = b if isinstance(b, dict) else {}
    trigger = b.get("trigger")
    trigger = trigger if isinstance(trigger, dict) else {}
    cited = b.get("evidence")
    cited = cited if isinstance(cited, list) else []
    return {"id": b["id"] if isinstance(b.get("id"), str) and evidence.BEHAVIOUR_ID.fullmatch(b["id"]) else None,
            "area": _text(b.get("area")), "title": _text(b.get("title")), "given": _text(b.get("given")),
            "when": _text(b.get("when")), "then": _text(b.get("then")), "mustNot": _text(b.get("mustNot")),
            "triggerKind": _text(trigger.get("kind")), "triggerKey": _text(trigger.get("key")),
            "basis": _text(b.get("basis")), "uncertainty": _text(b.get("uncertainty")),
            "uncertaintyNote": _text(b.get("uncertaintyNote")), "status": _text(b.get("status")),
            "evidence": list(dict.fromkeys(x for x in cited if isinstance(x, str))),
            "evidenceOdd": sum(not isinstance(x, str) for x in cited)}


def read_list(root, sid):
    """The behaviours list of a study; bad-study when behaviours.json cannot be used."""
    items, problem = evidence.read_behaviours(root, sid)
    if problem:
        rel = f".blueprint/studies/{sid}/{evidence.BEHAVIOURS_FILE}"
        raise BlueprintError("bad-study", f"{rel} {problem}; nothing was changed", entry=rel,
                             next=f"fix or remove {rel}, then run: {run_hint(root, 'study list', 'commands/study')}")
    return items


def has_control(text, allowed=""):
    """True when text holds a control character or a line separator that is not in allowed."""
    return any(unicodedata.category(c) in ("Cc", "Zl", "Zp") and c not in allowed for c in text)


# ------------------------------------------------------------------------------------------------ synth: triggers

def _path_of(key):
    """The path of a route or endpoint key ('GET /a', '/a', 'GET host/a', 'https://host/a'), None for a key that has
    none ('query orders', 'Service.Method')."""
    at = key.find("/")
    if key[:at].endswith(":") and key.startswith("//", at):  # a scheme: the path starts after the host
        at = key.find("/", at + 2)
    return None if at < 0 else key[at:]


def _version(seg):
    return seg[:1] in ("v", "V") and seg[1:].isascii() and seg[1:].isdigit()


def screen_name(key):
    """The simple name of a component without its Activity, Fragment, ... endings (the whole name when nothing else
    is left)."""
    simple = key.replace("/", ".").replace("$", ".").rstrip(".").rsplit(".", 1)[-1]
    name, cut = simple, True
    while cut:
        cut = next((e for e in SCREEN_ENDINGS if name.endswith(e) and name != e), None)
        name = name[:-len(cut)] if cut else name
    return name or key


def _first_word(name):
    """The first word of a camel-case name: 'SnagList' -> 'Snag', 'HTMLView' -> 'HTML', 'sign_in' -> 'sign'."""
    start = next((i for i, c in enumerate(name) if c.isalnum()), None)
    if start is None:
        return ""
    end = start + 1
    while end < len(name) and name[end].isalnum():
        if name[end].isupper() and (not name[end - 1].isupper()
                                    or (end + 1 < len(name) and name[end + 1].islower())):
            break
        end += 1
    return name[start:end]


def area_of(kind, key):
    """The area of a trigger (6.12 step 2)."""
    if kind in ("route", "endpoint"):
        path = _path_of(key)
        if path is None:
            return "general"
        segs = [s for s in path.split("/") if s and s.casefold() != "api" and not _version(s)
                and not (s.startswith("{") and s.endswith("}"))]
        return segs[0] if segs else "root"
    if kind == "screen":
        return _first_word(screen_name(key)).lower() or "general"
    if kind == "deeplink" and "://" in key:
        host, _, path = key.split("://", 1)[1].partition("/")
        return next((s for s in path.split("/") if s), host) or "general"
    if kind == "ipc":
        ends = [key.index(c) for c in ":." if c in key]
        return (key[:min(ends)] if ends else key).strip() or "general"
    return "general"


def when_of(kind, key):
    """The WHEN of a trigger, from the templates of 6.12 step 3."""
    if kind == "route" and key.startswith("/"):  # a client-side route has no method
        return f"The user opens {key}"
    if kind in ("route", "endpoint"):
        return f"A client sends {key}"
    if kind == "screen":
        return f"The user opens the {screen_name(key)} screen"
    if kind == "deeplink":
        return f"The app is opened with a link to {key if '://' in key else key + '://'}"
    if kind == "ipc":
        return f'The renderer invokes IPC channel "{key}"'
    return f"The user runs the command {key}"


def _live(records):
    return [r for r in records if r.get("superseded") is not True]


def _trigger_kind(rec):
    kind = TRIGGERS.get(rec["kind"])
    if rec["kind"] == "source.entry":
        data = rec.get("data")
        return kind if isinstance(data, dict) and data.get("via") == "bin" else None
    return kind


def _usable_key(root, key):
    """A key that may be written into behaviours.json (emit refuses the others; a store can be edited or imported)."""
    return bool(_text(key) and len(key) <= KEY_MAX and not has_control(key) and not safety.scrub(key)[1]
                and not evidence.machine_path(root, key, cut=len(key) == KEY_MAX))


def _seed_of(key):
    """What a trace.file key '<seed> -> <path>' was seeded with, as a route key ('GET /a') or a path ('/a')."""
    seed = key.split(" -> ", 1)[0].strip()
    method, _, path = seed.partition(" ")
    if path.strip().startswith("/"):
        return keys.route_key(method, path.strip())
    return keys.path_template(seed) if seed.startswith("/") else None


def candidates(root, sid, records):
    """(candidate behaviours, how many triggers were left out) from the records of a study: one per trigger kind and
    key, each citing the records of the trigger and those that share its key."""
    found, sharing, left_out = {}, {}, set()
    for r in _live(records):
        kind, key = _trigger_kind(r), r["key"]
        shared = key
        if r["kind"] == "web.payload-shape":
            shared = next((key[:-len(e)] for e in (" request", " response") if key.endswith(e)), key)
        elif r["kind"] == "trace.file":
            shared = _seed_of(key)
        sharing.setdefault(shared, []).append(r["id"])
        if kind is not None:
            if _usable_key(root, key):
                found.setdefault((kind, key), None)
            else:
                left_out.add((kind, key))
    out = []
    for kind, key in found:
        cited, path = set(sharing.get(key, ())), key.partition(" ")[2]
        if kind == "route" and path.startswith("/"):  # a trace seeded with the path alone covers every method
            cited.update(sharing.get(path, ()))
        digest = core.sha256_bytes(f"{sid}|{kind}|{key}".encode("utf-8")).removeprefix("sha256:")
        out.append({"id": "B-" + digest[:12], "area": area_of(kind, key), "title": key, "when": when_of(kind, key),
                    "then": "", "trigger": {"kind": kind, "key": key}, "basis": "inferred", "uncertainty": "high",
                    "uncertaintyNote": NOTE, "evidence": sorted(cited), "status": "candidate"})
    return sorted(out, key=_order), len(left_out)


def _order(b):
    """The order of behaviours.json (6.11); a value of the wrong type sorts as empty, never raises."""
    b = b if isinstance(b, dict) else {}
    trigger = b.get("trigger") if isinstance(b.get("trigger"), dict) else {}
    return tuple(v if isinstance(v, str) else "" for v in (b.get("area"), trigger.get("kind"), trigger.get("key"),
                                                           b.get("id")))


def merge(existing, new):
    """(the list to write, added, kept): new candidates join the list, an id that is there keeps its behaviour."""
    have = {b["id"] for b in existing if isinstance(b, dict) and isinstance(b.get("id"), str)}
    add = [b for b in new if b["id"] not in have]
    return sorted(existing + add, key=_order), len(add), len(new) - len(add)


def _stamp(root, sid):
    """What tells that evidence.jsonl was replaced: its size, time and file number (None when it is not there)."""
    try:
        st = os.lstat(evidence.study_dir(root, sid) / evidence.EVIDENCE_FILE)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns, st.st_ino


def _synth(args, root):
    sid = evidence.load_study(root, args.study)["id"]
    if safety.is_link(evidence.studies_dir(root)):
        raise BlueprintError("write-failed", ".blueprint/studies is a link; nothing was written",
                             entry=".blueprint/studies", next=f"move .blueprint/studies away, then {core.AGAIN}")
    read_list(root, sid)  # a damaged file is refused before any work
    for _ in range(5):
        stamp = _stamp(root, sid)
        new, left_out = candidates(root, sid, evidence.load(root, sid))
        with core.state_lock(root):
            if _stamp(root, sid) != stamp:
                continue  # the study was replaced meanwhile: read its evidence again, outside the lock
            items, added, kept = merge(read_list(root, sid), new)
            if added:
                evidence.write_text(evidence.study_dir(root, sid) / evidence.BEHAVIOURS_FILE,
                                    evidence.dump_json({"study": sid, "behaviours": items}))
        break
    else:
        raise BlueprintError("state-busy", f"the evidence of study {sid} keeps changing; nothing was written",
                             entry=f"study {sid}", next=core.AGAIN)
    lines = [f"{added} candidates added, {kept} kept. Next: edit behaviours.json, then "
             + run_hint(root, f"study check {sid}", "study/synth")]
    if left_out:
        lines.append(f"{left_out} triggers left out: their keys cannot be stored (too long, or holding a control "
                     "character, a credential-like string or a path of this machine).")
    emit(args, args.cmd, {"added": added, "kept": kept, "leftOut": left_out}, lines)


# ------------------------------------------------------------------------------------------------ copied text

_LOOKALIKES = dict(zip("аеорсухіјѕһԁԛԝвнкмтгпӏ" "αορνυικτηεχβγωζμ" "օսհոցզ" "ıɑɡɩʏɴʀʜꜱᴀʙᴄᴅᴇɢɪᴊᴋʟᴍᴏᴘᴛᴜᴠᴡᴢđøłħŧƒ",
                       "aeopcyxijshdqwbhkmtrnl" "aopvuikthexbywzm" "ouhngq" "iagiynrhsabcdegijklmoptuvwzdolhtf"))
_INVISIBLE = "\u115f\u1160\u3164\uffa0"  # fillers that are letters to Unicode and show nothing


class _Fold(dict):
    """A str.translate table filled as characters appear: each character folded on its own (so a text of any length
    and any run of accents is folded in linear time)."""

    def __missing__(self, o):
        out = []
        for d in unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", chr(o).casefold()).casefold()):
            if d.isspace() or d == "\u2800":
                out.append(" ")
            elif d not in _INVISIBLE and unicodedata.category(d) not in ("Mn", "Me", "Cf", "Cc", "Cs"):
                out.append(_LOOKALIKES.get(d, d))
        self[o] = value = "".join(out)
        return value


class _Letters(dict):
    """A str.translate table over folded text that keeps letters and digits; 0 and o, and 1, i and l, count as one."""

    def __missing__(self, o):
        c = chr(o)
        self[o] = value = {"0": "o", "1": "l", "i": "l", "|": "l"}.get(c, c if c.isalnum() else "")
        return value


_FOLD, _LETTERS = _Fold(), _Letters()


def plain(text):
    """The normal form of 6.12: whitespace collapsed to one space, case folded."""
    return " ".join(text.casefold().split())


def fold(text):
    """plain() without disguises: look-alikes, accents, compatibility forms and invisible characters folded."""
    return " ".join(text.translate(_FOLD).split())


def letters(folded):
    return folded.translate(_LETTERS)


class _Keys:
    """Deletes a set of keys from a text, the longest key at each place first, in one walk over the
    text."""

    def __init__(self, values):
        self.values = {v for v in values if v}
        self.lengths = {}
        for v in self.values:
            self.lengths.setdefault(v[:4], set()).add(len(v))
        self.lengths = {k: sorted(v, reverse=True) for k, v in self.lengths.items()}
        self.first = {v[0] for v in self.values}
        self.starts = sorted({len(k) for k in self.lengths}, reverse=True)

    def delete(self, text, budget):
        if not self.values:
            return text
        out, done = [], 0
        budget.check_time()
        for n, i in enumerate([i for i, c in enumerate(text) if c in self.first]):
            if not n % 4096:
                budget.check_time()
            if i < done:
                continue
            for size in self.starts:  # by the first four characters, then by the lengths of the keys that have them
                end = 0
                for length in self.lengths.get(text[i:i + size], ()):
                    if text[i:i + length] in self.values:
                        end = i + length
                        break
                if end:
                    out.append(text[done:i])
                    done = end
                    break
        out.append(text[done:])
        return " ".join("".join(out).split())


def _windows(docs, corpus, budget):
    """For each text of docs, the starts of its 40-character windows that occur in a text of corpus. Any such window
    holds a whole block of 20 characters that starts at a multiple of 20 in the corpus text, so only windows around a
    known block are compared: one walk over docs, one over corpus, one over docs."""
    half, blocks = WINDOW // 2, set()
    for text in corpus:
        budget.check_time()
        blocks.update(text[i:i + half] for i in range(0, len(text) - half + 1, half))
    near, wanted = [], set()
    for text in docs:
        budget.check_time()
        spans, last = [], len(text) - WINDOW
        for i in [i for i in range(len(text) - half + 1) if text[i:i + half] in blocks]:
            low, high = max(0, i - half), min(i, last)
            if spans and low <= spans[-1][1]:
                spans[-1][1] = max(high, spans[-1][1])
            elif low <= high:
                spans.append([low, high])
        near.append(spans)
        for low, high in spans:
            wanted.update(text[s:s + WINDOW] for s in range(low, high + 1))
    found = set()
    if wanted:
        for text in corpus:
            budget.check_time()
            found.update(w for w in (text[s:s + WINDOW] for s in range(len(text) - WINDOW + 1)) if w in wanted)
    return [[s for low, high in spans for s in range(low, high + 1) if text[s:s + WINDOW] in found]
            for text, spans in zip(docs, near)]


COMPARED = ("title", "given", "when", "then", "mustNot", "area", "id", "triggerKey", "uncertaintyNote")
JOINED = ("title", "given", "when", "then", "mustNot", "area")
SHOWN = {"triggerKey": "trigger.key"}


class CopyCheck:
    """The copied-text check of one study (see the module docstring): made from the excerpts and keys in scope."""

    def __init__(self, excerpts, all_keys, tool_keys):
        self.budget = safety.Budget()
        self.tool_keys = set(tool_keys)
        self.passes = None
        self.excerpts = sorted({e for e in excerpts if e})
        self.all_keys = all_keys

    def _prepare(self):
        """[(normal form, keys, letters only, corpus)] of the three passes, made on first use."""
        if self.passes is None:
            every = _Keys({plain(k) for k in self.all_keys})
            long_keys = _Keys({k for k in map(fold, self.tool_keys) if len(k) >= WINDOW})
            first = {every.delete(plain(e), self.budget) for e in self.excerpts}
            second = {long_keys.delete(fold(e), self.budget) for e in self.excerpts}
            third = {letters(e) for e in second}
            self.passes = [(plain, every, None, sorted(first)), (fold, long_keys, None, sorted(second)),
                           (fold, long_keys, letters, sorted(third))]
        return self.passes

    def _form(self, text, step):
        normal, drop, last, _ = step
        out = drop.delete(normal(text), self.budget)
        return last(out) if last else out

    def _own_words(self, f):
        """The fields of a behaviour to compare. What synth wrote from a key a tool stored (the key itself as title,
        its area, the WHEN of its template) names a fact and is left out."""
        out = {k: f[k] for k in COMPARED if f[k]}
        if f["triggerKey"] in self.tool_keys:
            del out["triggerKey"]
            if f["title"] == f["triggerKey"]:
                del out["title"]
            if f["area"] == area_of(f["triggerKind"], f["triggerKey"]):
                out.pop("area", None)
            if f["when"] == when_of(f["triggerKind"], f["triggerKey"]):
                del out["when"]
        return out

    def behaviours(self, items):
        """{index: names of the fields that repeat text of the app} for read_fields() results."""
        hits = {}
        if not self.excerpts:
            return hits
        own = [self._own_words(f) for f in items]
        for step in self._prepare():
            docs = [(i, k, self._form(v, step)) for i, f in enumerate(own) for k, v in f.items()]
            for (i, k, _), at in zip(docs, _windows([d[2] for d in docs], step[3], self.budget)):
                if at:
                    hits.setdefault(i, set()).add(SHOWN.get(k, k))
        forms = [{k: self._form(f[k], step) for k in JOINED if k in f} for f in own]  # the last step: letters only
        docs = []
        for i, f in enumerate(forms):
            docs += [[(i, a, f[a][-WINDOW + 1:]), (i, b, f[b][:WINDOW - 1])] for a in f for b in f if a != b]
        self._joined(docs, step[3], hits)
        rest = [i for i in range(len(forms)) if i not in hits]
        self._joined([[(i, k, t) for i in rest for k, t in forms[i].items()]]
                     + [[(i, k, forms[i][k]) for i in rest if k in forms[i]] for k in JOINED], step[3], hits)
        return hits

    def _joined(self, docs, corpus, hits):
        """Add to hits what texts give when they are read one after another."""
        texts = ["".join(t for _, _, t in parts) for parts in docs]
        for parts, starts in zip(docs, _windows(texts, corpus, self.budget)):
            pos = 0
            for i, k, t in parts:  # a part is in a copy when a window that starts before its end reaches into it
                end = pos + len(t)
                n = bisect.bisect_right(starts, pos - WINDOW)
                if t and n < len(starts) and starts[n] < end:
                    hits.setdefault(i, set()).add(k)
                pos = end

    def text(self, text):
        """True when a text made from several behaviours repeats text of the app."""
        if not self.excerpts:
            return False
        return any(_windows([self._form(text, step)], step[3], self.budget)[0] for step in self._prepare())


# ------------------------------------------------------------------------------------------------ the judgement

class Judgement:
    """What study check says about the behaviours of a study. fields: read_fields() of each; names: how messages call
    it; codes: {index: error codes}; stale: indexes; errors and warnings: findings; notChecked: {evidence id: why its
    freshness was not judged}; unknown: cited records the tool cannot look at here; unread: cited studies whose
    study.json cannot be used, taken as not the user's own; copies: the CopyCheck."""

    def __init__(self):
        self.fields, self.names, self.codes, self.stale = [], [], {}, set()
        self.errors, self.warnings, self.notChecked, self.unknown = [], [], {}, 0  # noqa: N815 (the JSON name)
        self.copies, self.unread = None, []


def _few(names):
    return ", ".join(names[:MAX_NAMED]) + (f" and {len(names) - MAX_NAMED} more" if len(names) > MAX_NAMED else "")


def _index(root, sid):
    """{evidence id: (study id, record)} of the whole store; an id in several studies belongs to sid when it holds
    it, else to the first."""
    store = evidence.load_all(root)
    out = {}
    for holder in sorted(store, key=lambda s: (s != sid, s)):
        for r in store[holder]:
            out.setdefault(r["id"], (holder, r))
    return out


def _states(root, study, cited, resolvers, j):
    """{evidence id: fresh | stale | missing | unknown} for the cited records, each judged once with the study that
    holds it. A superseded record is left out (6.12): what is not there is missing."""
    states, by_study = {}, {}
    for eid, (holder, rec) in cited.items():
        if rec.get("superseded") is True:
            states[eid] = "missing"
        else:
            by_study.setdefault(holder, []).append(rec)
    for holder in sorted(by_study):
        recs = by_study[holder]
        obj = evidence.read_study(root, holder)[0]
        if obj is None:
            states.update({r["id"]: "unknown" for r in recs})
            j.notChecked.update({r["id"]: "bad-study" for r in recs})
            continue
        got, limits = evidence.freshness_check(root, obj, recs, resolvers=resolvers)
        states.update(got)
        j.notChecked.update(limits)
    j.unknown = sum(1 for eid, s in states.items() if s == "unknown" and eid not in j.notChecked)
    j.notChecked = dict(sorted(j.notChecked.items()))
    return states


def _copy_check(root, study, store, cited, j):
    """The CopyCheck of a study: the excerpts of the study itself when it is not the user's own, and those of the
    records it cites unless both studies are. A study whose record cannot be read is not the user's own."""
    sid = study["id"]
    mine = {sid: study["target"].get("own") is True}
    scope = [] if mine[sid] else [r for holder, r in store.values() if holder == sid]
    for holder, rec in cited.values():
        if holder not in mine:
            obj = evidence.read_study(root, holder)[0]
            mine[holder] = obj is not None and obj["target"].get("own") is True
            if obj is None:
                j.unread = sorted([*j.unread, holder])
        if not (mine[sid] and mine[holder]):
            scope.append(rec)
    excerpts = [r["source"].get("excerpt") for r in scope]
    tool = [r["key"] for r in scope if isinstance(r.get("by"), str) and r["by"].startswith(("tool:", "import:"))]
    return CopyCheck([e for e in excerpts if isinstance(e, str)], [r["key"] for r in scope], tool)


def judge(root, study, behaviours, resolvers=None):
    """The Judgement of a behaviours list (6.12). Reads the store and the studied targets; writes nothing."""
    j = Judgement()
    sid = study["id"]
    j.fields = [read_fields(b) for b in behaviours]
    j.names = [f["id"] or f"behaviours[{i}]" for i, f in enumerate(j.fields)]
    store = _index(root, sid)
    cited = {e: store[e] for f in j.fields for e in f["evidence"] if e in store}
    j.copies = _copy_check(root, study, store, cited, j)
    states = _states(root, study, cited, resolvers, j)
    try:
        copied, unfinished = j.copies.behaviours(j.fields), False
    except safety.Stop:
        copied, unfinished = {}, True
    count = {}
    for f in j.fields:
        count[f["id"]] = count.get(f["id"], 0) + 1

    for i, (raw, f) in enumerate(zip(behaviours, j.fields)):
        name = j.names[i]
        entry = f"behaviour {sid}/{name}" if f["id"] else f"study {sid} {name}"

        def E(message, *, code, next, i=i, name=name, entry=entry):  # noqa: A002, N802 (the names of 1.4)
            j.codes.setdefault(i, []).append(code)
            j.errors.append({"level": "error", "code": code, "message": f"behaviour {name}: {message}",
                             "entry": entry, "next": next})

        def W(message, *, code, next, name=name, entry=entry):  # noqa: A002, N802
            j.warnings.append({"level": "warning", "code": code, "message": f"behaviour {name}: {message}",
                               "entry": entry, "next": next})

        if not isinstance(raw, dict):
            E("is not an object", code="behaviour-id", next="remove that entry from behaviours.json")
            continue
        if f["id"] is None:
            E("the id is missing or has the wrong form; use B- then lowercase letters, digits and hyphens (48 at "
              "most)", code="behaviour-id", next="give it an id such as B-log-snag")
        elif count[f["id"]] > 1:
            E(f"{count[f['id']]} behaviours have this id", code="behaviour-id",
              next="rename or remove the others; an id names one behaviour")
        for field, value, allowed in (("basis", f["basis"], evidence.BASES),
                                      ("uncertainty", f["uncertainty"], UNCERTAINTIES),
                                      ("status", f["status"], evidence.BEHAVIOUR_STATUSES),
                                      ("trigger.kind", f["triggerKind"], TRIGGER_KINDS)):
            if value not in allowed:
                E(f"{field} must be one of {', '.join(allowed)}", code="behaviour-enum", next=f"set {field}")
        if f["status"] == "reviewed":
            missing = [k for k, v in (("when", f["when"]), ("then", f["then"]), ("area", f["area"]),
                                      ("title", f["title"]), ("trigger", f["triggerKind"] and f["triggerKey"]))
                       if not v]
            if f["uncertainty"] != "low" and not f["uncertaintyNote"]:
                missing.append("uncertaintyNote")
            if missing:
                E(f"reviewed, but {', '.join(missing)} is missing or not text", code="behaviour-incomplete",
                  next=f"fill in {', '.join(missing)}, or set status to candidate")
            absent = [e for e in f["evidence"] if e not in store]
            if not f["evidence"] and not f["evidenceOdd"]:
                E("reviewed, but it cites no evidence", code="behaviour-evidence",
                  next="cite the evidence ids it rests on, or set status to candidate")
            elif absent or f["evidenceOdd"]:
                formed = [e for e in absent if evidence.EVIDENCE_ID.fullmatch(e)]
                odd = len(absent) - len(formed) + f["evidenceOdd"]
                said = ([f"{_few(formed)} is in no study"] if formed else [])
                said += [f"{odd} entries of evidence are not evidence ids"] if odd else []
                E("; ".join(said), code="behaviour-evidence",
                  next="cite ids that " + run_hint(root, "evidence list", "commands/evidence") + " shows")
        if evidence.all_changed(states.get(e, "missing") for e in f["evidence"]):
            j.stale.add(i)
            W("all its evidence is stale or missing: what it was learned from has changed or is gone",
              code="behaviour-stale", next="study the target again and review the behaviour")
        if unfinished:
            E(UNFINISHED, code="behaviour-copied-text", next="shorten behaviours.json or split the study, then "
              + core.AGAIN)
        elif i in copied:
            E(f"{', '.join(sorted(copied[i]))} repeats {WINDOW} or more characters in a row of the studied app's "
              "text (alone, or read together with the behaviours next to it)", code="behaviour-copied-text",
              next="describe the behaviour in your own words; name a route or class exactly as its evidence key does")
    return j


def _check(args, root):
    study = evidence.load_study(root, args.study)
    items = read_list(root, study["id"])
    j = judge(root, study, items, getattr(args, "resolvers", None))
    counts = evidence.behaviour_counts(items)
    lines = [f"{f['level']}: {f['message']}\n  next: {f['next']}" for f in j.errors + j.warnings]
    if j.notChecked:
        lines.append(f"{len(j.notChecked)} cited records were not checked for freshness ("
                     + ", ".join(sorted(set(j.notChecked.values()))) + "); that says nothing about them.")
    if j.unknown:
        lines.append(f"The freshness of {j.unknown} cited records is unknown: the tool cannot look at their source "
                     "from here.")
    if j.unread:
        lines.append(f"study.json of {_few(j.unread)} cannot be used, so the text of that app counts as not your own.")
    if j.copies.excerpts:
        lines.append(NOT_CAUGHT)
    total = ", ".join(f"{n} {s}" for s, n in counts.items())
    lines.append(f"{'OK: ' if not j.errors else ''}{len(items)} behaviours ({total}). {len(j.errors)} error(s), "
                 f"{len(j.warnings)} warning(s).")
    emit(args, args.cmd, {"errors": j.errors, "warnings": j.warnings, "notChecked": j.notChecked,
                          "unknown": j.unknown, "unreadStudies": j.unread}, lines)
    return 1 if j.errors else 0


def command(sub, args, root):
    """`study synth <S>` and `study check <S>` (7.2)."""
    return _check(args, root) if sub == "check" else _synth(args, root)
