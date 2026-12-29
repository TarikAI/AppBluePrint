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
     folded too, and only identifiers of 40 characters or more that a tool wrote are deleted, so a note whose key is
     the copied sentence, or a cited key of two letters, hides nothing;
  3. letters and digits alone, so spacing and punctuation do not matter, also across any two fields of a behaviour,
     its fields in order, and the same field (or all fields) of neighbouring behaviours.
Both sides are compared in three forms (forms()): as written, decoded with tags kept, and decoded with tags dropped
(decode(): \\u, \\x and one-letter escapes, HTML entities, %XX), because an excerpt is a line of source, a behaviour is
what a person reads, and text stands between tags as well as inside them (alt="..."). Compared like an excerpt are
also the strings of 40 characters or more in the data of a record, and a key a tool took from the screen.
A key counts as an identifier only for the kinds of IDENTIFIERS and with at most KEY_WORDS words (in the
name of a screen the words of its class name): naming a route or a class is no copy, naming a screen by the sentence it
shows is one.
Characters that show nothing (bare(): Unicode class Cf and UNSEEN) are removed from both sides before anything is
compared.
What is caught: a run of 40 or more characters (pass 3: letters and digits) of such a text, under those disguises.
What is NOT caught is listed in LIMITS_OF_CHECK; check prints it. A clean check is no proof that a text is the
author's own.
Evidence of an app that is not the user's own and that cannot be read whole is an error for every behaviour, and so is
a check that cannot finish inside its time limit (fail closed). check and adopt refuse a behaviours.json over FILE_MAX
and a text in it over FIELD_MAX (too-large). When there was nothing to compare with, a warning says
so.
"""
import array
import bisect
import html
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
FILE_MAX = 8 * safety.MIB   # bytes of a behaviours.json that check and adopt read, and that synth writes
FIELD_MAX = safety.MIB      # bytes of one text in it
KEY_MAX = 200      # evidence.make_record cuts keys to this; a longer one was not written by the tool
MAX_NAMED = 5      # ids a message names before "and N more"
# kinds whose key is an identifier (a path, a name in code): never text of the screen. A kind that is not here has none:
# flow.screen and flow.step (what the screen shows), web.i18n-key and data.plist-key (often the sentence itself), notes
IDENTIFIERS = frozenset((
    "source.route", "source.entry", "source.env", "source.table", "source.test", "source.framework", "source.language",
    "web.route", "web.endpoint", "web.api-call", "web.payload-shape", "web.auth-step", "web.host", "web.page",
    "web.source-module", "web.framework", "web.flag",
    "desktop.package", "desktop.process", "desktop.ipc", "desktop.exposed-api", "desktop.setting", "desktop.protocol",
    "desktop.updater",
    "mobile.package", "mobile.screen", "mobile.permission", "mobile.service", "mobile.deeplink", "mobile.endpoint",
    "mobile.sdk", "mobile.framework", "mobile.setting",
    "data.table", "data.index", "data.trigger", "data.view", "data.endpoint", "data.rpc", "data.schema-type",
    "data.security", "trace.file", "secret.embedded"))
KEY_WORDS = 5       # an identifier with more words than this reads as a sentence and counts as text
AREA_WORD = 20      # an area that is one word up to this length is a plain name ("Settings")
NOTHING = "nothing-compared"   # the warning code of a check that had nothing to compare with
DAMAGED = "evidence-damaged"   # the error code of evidence that cannot be read whole
REPEATED = "evidence-duplicate"  # the warning code of lines left out because their id came before
LIMITS_OF_CHECK = (
    "a paraphrase, a translation, or the same words in another order",
    "a copy shorter than 40 characters, or with other words between its parts",
    "a copy with a route or another evidence key put into it",
    "text the store holds no excerpt of, and text it holds only in the claim of a record",
    "text of another study that the behaviour does not cite",
    "a copy split over behaviours that do not stand next to each other in behaviours.json",
    "a copy spread one word at a time over the names of areas",
    "letters from rare look-alike alphabets, and escapes other than \\u, \\x, HTML entities and %XX, or more than "
    "five deep",
    "text that the source writes as escapes: the store keeps 160 characters of a line, about 26 letters as \\uXXXX",
    "names of routes, classes, tables and channels that a tool wrote")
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


def _too_large(rel, what, nothing, way):
    return BlueprintError("too-large", f"{what}; {nothing}", entry=rel, next=f"{way}, then {core.AGAIN}")


def read_limited(root, sid):
    """read_list() for check and adopt, whose copied-text check needs up to about 120 bytes of memory for each byte:
    too-large when the file is over FILE_MAX or a text in it over FIELD_MAX."""
    path = evidence.study_dir(root, sid) / evidence.BEHAVIOURS_FILE
    rel = f".blueprint/studies/{sid}/{evidence.BEHAVIOURS_FILE}"
    try:
        size = os.lstat(path).st_size
    except OSError:  # read_list says what is wrong
        size = 0
    if size > FILE_MAX:
        raise _too_large(rel, f"{rel} is larger than {FILE_MAX // safety.MIB} MiB", "nothing was compared",
                         "shorten it or split the study")
    items = read_list(root, sid)
    for n, b in enumerate(items):
        f = read_fields(b)
        for k in COMPARED:
            if f[k] and len(f[k]) > FIELD_MAX // 4 and len(f[k].encode("utf-8", "surrogatepass")) > FIELD_MAX:
                raise _too_large(rel, f"{SHOWN.get(k, k)} of behaviour {f['id'] or f'behaviours[{n}]'} is larger than "
                                 f"{FIELD_MAX // safety.MIB} MiB", "nothing was compared", "shorten that text")
    return items


def read_list(root, sid):
    """The behaviours list of a study; bad-study when behaviours.json cannot be used."""
    items, problem = evidence.read_behaviours(root, sid)
    rel = f".blueprint/studies/{sid}/{evidence.BEHAVIOURS_FILE}"
    if problem:
        raise BlueprintError("bad-study", f"{rel} {problem}; nothing was changed", entry=rel,
                             next=f"fix or remove {rel}, then run: {run_hint(root, 'study list', 'commands/study')}")
    data = evidence.read_bytes(evidence.study_dir(root, sid) / evidence.BEHAVIOURS_FILE)
    named = evidence.loads(data.decode("utf-8")).get("study", sid) if data else sid
    if named != sid:  # copied from the folder of another study
        raise BlueprintError("bad-study", f"{rel} names another study than {sid}; nothing was changed", entry=rel,
                             next=f'put the behaviours of {sid} there, or set its "study" to {sid}, then {core.AGAIN}')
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
    return _without_endings(_parts(key.rstrip("./$"))[-1]) or key


def _parts(key):
    return key.replace("/", ".").replace("$", ".").split(".")


def _without_endings(name):
    cut = True
    while cut:
        cut = next((e for e in SCREEN_ENDINGS if name.endswith(e) and name != e), None)
        name = name[:-len(cut)] if cut else name
    return name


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


def _wordy(name):
    """Whether a camel-case name has more words than an identifier has, its component endings left out."""
    name = _without_endings(name)
    for _ in range(KEY_WORDS + 1):
        word = _first_word(name)
        if not word:
            return False
        name = name[name.index(word) + len(word):]
    return True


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
    return bool(_text(key) and len(key) <= KEY_MAX and not has_control(key)
                and not any(safety.scrub(k)[1] for k in (key, bare(key)))
                and not evidence.machine_path(root, key, cut=len(key) == KEY_MAX))


def _seed_of(key):
    """What a trace.file key '<seed> -> <path>' was seeded with, as a route key ('GET /a') or a path ('/a')."""
    seed = key.split(" -> ", 1)[0].strip()
    method, _, path = seed.partition(" ")
    if path.strip().startswith("/"):
        return keys.route_key(method, path.strip())
    return keys.path_template(seed) if seed.startswith("/") else None


def _is_identifier(rec):
    """Whether the key of a record is a name in code, by its kind, and not a text of the screen. A screen is named by
    a class or a file, where a sentence has no spaces: there the words of each part of the name are counted."""
    return (rec["kind"] in IDENTIFIERS and len(rec["key"].split()) <= KEY_WORDS
            and (rec["kind"] != "mobile.screen"
                 or len(rec["key"]) <= KEY_MAX and not any(map(_wordy, _parts(rec["key"])))))


def _by_tool(rec):
    return isinstance(rec.get("by"), str) and rec["by"].startswith(("tool:", "import:"))


def _step_of(records, screen):
    """(n, id) of the first step of a captured flow that shows a screen, or None."""
    steps = []
    for r in records:
        data = r.get("data")
        n = r["key"].partition(" ")[0]
        if r["kind"] == "flow.step" and isinstance(data, dict) and data.get("screen") == screen \
                and n.isascii() and n.isdigit() and len(n) < 7:
            steps.append((int(n), r["id"]))
    return min(steps, default=None)


def candidates(root, sid, records):
    """(candidate behaviours, how many triggers were left out) from the records of a study: one per trigger kind and
    key, each citing the records of the trigger and those that share its key. A trigger whose key is a text of the
    screen gets neutral words: its place in the captured flow, else the id of its record."""
    found, sharing, left_out, live = {}, {}, set(), _live(records)
    for r in live:
        kind, key = _trigger_kind(r), r["key"]
        shared = key
        if r["kind"] == "web.payload-shape":
            shared = next((key[:-len(e)] for e in (" request", " response") if key.endswith(e)), key)
        elif r["kind"] == "trace.file":
            shared = _seed_of(key)
        sharing.setdefault(shared, []).append(r["id"])
        if kind is not None:
            if _usable_key(root, key):
                found[kind, key] = found.get((kind, key), False) or _is_identifier(r)
            else:
                left_out.add((kind, key))
    out = []
    for (kind, key), identifier in found.items():
        cited, path = set(sharing.get(key, ())), key.partition(" ")[2]
        if kind == "route" and path.startswith("/"):  # a trace seeded with the path alone covers every method
            cited.update(sharing.get(path, ()))
        if identifier:
            name, title, area, when = key, key, area_of(kind, key), when_of(kind, key)
        else:
            step = _step_of(live, key)
            name = f"step {step[0]}" if step else min(cited)
            cited.update(step[1:] if step else ())
            place = f"the {kind} " + (f"in {name}" if step else f"of {name}")
            title, area, when = "T" + place[1:], "general", f"The user reaches {place}"
        digest = core.sha256_bytes(f"{sid}|{kind}|{key}".encode("utf-8")).removeprefix("sha256:")
        out.append({"id": "B-" + digest[:12], "area": area, "title": title, "when": when,
                    "then": "", "trigger": {"kind": kind, "key": name}, "basis": "inferred", "uncertainty": "high",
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
                text = evidence.dump_json({"study": sid, "behaviours": items})
                if len(text) > FILE_MAX // 4 and len(text.encode("utf-8", "surrogatepass")) > FILE_MAX:
                    rel = f".blueprint/studies/{sid}/{evidence.BEHAVIOURS_FILE}"
                    raise _too_large(rel, f"{rel} would become larger than {FILE_MAX // safety.MIB} MiB, which study "
                                     "check and study adopt refuse", "nothing was written",
                                     "study parts of the app in studies of their own")
                evidence.write_text(evidence.study_dir(root, sid) / evidence.BEHAVIOURS_FILE, text)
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
# what shows nothing and is not of class Cf: the other default-ignorable characters of Unicode (the grapheme joiner,
# Hangul fillers, Khmer inherent vowels, variation selectors, places kept for more of them) and the blank Braille
# pattern
UNSEEN = ((0x34F, 0x34F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2065, 0x2065), (0x2800, 0x2800),
          (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0xE0000, 0xE0FFF))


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


class _Bare(dict):
    """A str.translate table that deletes characters that show nothing."""

    def __missing__(self, o):
        shown = unicodedata.category(chr(o)) != "Cf" and not any(a <= o <= b for a, b in UNSEEN)
        self[o] = value = o if shown else None
        return value


_FOLD, _LETTERS, _BARE = _Fold(), _Letters(), _Bare()


def bare(text):
    """text without what shows nothing: format characters (class Cf: joiners, zero-width characters, direction marks,
    soft hyphens) and UNSEEN."""
    return text if text.isascii() else text.translate(_BARE)


# as text: safety.finditer runs it window by window
_ESCAPE = (r"""\\u\{[0-9A-Fa-f]{1,8}\}|\\u[0-9A-Fa-f]{4}|\\U[0-9A-Fa-f]{8}|\\x[0-9A-Fa-f]{2}"""
           r"""|(?:\\\\){1,500}|(?:\\[ntrbfv0]){1,500}|(?:\\['"`/]){1,500}"""
           r"""|&(?:#[0-9A-Za-z]|[A-Za-z][0-9A-Za-z])[0-9A-Za-z]{0,30};?"""
           r"""|(?:%[0-9A-Fa-f]{2}){1,300}""")
_ESCAPE_OR_TAG = _ESCAPE + "|<[^<>]{1,1000}>"
_ROUNDS = 5         # escapes inside escapes ("&amp;nbsp;", "%2520") that decode() undoes
_PIECE = 64 * 1024  # characters handled between two looks at the clock


def _unescaped(s):
    """What one match of _ESCAPE_OR_TAG stands for."""
    if s[0] == "<":
        return " "
    if s[0] == "%":
        return bytes.fromhex(s.replace("%", "")).decode("utf-8", "replace")
    if s[0] == "&":
        return html.unescape(s)
    if s[1] in "uUx":  # _ESCAPE matches these only with their digits
        code = int(s[2:].strip("{}"), 16)
        return chr(code) if code < 0x110000 else ""
    return " " if s[1] in "ntrbfv0" else s[1::2]  # a run of blanks, or of escaped quotes or backslashes


def decode(text, clock=lambda: None, tags=False):
    """text as a person would see it: escapes of source code, HTML entities and %XX undone, format characters dropped,
    and tags too unless they are to be kept (between < and > may stand a text of the screen, or code)."""
    rx = _ESCAPE if tags else _ESCAPE_OR_TAG
    for _ in range(_ROUNDS):
        text = bare(text)
        if not any(c in text for c in "\\&%<"):
            break
        out, pos, known = [], 0, {}
        for n, (at, m) in enumerate(safety.finditer(rx, text)):
            if not n % 4096:
                clock()
                known.clear()
            s = m.group()
            if s not in known:
                known[s] = _unescaped(s)
            if pos < at:
                out.append(text[pos:at])
            out.append(known[s])
            pos = at + len(s)
        before, text = text, "".join(out) + text[pos:]
        if text == before:
            break
    if any("\ud800" <= c <= "\udfff" for c in text):  # an emoji or rare letter written as two \\u escapes
        text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return bare(text)


def forms(text, clock=lambda: None):
    """The different ones of the three forms of a text: as written, decoded with tags kept, and with tags dropped."""
    kept = decode(text, clock, tags=True)
    return list(dict.fromkeys((text, kept, decode(text, clock) if "<" in kept else kept)))


def plain(text):
    """The normal form of 6.12: whitespace collapsed to one space, case folded; format characters dropped."""
    return " ".join(bare(text).casefold().split())


def fold(text, clock=lambda: None):
    """plain() without disguises: look-alikes, accents, compatibility forms and invisible characters folded. In pieces:
    str.translate copies its whole result each time a character that becomes many makes it grow."""
    out = []
    for i in range(0, len(text), _PIECE):
        clock()
        out.append(text[i:i + _PIECE].translate(_FOLD))
    return " ".join("".join(out).split())


def letters(folded):
    return folded.translate(_LETTERS)


class _Keys:
    """Deletes a set of keys from a text, the longest key at each place first, in one walk over the text.

    The keys are sorted. The longest key that begins a text stands, in that order, directly before the text or is a
    beginning of the key that does; so one search finds it, whatever the number and the lengths of the keys."""

    def __init__(self, values):
        self.sorted = sorted(v for v in values if v)
        self.longest = max(map(len, self.sorted), default=0)
        self.inner, open_ = [], []  # for each key: the lengths of the keys it begins with, itself included
        for v in self.sorted:
            while open_ and not v.startswith(open_[-1]):
                open_.pop()
            open_.append(v)
            self.inner.append([len(k) for k in open_])
        self.four = {v[:4] for v in self.sorted if len(v) >= 4}  # how the keys begin, to pass most places by
        self.short = {v[0] for v in self.sorted if len(v) < 4}

    def _size(self, piece):
        """The length of the longest key that piece begins with, or 0."""
        n = bisect.bisect_right(self.sorted, piece) - 1
        if n < 0:
            return 0
        shared = len(os.path.commonprefix((self.sorted[n], piece)))
        k = bisect.bisect_right(self.inner[n], shared)
        return self.inner[n][k - 1] if k else 0

    def delete(self, text, budget):
        if not self.sorted:
            return text
        out, done = [], 0
        four, short = self.four, self.short
        for start in range(0, len(text), _PIECE):
            budget.check_time()
            for i in range(start, min(start + _PIECE, len(text))):
                if (text[i:i + 4] in four or text[i] in short) and i >= done:
                    size = self._size(text[i:i + self.longest])
                    if size:
                        out.append(text[done:i])
                        done = i + size
        out.append(text[done:])
        return " ".join("".join(out).split())


def _reach(text, p, other, i):
    """How many characters from text[p] and from other[i] on are the same, compared in slices."""
    n, size = 0, WINDOW
    while text[p + n:p + n + size] == other[i + n:i + n + size]:
        if len(text) <= p + n + size:
            return len(text) - p
        n, size = n + size, size * 2
    while size > 1:
        size = (size + 1) // 2
        if text[p + n:p + n + size] == other[i + n:i + n + size]:
            n += size
    return n


def _windows(docs, corpus, budget):
    """For each text of docs, the starts of its 40-character windows that occur in a text of corpus.

    Any such window holds one block of 20 characters that starts at a multiple of 20 in the text of docs; that block
    stands for the windows that start at most 19 before it. The first place of a block in the corpus is followed as
    far as the two texts agree, which settles a copy of any length at once. For the blocks this leaves open, windows
    of the corpus are kept in a set and looked up: only those whose block has the same 10 characters before it, or
    after it, as in docs (every window has 10 on one side of its block)."""
    half, side, before = WINDOW // 2, WINDOW // 4, WINDOW // 2 - 1
    blocks, first, near, seen, known, places, found = set(), {}, set(), set(), set(), [], []
    for text in docs:
        budget.check_time()
        blocks.update(text[i:i + half] for i in range(0, len(text) - half + 1, half))
    for text in corpus:
        budget.check_time()
        places.append(array.array("Q", [i for i in range(len(text) - half + 1) if text[i:i + half] in blocks]))
        for i in places[-1]:
            block = text[i:i + half]
            if block not in first or first[block][1] < before <= i:  # better one with room before it
                first[block] = (text, i)
    for text in docs:
        budget.check_time()
        runs, left, p, last = [], [], 0, len(text) - WINDOW
        while p <= last + half:
            block = text[p:p + half]
            if block in first:
                other, i = first[block]
                back = next(k for k in range(min(before, p, i), -1, -1) if text[p - k:p] == other[i - k:i])
                end = p + _reach(text, p, other, i) - WINDOW  # the last window the two texts share
                if p - back <= end:
                    runs.append((p - back, end))
                if back < min(before, p) or end < min(p, last):
                    left.append(p)
                    near.update((text[max(0, p - side):p + half], text[p:p + half + side]))
                p = max(p, end - end % half)  # the blocks up to there are settled
            p += half
        found.append((runs, left))
    for text, at in zip(corpus, places) if near else ():
        budget.check_time()
        left = right = 0  # the next window to keep of those that reach further to the left, or to the right
        for i in at:
            if text[max(0, i - side):i + half] in near:
                seen.add(text[max(0, i - side):i + half])
                start, left = max(left, i - before), max(left, min(i - side, len(text) - WINDOW) + 1)
                known.update(text[s:s + WINDOW] for s in range(start, left))
            if text[i:i + half + side] in near:
                seen.add(text[i:i + half + side])
                start, right = max(right, i - side), max(right, min(i, len(text) - WINDOW) + 1)
                known.update(text[s:s + WINDOW] for s in range(start, right))
    out = []
    for text, (runs, left) in zip(docs, found):
        budget.check_time()
        left = [p for p in left if text[max(0, p - side):p + half] in seen or text[p:p + half + side] in seen]
        starts = array.array("Q", (s for p in left for s in range(max(0, p - before), min(p, len(text) - WINDOW) + 1)
                                   if text[s:s + WINDOW] in known))
        done = 0
        for start, end in runs:
            starts.extend(range(max(start, done), end + 1))
            done = max(done, end + 1)
        out.append(sorted(set(starts)) if left else starts)
    return out


COMPARED = ("title", "given", "when", "then", "mustNot", "area", "id", "triggerKey", "uncertaintyNote")
JOINED = ("title", "given", "when", "then", "mustNot", "area")
SHOWN = {"triggerKey": "trigger.key"}


class CopyCheck:
    """The copied-text check of one study (see the module docstring): made from the texts of the app and the keys in
    scope. Its clock starts with the first comparison, so what ran before does not use up its time."""

    def __init__(self, texts, all_keys, tool_keys):
        self._budget = self.passes = None
        self.tool_keys = set(tool_keys)
        self.texts = sorted({e for e in texts if e})
        self.all_keys = all_keys

    @property
    def budget(self):
        if self._budget is None:
            self._budget = safety.Budget()
        return self._budget

    def _clock(self):
        self.budget.check_time()

    def _prepare(self):
        """[(normal form, keys, letters only, corpus)] of the three passes, made on first use."""
        if self.passes is None:
            texts = sorted({v for e in self.texts for v in forms(e, self._clock)})
            every = _Keys({plain(k) for k in self.all_keys})
            long_keys = _Keys({k for k in map(self._fold, self.tool_keys) if len(k) >= WINDOW})
            first = {every.delete(plain(e), self.budget) for e in texts}
            second = {long_keys.delete(self._fold(e), self.budget) for e in texts}
            third = {letters(e) for e in second}
            self.passes = [(plain, every, None, sorted(first)), (self._fold, long_keys, None, sorted(second)),
                           (self._fold, long_keys, letters, sorted(third))]
        return self.passes

    def _fold(self, text):
        return fold(text, self._clock)

    def _form(self, text, step):
        normal, drop, last, _ = step
        out = drop.delete(normal(text), self.budget)
        return last(out) if last else out

    def _own_words(self, f):
        """The fields of a behaviour to compare. What synth wrote from an identifier a tool stored (the key itself as
        title, its area, the WHEN of its template) names a fact and is left out."""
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

    @staticmethod
    def _spread(f, area):
        """The fields of _own_words() that are read one after another: a plain name used as an area, and a title that
        only repeats it, are left out (six areas named as the menu of an app names them are no copy). area: the one of
        the behaviour, also when synth wrote it."""
        name = fold(area or "")
        word = name if len(name) <= AREA_WORD and " " not in name else None
        return [k for k in JOINED if k in f and (k not in ("area", "title") or fold(f[k]) != word)]

    def behaviours(self, items):
        """{index: names of the fields that repeat text of the app} for read_fields() results."""
        hits = {}
        if not self.texts:
            return hits
        own = [self._own_words(f) for f in items]
        spread = [self._spread(f, item["area"]) for f, item in zip(own, items)]
        read = [{k: forms(v, self._clock) for k, v in f.items()} for f in own]
        for n in range(max((len(v) for f in read for v in f.values()), default=1)):
            self._compare([{k: v[min(n, len(v) - 1)] for k, v in f.items()} for f in read], spread, hits)
        return hits

    def _compare(self, own, spread, hits):
        for step in self._prepare():
            docs = [(i, k, self._form(v, step)) for i, f in enumerate(own) for k, v in f.items()]
            for (i, k, _), at in zip(docs, _windows([d[2] for d in docs], step[3], self.budget)):
                if at:
                    hits.setdefault(i, set()).add(SHOWN.get(k, k))
        forms = [{k: self._form(f[k], step) for k in keys_} for f, keys_ in zip(own, spread)]  # the last step
        docs = []
        for i, f in enumerate(forms):
            docs += [[(i, a, f[a][-WINDOW + 1:]), (i, b, f[b][:WINDOW - 1])] for a in f for b in f if a != b]
        self._joined(docs, step[3], hits)
        rest = [i for i in range(len(forms)) if i not in hits]
        self._joined([[(i, k, t) for i in rest for k, t in forms[i].items()]]
                     + [[(i, k, forms[i][k]) for i in rest if k in forms[i]] for k in JOINED], step[3], hits)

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

    def titles(self, groups):
        """For each group of behaviours, whether their titles, read one after another, repeat text of the app. All
        groups in one call: each search walks over all the texts of the app."""
        out = [False] * len(groups)
        if self.texts and groups:
            read = [forms("; ".join(f["title"] for f in items if "title" in self._spread(self._own_words(f), f["area"])),
                          self._clock) for items in groups]
            for step in self._prepare():
                docs = [(i, self._form(t, step)) for i, texts in enumerate(read) for t in texts]
                for (i, _), at in zip(docs, _windows([d for _, d in docs], step[3], self.budget)):
                    out[i] = out[i] or bool(at)
        return out


# ------------------------------------------------------------------------------------------------ the judgement

class Judgement:
    """What study check says about the behaviours of a study. fields: read_fields() of each; names: how messages call
    it; codes: {index: error codes}; stale: indexes; errors and warnings: findings; notChecked: {evidence id: why its
    freshness was not judged}; unknown: cited records the tool cannot look at here; unread: cited studies whose
    study.json cannot be used, taken as not the user's own; copies: the CopyCheck; compared: what it had to compare
    with, {"records", "excerpts", "dataStrings"}, or None when every study in scope is the user's own; damaged: what
    is wrong with the evidence in scope; repeated: {study id: lines left out because their id came before}."""

    def __init__(self):
        self.fields, self.names, self.codes, self.stale = [], [], {}, set()
        self.errors, self.warnings, self.notChecked, self.unknown = [], [], {}, 0  # noqa: N815 (the JSON name)
        self.copies, self.unread, self.compared, self.damaged, self.repeated = None, [], None, [], {}


def _few(names):
    return ", ".join(names[:MAX_NAMED]) + (f" and {len(names) - MAX_NAMED} more" if len(names) > MAX_NAMED else "")


def _index(root, sid):
    """({evidence id: (study id, record)} of the whole store, {study id: (records, lines that are no record)}); an id in
    several studies belongs to sid when it holds it, else to the first."""
    out, counts = {}, {}
    for holder in sorted(evidence.study_ids(root), key=lambda s: (s != sid, s)):
        records, bad = evidence.load_info(root, holder)
        counts[holder] = len(records), bad
        for r in records:
            out.setdefault(r["id"], (holder, r))
    return out, counts


def _damage(root, holder, store, counts):
    """(what keeps the evidence of a study from being read whole, or None; how many different lines were left out
    because their id came before)."""
    name = f".blueprint/studies/{holder}/{evidence.EVIDENCE_FILE}"
    try:
        data = evidence.read_bytes(evidence.study_dir(root, holder) / evidence.EVIDENCE_FILE)
    except ValueError as e:
        return f"{name} {e}", 0
    if data is None:
        return f"{name} is missing", 0
    records, bad = counts[holder]
    odd = bad + sum(1 for h, r in store.values() if h == holder
                    and (not isinstance(r["source"].get("excerpt"), (str, type(None)))
                         or not isinstance(r.get("by"), str)))  # who wrote it decides what its key is
    if odd:
        return f"{odd} line(s) of {name} cannot be read as evidence", 0
    try:
        lines = {line.strip() for line in data.decode("utf-8").split("\n")} - {""}
    except UnicodeDecodeError:
        return f"{name} is not UTF-8 text", 0
    return None, len(lines) - records


def _strings(data):
    """The strings of WINDOW characters or more in the data of a record."""
    out, todo = [], [data]
    while todo:
        v = todo.pop()
        if isinstance(v, str) and len(v) >= WINDOW:
            out.append(v)
        elif isinstance(v, (dict, list)):
            todo += v.values() if isinstance(v, dict) else v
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


def _copy_check(root, study, store, counts, cited, j):
    """The CopyCheck of a study: the texts of the study itself when it is not the user's own, and those of the records
    it cites unless both studies are. A study whose record cannot be read is not the user's own. Fills in j.unread,
    j.compared, j.damaged and j.repeated."""
    sid = study["id"]
    mine = {sid: study["target"].get("own") is True}
    scope = {} if mine[sid] else {e: r for e, (holder, r) in store.items() if holder == sid}
    for e, (holder, rec) in cited.items():
        if holder not in mine:
            obj = evidence.read_study(root, holder)[0]
            mine[holder] = obj is not None and obj["target"].get("own") is True
            if obj is None:
                j.unread = sorted([*j.unread, holder])
        if not (mine[sid] and mine[holder]):
            scope[e] = rec
    if all(mine.values()):
        return CopyCheck((), (), ())
    scope = list(scope.values())
    for holder in sorted(h for h in mine if not mine[h]):
        damage, repeated = _damage(root, holder, store, counts)
        j.damaged += [damage] if damage else []
        if repeated > 0:
            j.repeated[holder] = repeated
    excerpts = [e for e in (r["source"].get("excerpt") for r in scope) if isinstance(e, str) and e]
    strings = [t for r in scope for t in _strings(r.get("data"))]
    shown = [r["key"] for r in scope if _by_tool(r) and not _is_identifier(r)]  # keys taken from the screen
    j.compared = {"records": len(scope), "excerpts": len(excerpts), "dataStrings": len(strings)}
    return CopyCheck(excerpts + strings + shown, [r["key"] for r in scope],
                     [r["key"] for r in scope if _by_tool(r) and _is_identifier(r)])


def finding_line(f):
    return f"{f['level']}: {f['message']}\n  next: {f['next']}"


def compared_line(j):
    """How much the copied-text check had to compare with, in words. Not for a j.compared of None."""
    c = j.compared
    more = f" and {c['dataStrings']} long texts in their data" if c["dataStrings"] else ""
    if c["excerpts"]:
        return f"Compared with the excerpts of {c['excerpts']} of {c['records']} records{more}."
    return (f"No record in scope holds an excerpt (0 of {c['records']}), so "
            + (f"only {c['dataStrings']} long texts in their data were compared." if more else
               "nothing was compared: text copied from the app cannot be found."))


def open_lines(j):
    """What check and adopt could not find out, one line each."""
    lines = []
    if j.notChecked:
        lines.append(f"{len(j.notChecked)} cited records were not checked for freshness ("
                     + ", ".join(sorted(set(j.notChecked.values()))) + "); that says nothing about them.")
    if j.unknown:
        lines.append(f"The freshness of {j.unknown} cited records is unknown: the tool cannot look at their source "
                     "from here.")
    if j.unread:
        lines.append(f"study.json of {_few(j.unread)} cannot be used, so the text of that app counts as not your own.")
    return lines


def open_data(j):
    """The same for --json."""
    return {"notChecked": j.notChecked, "unknown": j.unknown, "unreadStudies": j.unread, "compared": j.compared}


def judge(root, study, behaviours, resolvers=None):
    """The Judgement of a behaviours list (6.12). Reads the store and the studied targets; writes nothing."""
    j = Judgement()
    sid = study["id"]
    j.fields = [read_fields(b) for b in behaviours]
    j.names = [f["id"] or f"behaviours[{i}]" for i, f in enumerate(j.fields)]
    store, counts = _index(root, sid)
    cited = {e: store[e] for f in j.fields for e in f["evidence"] if e in store}
    j.copies = _copy_check(root, study, store, counts, cited, j)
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
            lost = sum(e not in store for e in f["evidence"])
            if lost == len(f["evidence"]):
                W("all its evidence is in no study", code="behaviour-stale",
                  next="cite ids that " + run_hint(root, "evidence list", "commands/evidence") + " shows")
            else:
                W("all its evidence is stale or missing: what it was learned from has changed or is gone"
                  + (f" ({lost} of {len(f['evidence'])} ids are in no study)" if lost else ""),
                  code="behaviour-stale", next="study the target again and review the behaviour")
        rests = [cited[e][1] for e in f["evidence"] if e in cited]
        if f["basis"] == "observed" and rests and all(r["basis"] == "inferred" or r.get("coverage") == "partial"
                                                      for r in rests):
            W("its basis is observed, but it rests only on inferred or partial records", code="behaviour-basis",
              next="cite a record that shows it, or set basis to inferred")
        if j.damaged:
            E("; ".join(j.damaged) + "; text copied from the studied app may go unseen", code=DAMAGED,
              next=f"restore that file, or study the app again with --replace, then {core.AGAIN}")
        if unfinished:
            E(UNFINISHED, code="behaviour-copied-text", next="shorten behaviours.json or split the study, then "
              + core.AGAIN)
        elif i in copied:
            E(f"{', '.join(sorted(copied[i]))} repeats {WINDOW} or more characters in a row of the studied app's "
              "text (alone, or read together with the behaviours next to it)", code="behaviour-copied-text",
              next="describe the behaviour in your own words; name a route or channel exactly as its evidence key does")
    for holder, n in j.repeated.items():
        name = f".blueprint/studies/{holder}/{evidence.EVIDENCE_FILE}"
        j.warnings.append({"level": "warning", "code": REPEATED, "message": f"{n} line(s) of {name} have the id of a "
                           "line before them and were not read; text copied from what they hold may go unseen",
                           "entry": f"study {holder}", "next": "keep one line for each id in that file, or study the "
                           f"app again with --replace, then {core.AGAIN}"})
    if j.compared and not j.compared["excerpts"]:
        j.warnings.append({"level": "warning", "code": NOTHING, "message": f"study {sid}: {compared_line(j)}",
                           "entry": f"study {sid}", "next": "read the texts against the app yourself before they are "
                           "adopted"})
    return j


def _check(args, root):
    study = evidence.load_study(root, args.study)
    items = read_limited(root, study["id"])
    j = judge(root, study, items, getattr(args, "resolvers", None))
    counts = evidence.behaviour_counts(items)
    lines = [finding_line(f) for f in j.errors + j.warnings]
    lines += open_lines(j)
    if j.compared:
        lines += [compared_line(j), "Not caught by the copied-text check:", *(f"  - {x}" for x in LIMITS_OF_CHECK)]
    total = ", ".join(f"{n} {s}" for s, n in counts.items())
    lines.append(f"{'OK: ' if not j.errors else ''}{len(items)} behaviours ({total}). {len(j.errors)} error(s), "
                 f"{len(j.warnings)} warning(s).")
    emit(args, args.cmd, {"errors": j.errors, "warnings": j.warnings, **open_data(j)}, lines)
    return 1 if j.errors else 0


def command(sub, args, root):
    """`study synth <S>` and `study check <S>` (7.2)."""
    return _check(args, root) if sub == "check" else _synth(args, root)
