"""study.desktop: the desktop lane (contract 6.6): an Electron app.asar, or the folder of an installed Electron app.

The archive is read in memory through study.asar, nothing is extracted, run, loaded or fetched. Of an app the lane reads
its package.json, its JavaScript (.js, .mjs, .cjs) and its pages (.html, .htm); every other file is only counted. The
app's own files come before node_modules, so a limit costs the dependencies first.

What a scan of text can not see: a name built by code is left out and counted; a call through another name
(const { handle } = ipcMain) is not found; text in a comment reads like code.

Every excerpt holds matched expressions only (jsscan.excerpt_copy). A name that holds or touches a credential-like
string of the whole text, or that is a path on a computer, is dropped, counted and told in one study note.

Imports evidence (machine_path) and study.asar, study.jsscan and study.safety.
"""
import bisect
import itertools
import json
import re

from bp import evidence
from bp.study import asar, jsscan, safety

LANE = "desktop"
FORMATS = "an Electron app.asar file, or an app folder that holds resources/app.asar or resources/app/"
KINDS = dict(jsscan.KINDS, **{
    "desktop.package": "the app's name, version, entry file and dependencies, from its package.json",
    "desktop.process": "a file that starts a process: the main script, a preload script, a page or a script it loads",
    "desktop.ipc": "a channel between the main process and the pages",
    "desktop.exposed-api": "a function or value a preload script gives to the pages",
    "desktop.setting": "a security setting of a window switched to its less safe value",
    "desktop.protocol": "a URL scheme the app registers",
    "desktop.updater": "the updater the app uses",
    "secret.embedded": "a credential-like string embedded in a file",
})

SCRIPTS = (".js", ".mjs", ".cjs")
PAGES = (".html", ".htm")

UNPACKED = "unpacked files lie outside the archive; study the app folder to read them"
NOT_THERE = "an unpacked file the archive names is not in the app.asar.unpacked folder, or lies behind a link"
SHARED = "members that ask for far more bytes than the archive holds were not read"
STOPPED = "the reading stopped inside a file; not all of its records are stored"
DEEPER = "{} app.asar files lie deeper in the folder and were not read"
NOT_IN_APP = "this file was not found in the app"
CUT_OBJECT = "the object could not be read to its end; more names are possible"
UNSURE = "a '/' or a quote before this place can be read in two ways; what is code and what is text may be wrong here"
NO_VERSION = "package.json gives no version"
WHY = {"too-large": "a script, page or package.json over 5 MiB was not read",
       "binary": "a script, page or package.json is not text and was not read",
       "malformed": "a package.json or an archive could not be parsed",
       "depth": "a package.json or an archive header is nested deeper than the parser allows"}
LEFT = {  # what was left out: the study note, with its count
    "secret": "{} names that hold a credential-like string were not recorded",
    "local": "{} names that are a path on a computer were not recorded",
    "built": "{} names that code builds or that can not be a name were not recorded",
    "object": "{} exposeInMainWorld calls pass no object written in the call; its names were not read",
    "cut": "{} objects could not be read to their end",
    "unsure": "{} facts that stand in what may be a comment or a string were not recorded",
    "names": "{} dependency names were not kept (the record would be too large)",
    "place": "{} records share their place with another one and were not stored",
    "route": "{} path literals that name a file on a computer were not recorded as routes",
}

NAME_MAX = 200           # characters of a channel, an API name, a package name
DEPENDENCIES_BYTES = 3000    # of the names in one record (a record holds 4,096 bytes of data)
OBJECT_MAX = 1024 * 1024     # characters of one object literal
SHARE = 4                # members may share bytes; reading more than this many archives' worth stops

_LIT = r'''(?:"([^"\\\n]{0,2048})"|'([^'\\\n]{0,2048})'|`([^`\\\n]{0,2048})`)'''
_IPC = re.compile(r"(ipcMain|ipcRenderer|webContents)\s{0,32}\??\.\s{0,32}(handle|on|invoke|send)\s{0,8}\(\s{0,64}"
                  + _LIT)
_EXPOSE = re.compile(r"contextBridge\s{0,32}\??\.\s{0,32}exposeInMainWorld\s{0,8}\(\s{0,64}" + _LIT)
_SETTING = re.compile(r'''(nodeIntegration|contextIsolation|sandbox|webSecurity|allowRunningInsecureContent)["']?'''
                      r"\s{0,16}:\s{0,16}(true|false|!0|!1)")
_CLIENT = re.compile(r"setAsDefaultProtocolClient\s{0,8}\(\s{0,64}" + _LIT)
_PRIVILEGED = re.compile(r"registerSchemesAsPrivileged\s{0,8}\(\s{0,64}\[")
_SCHEME = re.compile(r'''scheme["']?\s{0,16}:\s{0,16}''' + _LIT)
_UPDATER = re.compile(r'''(?:from|require\s{0,8}\(|import\s{0,8}\(?)\s{0,64}'''
                      r'''["'`]electron-updater(?:/[^"'`\\\n]{0,200})?["'`]''')
_FEED = re.compile(r"autoUpdater\s{0,32}\??\.\s{0,32}setFeedURL\s{0,8}\(")
_PREFERENCES = re.compile(r'''webPreferences["']?\s{0,16}:\s{0,16}\{''')
_LITERAL = re.compile(_LIT)
_INTERPOLATION = re.compile(r"\$\{([^{}]{0,200})\}")
_TOKEN = re.compile(r'''["'`/(){}]|<!--''')         # what tells code from comments, strings, templates and patterns
_EOL = re.compile(r"[\n\r\u2028\u2029]")
_TEMPLATE = re.compile(r"[`\\$]")
_PATTERN = re.compile(r"[\\\n\r\u2028\u2029/\[\]]")  # what matters inside a regular expression
_QUOTED = re.compile(r'''["'\\\n\r]''')
_JUMP = re.compile(r"[(){}\[\],]")                # ... while a value of an object is skipped
_SCRIPT_OPEN = re.compile(r"(?i)<(?:!--|script(?=[\s/>]))")
_SCRIPT_CLOSE = re.compile(r"(?i)</script(?=[\s/>])")
_SCRIPT_TYPE = re.compile(r'''(?i)type\s{0,8}=\s{0,8}["']?([A-Za-z0-9.+/-]{0,80})''')
_SCRIPT_SRC = re.compile(r'''(?i)src\s{0,8}=\s{0,8}(?:"([^"\n]{0,2048})"|'([^'\n]{0,2048})'|([^\s"'<>]{1,2048}))''')
_TAG_MAX = 8192

_PAIRS = {("ipcMain", "handle"), ("ipcMain", "on"), ("ipcRenderer", "invoke"), ("ipcRenderer", "send"),
          ("webContents", "send")}
_UNSAFE = {"nodeIntegration": True, "contextIsolation": False, "sandbox": False, "webSecurity": False,
           "allowRunningInsecureContent": True}
_VALUES = {"true": True, "!0": True, "false": False, "!1": False}
_WORD = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")
_NEEDLES = ("ipcMain", "ipcRenderer", "webContents", "contextBridge", "webPreferences", "setAsDefaultProtocolClient",
            "registerSchemesAsPrivileged", "electron-updater", "autoUpdater") + tuple(_UNSAFE)
_BEFORE_PATTERN = frozenset("(,=:[!&|?{;+-*%~^<>")    # behind one of them no division can stand
_CONTROL = ("if", "while", "for", "with")                # a ')' of theirs ends no value
_OPERATORS = ("typeof", "case", "in", "of", "delete", "void", "instanceof", "new", "throw", "else", "do", "yield",
              "await")
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_SCRIPT_TYPES = ("", "module", "text/javascript", "application/javascript", "text/ecmascript",
                 "application/ecmascript", "text/babel")


# ------------------------------------------------------------------------------------------------ the target

def _child(folder, name, want_dir):
    """A folder or file directly in folder whose name is `name` in any letter case, never through a link."""
    for p in itertools.islice(folder.iterdir(), 5000):
        if p.name.lower() == name and not safety.is_link(p) and (p.is_dir() if want_dir else p.is_file()):
            return p
    return None


def _holds_app(folder):
    try:
        found = _child(folder, "resources", True)
        return found is not None and bool(_child(found, "app.asar", False) or _child(found, "app", True))
    except OSError:
        return False


def detect(path):
    """A file named *.asar; or a folder with resources/app.asar or resources/app/ in it, in its Contents folder, or in
    one of its own folders (an install folder, a folder that holds a .app)."""
    if not path.is_dir():
        return path.name.lower().endswith(".asar")
    try:
        inside = [p for p in itertools.islice(path.iterdir(), 5000) if not safety.is_link(p) and p.is_dir()]
    except OSError:
        return False
    return any(_holds_app(p) for p in [path] + inside) or any(_holds_app(p / "Contents") for p in inside)


class _App:
    """One app: its files by their path in it, how each is stored and read, and what limits its reading."""

    def __init__(self, prefix):
        self.prefix = prefix     # of a stored path: "", "resources/app.asar!/", "resources/app/"
        self.stored = {}         # path in the app -> stored path, of the files that can be read
        self.named = {}          # the same of files the archive names whose bytes are not here
        self.members = {}        # path in the app -> the archive entry (asar only)
        self.data = b""
        self.whole = False       # everything it holds was listed, so what is not there is missing
        self.room = 0            # bytes of members that may still be read


def run(target, em, opts):
    lane = _Lane(target, em, opts.get("projectRoot"))
    try:
        if target.kind == "file":
            em.budget.file()  # a folder's archive is counted by target.files()
            lane.archive(".", "", ())
        else:
            rels = []
            try:
                for rel in target.files():
                    rels.append(rel)
            except safety.Stop:  # the file limit: the apps among the files listed so far are read, then the study stops
                lane.folder(rels, False)
                raise
            lane.folder(rels, True)
    finally:
        for name, text in LEFT.items():
            if lane.left[name]:
                em.note(text.format(lane.left[name]))


class _Lane:
    def __init__(self, target, em, root):
        self.target, self.em, self.root = target, em, root
        self.left = dict.fromkeys(LEFT, 0)

    def skip(self, rel, reason, note=None):
        self.em.skip(rel, reason, note or WHY.get(reason))

    def folder(self, rels, whole):
        """Every app of a folder: resources/app.asar and resources/app/ at most two folders down, any letter case."""
        archives, folders, unpacked, deeper = [], {}, {}, 0
        for i, rel in enumerate(rels):
            if not i % 1024:
                self.em.budget.check_time()
            parts = rel.split("/")
            low = [p.lower() for p in parts[:4]]
            at = next((k for k in range(min(3, len(parts) - 1)) if low[k] == "resources"
                       and low[k + 1:k + 2] in (["app.asar"], ["app"], ["app.asar.unpacked"])), None)
            if at is not None and len(parts) == at + 2 and low[at + 1] == "app.asar":
                archives.append(rel)
            elif at is not None and len(parts) > at + 2 and low[at + 1] != "app.asar":
                base = "/".join(parts[:at + 2])
                (folders if low[at + 1] == "app" else unpacked).setdefault(base, []).append(rel)
            elif parts[-1].lower() == "app.asar":
                deeper += 1
        if deeper:
            self.em.note(DEEPER.format(deeper))
        if whole and not archives and not folders:
            self.em.missing("resources/app.asar or resources/app/")
        for rel in archives:
            beside = next((unpacked.pop(b) for b in sorted(unpacked) if b.lower() == rel.lower() + ".unpacked"), ())
            self.archive(rel, rel + "!/", beside)
        for base, files in sorted(folders.items()) + sorted(unpacked.items()):  # no archive stands beside the latter
            app = _App(base + "/")
            app.stored = {rel[len(base) + 1:]: rel for rel in files}
            app.whole = whole and base in folders
            self.app(app)

    def archive(self, rel, prefix, beside):
        """The app of one asar; beside: the files of its .unpacked folder (a folder target only)."""
        app, budget = _App(prefix), self.em.budget
        base = len(rel) + len(".unpacked/")
        listed = {path[base:]: path for path in beside}

        def skip(path, reason, note=None):
            if reason == "limit" or path == "package.json":
                app.whole = False
            self.skip(path, reason, note)

        try:
            data = self.target.read(rel, budget.limits["totalBytes"])
            app.data, app.room, app.whole = data, SHARE * len(data), True
            for entry in asar.iter_files(data, budget, skip):
                path, unpacked = entry[0], entry[3]
                if not unpacked:
                    app.stored[path], app.members[path] = prefix + path, entry
                elif path not in listed:
                    app.named[path] = prefix + path
                    if self.target.kind == "file":
                        self.skip(path, "unsupported", UNPACKED)
                    else:
                        self.skip(path, "error", NOT_THERE)
        except safety.Skip as e:
            app.whole = False
            self.skip(rel, e.reason, e.note)
        except RecursionError:
            app.whole = False
            self.skip(rel, "depth")
        except safety.PARSE_ERRORS:
            app.whole = False
            self.skip(rel, "malformed")
        for path, stored in listed.items():  # ordinary files of the folder, whatever the archive says of them
            app.stored.setdefault(path, stored)
        self.app(app, [(p, path) for path, p in listed.items() if path in app.members])

    # ------------------------------------------------------------------------------------------------ one app

    def app(self, app, twice=()):
        """Read the files of one app; twice: (stored path, path in the app) of files read a second time. A script that
        uses ipcRenderer waits until the others have named the preload scripts."""
        if "package.json" in app.stored:
            self.file(app, "package.json", _package)
        elif app.whole and "package.json" not in app.named:
            self.em.missing(app.prefix + "package.json")
        preloads, waiting = set(), []
        try:
            self.files(app, preloads, waiting)
        finally:
            if waiting:
                self.em.note(STOPPED, force=True)
        for stored, path in sorted(twice):  # a file that is in the archive and in the folder beside it
            if path.lower().endswith(SCRIPTS + PAGES):
                self.file(app, path, _page if path.lower().endswith(PAGES) else _script, preloads, None, stored)

    def files(self, app, preloads, waiting):
        budget = self.em.budget
        own = [p for p in app.stored if not _dependency(p)]
        for paths in (own, [p for p in app.stored if _dependency(p)]):
            for path in sorted(paths):
                if path in app.members:
                    budget.file()
                else:
                    budget.check_time()
                low = path.lower()
                if low.endswith(PAGES):
                    self.file(app, path, _page, preloads)
                elif low.endswith(SCRIPTS):
                    self.file(app, path, _script, preloads, waiting if paths is own else None)
            while waiting:
                path, data = waiting[0]
                if data is None:
                    data = asar.read_file(app.data, app.members[path], budget.limits["textBytes"])
                self.text(app, path, app.stored[path], data, _script, preloads, None)
                del waiting[0]
        for _ in app.named:
            budget.file()

    def file(self, app, path, scan, preloads=(), waiting=None, stored=None):
        entry = None if stored else app.members.get(path)
        stored = stored or app.stored[path]
        cap = self.em.budget.limits["textBytes"]
        self.em.budget.check_time()
        try:
            if entry is None:
                data = self.target.read(stored, cap)
            else:
                if min(entry[1], cap) > app.room:
                    raise safety.Skip("limit", SHARED)
                data = asar.read_file(app.data, entry, cap)
                app.room -= len(data)
                self.em.budget.scanned()
        except safety.Skip as e:
            self.skip(stored, e.reason, e.note)
            return
        self.text(app, path, stored, data, scan, preloads, waiting)

    def text(self, app, path, stored, data, scan, preloads, waiting):
        try:
            text, replaced = safety.decode_text(data)
        except safety.Skip as e:
            self.skip(stored, e.reason, e.note)
            return
        f = _File(self, app, path, stored, data, text, replaced)
        if waiting is not None and b"ipcRenderer" in data:
            f.secrets()
            if "webPreferences" in text:
                before = dict(self.left)
                f.read_code(text, [(0, len(text))])
                preloads.update(p for p, _, _, _ in f.preloads())
                self.left.update(before)  # what it leaves out is counted when the file is scanned
            waiting.append((path, None if path in app.members else data))  # a member's bytes are held already
            return
        done = False
        try:
            scan(f, preloads)
            done = True
        except RecursionError:
            self.skip(stored, "depth")
            done = True
        except safety.PARSE_ERRORS:
            self.skip(stored, "malformed")
            done = True
        finally:  # a Stop goes on to the engine; the note says what it cost
            if not done:
                self.em.note(STOPPED, force=True)


def _dependency(path):
    return path.startswith("node_modules/") or "/node_modules/" in path


# ------------------------------------------------------------------------------------------------ one file

class _File:
    """One decoded file: the facts found in it, the spans their excerpts may show, and how they are emitted."""

    def __init__(self, lane, app, path, stored, data, text, replaced):
        self.lane, self.em, self.app = lane, lane.em, app
        self.path, self.stored, self.data, self.text, self.replaced = path, stored, data, text, replaced
        self.digest = lane.target.digest_of(stored, data)
        self.found, self.keep, self.hide = {}, [], []
        self.code = None         # the _Code of its JavaScript
        self.work = 0            # characters of object literals that may still be read
        self._spans = self._ends = None

    # ---- what may be stored

    def secret(self, start, end):
        """True when [start, end) of the text touches a credential-like string of the whole text."""
        if self._spans is None:
            self._spans = safety.Prepared(self.text).secret_spans()
            self._ends = [e for _, e, _ in self._spans]
        k = bisect.bisect_right(self._ends, start)
        return k < len(self._spans) and self._spans[k][0] < end

    def local(self, value):
        """True for a value that is a path on a computer: a drive, a file: URL, a backslash, or a folder of this one."""
        if "\\" in value or value[:5].lower() == "file:" or (value[1:2] in (":", "|") and value[2:3] == "/"
                                                              and value[:1].isalpha()):
            return True
        return "/" in value and evidence.machine_path(self.lane.root, value, folders=self.lane.target.folders)

    def leave(self, why, count=1):
        self.lane.left[why] += count

    def name(self, value, start, end, quote=""):
        """The name written at [start, end) as it may be stored, or None (counted): not one that touches a secret, is
        a path on a computer, is built by code, holds an e-mail address, or can not be a name."""
        if self.secret(start, end):
            self.leave("secret")
            return None
        if quote == "`":
            for m in _INTERPOLATION.finditer(value):
                if not _dotted(m.group(1)):
                    self.hide.append((start + 1 + m.start(1), start + 1 + m.end(1)))
            value = _INTERPOLATION.sub(lambda m: "{" + _last_name(m.group(1)) + "}", value)
        if len(value) <= 4096 and self.local(value):
            self.leave("local")
            return None
        if not value.strip() or len(value) > NAME_MAX or "${" in value or value != safety.one_line(value) \
                or any(c in "<>\"'`" for c in value) or jsscan.hide_emails(value) != value:
            self.leave("built")
            return None
        return value

    # ---- facts

    def add(self, kind, key, claim, offset, data, spans, limitations=()):
        """One record per kind, key and data: the first place. spans: the callee, and each literal exactly."""
        same = (kind, key, json.dumps(data, sort_keys=True))
        if same in self.found:
            return
        if safety.scrub(key)[1]:  # two halves of one, joined by the key
            self.leave("secret")
            return
        self.em.budget.check_time()
        self.found[same] = (claim, offset, data, limitations)
        self.keep += spans

    def flush(self, html=False):
        """Register the copy that holds the matched expressions, then emit the records in text order."""
        self.em.budget.check_time()
        self.em.text(self.stored, jsscan.excerpt_copy(self.text, self.keep, hide=self.hide, html=html))
        line, at, size = 1, 0, 3 if self.data.startswith(b"\xef\xbb\xbf") else 0
        placed = set()
        for (kind, key, _), (claim, offset, data, limitations) in sorted(self.found.items(), key=lambda x: x[1][1]):
            self.em.budget.check_time()
            if self.code is not None and UNSURE not in limitations and self.code.unsure(offset):
                limitations = (*limitations, UNSURE)
            line += self.text.count("\n", at, offset)
            size += len(self.text[at:offset].encode("utf-8"))
            at = offset
            where = None
            if (kind, key, line) in placed:  # another fact with this key on this line: the byte offset tells them apart
                if self.replaced:
                    self.leave("place")
                    continue
                where = size
            placed.add((kind, key, line))
            self.emit(kind, key, claim, data, limitations, line=line, col=offset, offset=where)

    def emit(self, kind, key, claim, data, limitations=(), **place):
        partial = self.replaced or CUT_OBJECT in limitations or UNSURE in limitations
        self.em.emit(kind, key, claim, path=self.stored, digest=self.digest, data=data,
                     limitations=tuple(limitations) + ((safety.UTF8_NOTE,) if self.replaced else ()),
                     coverage="partial" if partial else "complete", **place)

    def secrets(self, *more):
        """One secret.embedded record per pattern (6.2), stored before anything else of the file is scanned. The count
        is that of the file's text, or that of `more` (the same text without its escapes) when it shows more."""
        found, decoded = safety.scrub(self.text)[1], []
        for text in more:
            decoded += safety.scrub(text)[1]
        for name in sorted(set(found) | set(decoded)):
            self.emit("secret.embedded", f"{name}@{self.stored}",
                      f"A credential-like string ({name}) is embedded in {self.stored}.",
                      {"count": max(found.count(name), decoded.count(name))})

    def matches(self, rx, text=None):
        for i, (g, m) in enumerate(safety.finditer(rx, self.text if text is None else text)):
            if not i % 512:
                self.em.budget.check_time()
            yield g, m

    def read_code(self, text, parts):
        """The _Code of text, read once."""
        if self.code is None:
            self.code = _Code(text, parts, self.em.budget.check_time)
        return self.code

    def dead(self, offset):
        """A match at offset stands in a comment or a string: no fact, and counted when that is not certain."""
        if self.code.unsure(offset):
            self.leave("unsure")

    def calls(self, rx):
        """The matches of rx whose first character is code and does not go on a longer word."""
        text, mask = self.code.text, self.code.mask
        for g, m in self.matches(rx, text):
            if g and text[g - 1] in _WORD:
                continue
            if mask[g]:
                self.dead(g)
                continue
            yield g, m

    def is_key(self, start, size):
        """True when the word at start is the whole name of a member: a quoted one from quote to quote, and '{' or ','
        (or the beginning of the script) before it."""
        text, mask, quote = self.code.text, self.code.mask, self.code.text[start + size]
        if quote in ("\"", "'"):
            at = start - 1
            whole = at >= 0 and mask[at] == _OPEN and text[at] == quote
        else:
            at = start
            whole = not mask[at]
        if not whole:
            if mask[start]:
                self.dead(start)
            return False
        k, first = self.code.back(at), self.code.part(at)[0]
        return k < first or text[k] in "{,"

    # ---- the files a file names

    def resolve(self, bases, value):
        """(stored path, is it in the app) of a file named by value, tried below each folder of bases, then with .js
        and as a folder's index.js, as Node does; None when it lies outside the app."""
        first = None
        for base in bases:
            path = _join(base, value)
            if path is None:
                continue
            first = first or path
            for name in (path, path + ".js", path + ".cjs", path + ".mjs", path + "/index.js"):
                for known in (self.app.stored, self.app.named):
                    if name in known:
                        return known[name], True
        return None if first is None else (self.app.prefix + first, False)

    def process(self, role, stored, there, claim, offset, spans):
        if not there and (jsscan.hide_emails(stored) != stored or stored != safety.one_line(stored)):
            self.leave("built")
            return
        self.add("desktop.process", f"{role}:{stored}", claim.format(stored), offset, {}, spans,
                 () if there else (NOT_IN_APP,))

    def preloads(self):
        """(stored path, is it in the app, offset, spans) of every preload script named in a webPreferences object."""
        text, out, end = self.code.text, [], 0
        self.work = 4 * len(text) + 4096
        for g, m in self.matches(_PREFERENCES, text):
            start = g + len(m.group(0))
            if start < end or not self.is_key(g, len("webPreferences")):
                continue
            members, stop, closed = self.object(start)
            if closed:
                end = stop
            else:
                self.leave("cut")
            for name, ks, ke, vs, ve in members:
                if name == "preload":
                    out += self.preload(text, ks, ke, vs, min(ve, vs + 2048))
        return out

    def preload(self, text, ks, ke, vs, ve):
        found = [(vs + m.start(), vs + m.end(), next(x for x in m.groups() if x is not None))
                 for m in _LITERAL.finditer(text[vs:ve])
                 if self.code.mask[vs + m.start()] == _OPEN and not text[max(0, vs + m.start() - 12):vs + m.start()].rstrip("( ").endswith(("require", "["))]
        if not found:
            return []
        if any(self.secret(s, e) for s, e, _ in found):
            self.leave("secret")
            return []
        raw = text[vs:ve]
        here = self.stored_folder()
        plain = []
        for _, _, value in found:  # `${__dirname}/preload.js`: the folder of this file
            if value.startswith("${__dirname}"):
                value = value[len("${__dirname}"):]
            elif "${" in value:
                self.leave("built")
                return []
            plain.append(value)
        alone = raw.strip() == text[found[0][0]:found[0][1]] and "${" not in raw
        if any(self.local(v) for v in plain) or (alone and plain[0].startswith("/")):
            self.leave("local")
            return []
        spans = [(ks, ke)] + [(s, e) for s, e, _ in found]
        whole = self.resolve((here, ""), "/".join(plain))
        if whole is not None and whole[1]:
            return [whole + (ks, spans)]
        chosen = "?" in raw or "||" in raw
        if chosen:
            each = [(self.resolve((here, ""), v), s, e) for v, (s, e, _) in zip(plain, found)]
            each = [place + (ks, [(ks, ke), (s, e)]) for place, s, e in each if place is not None and place[1]]
            if each:
                return each
        if whole is None or chosen or not plain[-1].strip("./"):
            self.leave("built")
            return []
        return [whole + (ks, spans)]

    def stored_folder(self):
        """The folder of this file in the app."""
        return self.path.rpartition("/")[0]

    # ---- object literals

    def object(self, start):
        """(members, end, closed) of the object literal whose '{' stands before start. A member is (name or None, name
        start, name end, value start, value end); None for a spread or a computed name."""
        text, blank = self.code.text, self.code.blank
        stop = min(self.code.part(start)[1], start + OBJECT_MAX, start + max(0, self.work))
        members, i, closed = [], start, False
        while True:
            i = blank(i, stop)
            if i >= stop:
                break
            c = text[i]
            if c == "}":
                i, closed = i + 1, True
                break
            if c == ",":
                i += 1
                continue
            self.em.budget.check_time()
            name, s, e = _member_name(self.code, i, stop)
            end, ok = self.value_end(max(e, i), stop)
            v = blank(e, end)
            members.append((name, s, e, v + 1 if text[v:v + 1] == ":" else v, end))
            i = end
            if not ok:
                break
        self.work -= i - start
        return members, i, closed

    def value_end(self, i, stop):
        """(where the value that goes on at i ends, True): the ',' or '}' of code outside its own brackets; (stop or
        the place, False) when the text does not fit together."""
        text, mask, stack, steps = self.code.text, self.code.mask, [], 0
        while i < stop:
            steps += 1
            if not steps % 1024:
                self.em.budget.check_time()
            m = _JUMP.search(text, i, stop)
            if m is None:
                return stop, False
            i, c = m.start(), m.group()
            if mask[i]:
                i = mask.find(0, i, stop)
                if i < 0:
                    return stop, False
            elif c in "([{":
                stack.append({"(": ")", "[": "]", "{": "}"}[c])
                i += 1
            elif not stack:
                return i, c in ",}"
            elif c != ",":
                if stack.pop() != c:
                    return i, False
                i += 1
            else:
                i += 1
        return stop, False


def _dotted(expression):
    parts = expression.strip().replace("?.", ".").split(".")
    return all(p.isidentifier() for p in parts)


def _last_name(expression):
    return expression.strip().rsplit(".", 1)[-1] if _dotted(expression) else "param"


def _join(base, value):
    """value read as a path below the folder base, '.' and '..' resolved; None when it leaves the app or is empty."""
    out = [p for p in base.split("/") if p]
    for part in value.split("/"):
        if part == "..":
            if not out:
                return None
            out.pop()
        elif part not in ("", "."):
            out.append(part)
    return "/".join(out) or None


# ------------------------------------------------------------------------------------------------ what is code

_COMMENT, _INSIDE, _OPEN = 1, 2, 3


class _Code:
    """What of a JavaScript text is code: one linear pass that marks comments, strings, templates (but not the code of
    their ${...}) and regular expressions. mask holds one number per character: 0 for code, _COMMENT, _INSIDE, and
    _OPEN for the quote a string or template begins with.

    parts: the (start, end) of each script in text; each is read by itself. A '/' divides or begins a regular
    expression. What stands before it tells which, but not for certain behind the ')' of an if, a while or a for, a '}',
    '++', '--' or an operator word; then, when the line has a '/' that could end the expression, everything behind that
    place is unsure. So is what follows a string without an end."""

    def __init__(self, text, parts, tick):
        self.text, self.tick, self.mask = text, tick, bytearray(len(text))
        self.starts, self.ends = [s for s, _ in parts], [e for _, e in parts]
        self.doubts = [None] * len(parts)
        self.steps = 0
        for k in range(len(parts)):
            self.work = 4 * (self.ends[k] - self.starts[k]) + 4096  # characters that may be looked at in vain
            self.read(k)

    def part(self, i):
        """(start, end) of the script that i lies in."""
        k = max(0, bisect.bisect_right(self.starts, i) - 1)
        return self.starts[k], self.ends[k]

    def unsure(self, i):
        doubt = self.doubts[max(0, bisect.bisect_right(self.starts, i) - 1)]
        return doubt is not None and i >= doubt

    def blank(self, i, stop):
        """The first place from i that is neither white space nor inside a comment."""
        text, mask = self.text, self.mask
        while i < stop and (mask[i] == _COMMENT or text[i].isspace()):
            i += 1
        return i

    def back(self, i):
        """The last place before i that is neither white space nor inside a comment; before the script when none is."""
        text, mask, first, i = self.text, self.mask, self.part(i)[0], i - 1
        while i >= first and (mask[i] == _COMMENT or text[i].isspace()):
            i -= 1
        return i

    # ---- the pass

    def mark(self, start, end, value):
        self.mask[start:end] = bytes((value,)) * (end - start)
        return end

    def check(self):
        self.steps += 1
        if not self.steps % 1024:
            self.tick()

    def read(self, k):
        text, i, stop = self.text, self.starts[k], self.ends[k]
        self.k, stack, closed = k, [], ""  # the open brackets; what the last ')' closed
        if text.startswith("#!", i, stop):
            i = self.line(i, stop)
        while True:
            self.check()
            m = _TOKEN.search(text, i, stop)
            if m is None:
                return
            i, c = m.start(), m.group()
            if c in "\"'":
                i = self.string(i, stop)
            elif c == "`":
                i = self.template(i, i + 1, stop, stack)
            elif c == "/":
                i = self.slash(i, stop, closed)
            elif c == "<!--":
                i = self.line(i, stop)
            elif c == "(":
                stack.append("if" if self.word(i) in _CONTROL else "(")
                i += 1
            elif c == ")":
                closed = stack.pop() if stack and stack[-1] in ("(", "if") else ""
                i += 1
            elif c == "{":
                stack.append("{")
                i += 1
            else:
                while stack and stack[-1] in ("(", "if"):
                    stack.pop()
                i += 1
                if stack and stack.pop() == "${":
                    i = self.template(i, i, stop, stack)

    def doubt(self, i):
        if self.doubts[self.k] is None:
            self.doubts[self.k] = i

    def line(self, i, stop):
        """A comment to the end of its line."""
        m = _EOL.search(self.text, i, stop)
        return self.mark(i, m.start() if m else stop, _COMMENT)

    def string(self, i, stop):
        end = _string_end(self.text, i, stop)
        if end - i < 2 or self.text[end - 1] != self.text[i]:
            self.doubt(i)
        self.mark(i, end, _INSIDE)
        self.mask[i] = _OPEN
        return end

    def template(self, start, i, stop, stack):
        """The text of a template that begins at start (its quote, or behind the '}' of a ${...}): to the closing
        quote, or into the next ${...}."""
        text, end, opens = self.text, None, i > start
        while end is None:
            self.check()
            m = _TEMPLATE.search(text, i, stop)
            if m is None:
                self.doubt(start)
                end = i = stop
            elif m.group() == "`":
                end = i = m.end()
            elif m.group() == "\\":
                i = min(m.end() + 1, stop)
            elif text.startswith("{", m.end(), stop):
                stack.append("${")
                end, i = m.end(), m.end() + 1
            else:
                i = m.end()
        self.mark(start, end, _INSIDE)
        if opens:
            self.mask[start] = _OPEN
        return i

    def slash(self, i, stop, closed):
        """Behind what begins with the '/' at i: a comment, a regular expression, or a division sign."""
        text = self.text
        if text.startswith("//", i, stop):
            return self.line(i, stop)
        if text.startswith("/*", i, stop):
            end = text.find("*/", i + 2, stop)
            if end < 0:
                self.doubt(i)
            return self.mark(i, stop if end < 0 else end + 2, _COMMENT)
        pattern, sure = self.meaning(i, closed)
        if sure and not pattern:
            return i + 1
        end = self.pattern(i, stop)
        if end is None:  # no regular expression can stand here
            return i + 1
        if not sure:
            self.doubt(i)
        return self.mark(i, end, _INSIDE) if pattern else i + 1

    def meaning(self, i, closed):
        """(does the '/' at i begin a regular expression, is that certain), by what stands before it."""
        text, k = self.text, self.back(i)
        if k < self.starts[self.k]:
            return True, True
        c = text[k]
        if self.mask[k]:  # a string, a template or a regular expression: a value
            return False, True
        if c == ")":
            return closed == "if", closed == "("
        if c == "}" or (c == "<" and k == i - 1) or (c in "+-" and k and text[k - 1] == c):
            return False, False
        if c in _BEFORE_PATTERN:
            return True, True
        word = self.word(i)
        return word == "return" or word in _OPERATORS, word not in _OPERATORS

    def word(self, i):
        """The word before i, when it is short and not the name of a member (x.return)."""
        text, end = self.text, self.back(i) + 1
        k, first = end, max(self.starts[self.k], end - 12)
        while k > first and text[k - 1] in _WORD:
            k -= 1
        if k > self.starts[self.k] and (text[k - 1] in _WORD or (text[k - 1] == "." and text[k - 2:k - 1] != ".")):
            return ""
        return text[k:end]

    def pattern(self, i, stop):
        """The end of the regular expression that would begin at i, or None when its line has no end for it."""
        text, k, bracket = self.text, i + 1, False
        last = min(stop, i + max(0, self.work))
        while True:
            self.check()
            m = _PATTERN.search(text, k, last)
            if m is None or m.group() in "\n\r\u2028\u2029":
                break
            k, c = m.end(), m.group()
            if c == "\\":
                k += 1
            elif c == "[":
                bracket = True
            elif c == "]":
                bracket = False
            elif not bracket:
                return min(k, last)
        if m is None and last < stop:  # too much was looked at in vain already
            self.doubt(i)
        self.work -= (last if m is None else k) - i
        return None


def _string_end(text, i, stop):
    """Behind the quoted string that begins at i: its closing quote, or the end of its line."""
    quote, i = text[i], i + 1
    while True:
        m = _QUOTED.search(text, i, stop)
        if m is None:
            return stop
        i = m.end()
        if m.group() == "\\":
            i += 2 if text.startswith("\r\n", i) else 1
        elif m.group() in (quote, "\n", "\r"):
            return min(i, stop)


def _word_end(text, i, stop):
    while i < stop and (text[i] in _WORD or (text[i] > "\x7f" and text[i].isalnum())):
        i += 1
    return i


def _member_name(code, i, stop):
    """(name, start, end) of the member that begins at i, past async, get, set and '*'; name None for a spread, a
    computed name, one with an escape (a backslash) or anything else."""
    text = code.text
    while i < stop:
        if text[i] in "\"'":
            end = _string_end(text, i, stop)
            value = text[i + 1:end - 1]
            return (None if "\\" in value or text[end - 1] != text[i] or end - 1 == i else value), i, end
        if text[i] == "*":
            i = code.blank(i + 1, stop)
            continue
        end = _word_end(text, i, stop)
        if end == i:
            break
        after = code.blank(end, stop)
        if text[i:end] in ("async", "get", "set") and after < stop and (
                text[after] in "\"'*[" or _word_end(text, after, after + 1) > after):
            i = after
            continue
        return (None if text.startswith("\\", end) else text[i:end]), i, end
    return None, i, i


# ------------------------------------------------------------------------------------------------ package.json

def _no_number(text):
    return 0  # no field that is read is one; a long one is slow to convert, or refused


def _package(f, preloads):
    """desktop.package, the main process and the updater dependency of the app's package.json."""
    doc = decoded = None
    try:
        doc = json.loads(f.text, parse_int=_no_number, parse_float=_no_number)
        decoded = json.dumps(doc, ensure_ascii=False)
    finally:  # whatever the file is, its secrets are stored
        f.secrets(*([] if decoded is None else [decoded]))
    if not isinstance(doc, dict):
        raise ValueError("package.json is not an object")
    held = [t[s:e] for t in (f.text, decoded) for s, e, _ in safety.Prepared(t).secret_spans()]

    def clean(value, most=NAME_MAX):
        """value when it may be stored as a name; else None, counted."""
        if safety.scrub(value)[1] or any(json.dumps(value, ensure_ascii=False) in t for t in held):
            f.leave("secret")
        elif len(value) <= 4096 and (f.local(value) or value.startswith("/")):
            f.leave("local")
        elif not value.strip() or len(value) > most or value != safety.one_line(value) \
                or jsscan.hide_emails(value) != value:
            f.leave("built")
        else:
            return value
        return None

    def text(key):
        value = doc.get(key)
        return clean(safety.clean_text(value)) if isinstance(value, str) and value else None

    name, version, main = text("name"), text("version"), text("main")
    listed = doc.get("dependencies")
    names, size, over = [], 0, 0
    for i, dependency in enumerate(sorted(listed) if isinstance(listed, dict) else ()):
        if not i % 256:
            f.em.budget.check_time()
        size += len(json.dumps(dependency)) + 1
        if size > DEPENDENCIES_BYTES:
            over += 1
            continue
        dependency = clean(safety.clean_text(dependency))
        if dependency is not None:
            names.append(dependency)
    limits = () if version else (NO_VERSION,)
    if over:
        f.leave("names", over)
        limits += (f"{over} more dependency names not kept",)
    if name:
        key = f"{name}@{version}" if version else name
        f.em.emit("desktop.package", key, f"The app is {key}.", path=f.stored, digest=f.digest,
                  data={"main": main, "dependencies": names},
                  limitations=limits + ((safety.UTF8_NOTE,) if f.replaced else ()),
                  coverage="partial" if f.replaced or over else "complete")
    else:
        f.em.note("package.json gives no usable name; its package record was not stored")
    if main:
        place = f.resolve(("",), main)
        if place is None:
            f.leave("built")
        elif safety.scrub(place[0])[1]:
            f.leave("secret")
        else:
            f.emit("desktop.process", f"main:{place[0]}", f"The main process runs {place[0]}.", {},
                   () if place[1] else (NOT_IN_APP,), excerpt=main)
    if isinstance(listed, dict) and "electron-updater" in listed:
        f.emit("desktop.updater", "electron-updater", "The app updates itself with electron-updater.", {},
               excerpt="electron-updater")


# ------------------------------------------------------------------------------------------------ JavaScript

def _literal(m, first=1):
    """(value, quote, start and end of the quoted literal within the match) of the _LIT groups from `first`."""
    for i, quote in enumerate("\"'`"):
        value = m.group(first + i)
        if value is not None:
            return value, quote, m.start(first + i) - 1 - m.start(), m.end(first + i) + 1 - m.start()
    raise ValueError("no literal")


def _script(f, preloads):
    f.secrets()
    _facts(f, f.text, [(0, len(f.text))], preloads)
    f.flush()
    f.leave("route", jsscan.analyze(f.text, f.stored, f.digest, f.em, replaced=f.replaced))


def _facts(f, text, parts, preloads):
    """The desktop facts of JavaScript text: a file's whole text, or the same length with everything that is not a
    script (parts: where each script stands) blank. Adds to preloads the preload scripts the text names."""
    if not any(word in text for word in _NEEDLES):
        return
    code = f.read_code(text, parts)

    def whole(end, closing):
        """True when what ends at end is the whole argument or value: only ',' or the closing bracket follows."""
        after = code.blank(end, len(text))
        if text[after:after + 1] in (",", closing):
            return True
        f.leave("built")  # "user:" + id, "app:".concat(id), "a" || b
        return False

    def call(rx, first=1, wanted=lambda m: True):
        """(match start, match, callee span, literal span, what name() takes) of every wanted call whose first argument
        is a literal and nothing more."""
        for g, m in f.calls(rx):
            value, quote, s, e = _literal(m, first)
            if value and wanted(m) and whole(g + e, ")"):
                s, e = g + s, g + e
                yield g, m, [(g, s), (s, e)], (value, s, e, quote)

    for stored, there, offset, spans in f.preloads():
        preloads.add(stored)
        f.process("preload", stored, there, "A window preloads {}.", offset, spans)
    bridge = False
    f.work = 4 * len(text) + 4096
    end = 0
    for g, m, spans, world in call(_EXPOSE):
        bridge = True
        world = f.name(*world) if g >= end else None
        if world is None:
            continue
        start = code.blank(spans[1][1], len(text))
        start = code.blank(start + 1, len(text)) if text[start:start + 1] == "," else start
        if text[start:start + 1] != "{":
            f.leave("object")
            continue
        members, stop, closed = f.object(start + 1)
        if closed:
            end = stop
            if not whole(stop, ")"):
                continue
        else:
            f.leave("cut")
        limits = (() if closed else (CUT_OBJECT,)) + ((UNSURE,) if code.unsure(stop) else ())
        for name, s, e, _, _ in members:
            if name is None:
                f.leave("built")
                continue
            name = f.name(name, s, e)
            if name is not None:
                f.add("desktop.exposed-api", f"{world}.{name}", f"The pages can use {world}.{name}.", s, {},
                      spans + [(s, e)], limitations=limits)
    side = "preload" if bridge or f.stored in preloads else "renderer"
    for g, m, spans, channel in call(_IPC, 3, lambda m: m.groups()[:2] in _PAIRS):
        who, style = m.group(1), m.group(2)
        channel = f.name(*channel)
        if channel is None:
            continue
        where = side if who == "ipcRenderer" else "main"
        f.add("desktop.ipc", channel, f"The {where} side uses the channel {channel} ({style}).", g,
              {"side": where, "style": style}, spans)
    for g, m in f.matches(_SETTING, text):
        name, value, stop = m.group(1), m.group(2), g + len(m.group(0))
        if _VALUES[value] != _UNSAFE[name] or not f.is_key(g, len(name)):
            continue
        after = code.blank(stop, len(text))
        if text[after:after + 1] not in ("", ",", "}"):
            continue
        f.add("desktop.setting", name, f"A window sets {name} to {value}.", g, {"value": value}, [(g, stop)])
    for g, m, spans, scheme in call(_CLIENT):
        _scheme(f, f.name(*scheme), g, spans)
    end = 0
    for g, m in f.calls(_PRIVILEGED):
        start = g + len(m.group(0))
        if start <= end:
            continue
        end = _list_end(f, text, start)
        limits = (UNSURE,) if code.unsure(end) else ()
        for s, n in safety.finditer(_SCHEME, text[start:end]):
            value, quote, a, b = _literal(n)
            if value and f.is_key(start + s, len("scheme")) and whole(start + s + b, "}"):
                a, b = start + s + a, start + s + b
                _scheme(f, f.name(value, a, b, quote), start + s, [(g, start), (start + s, a), (a, b)], limits)
    for g, m in f.calls(_UPDATER):
        f.add("desktop.updater", "electron-updater", "The app updates itself with electron-updater.", g, {},
              [(g, g + len(m.group(0)))])
    for g, m in f.calls(_FEED):
        f.add("desktop.updater", "autoUpdater", "The app sets the address autoUpdater asks for updates.", g, {},
              [(g, g + len(m.group(0)))])


def _list_end(f, text, start):
    """The end of the list that begins before start (at most 64 KiB; the rest of a longer one is not read)."""
    i, stop = start, min(f.code.part(start)[1], start + 65536)
    while i < stop:
        i, _ = f.value_end(i, stop)
        if text[i:i + 1] != ",":
            break
        i += 1
    if text[i:i + 1] != "]":
        f.leave("cut")
    return max(i, start)


def _scheme(f, scheme, offset, spans, limits=()):
    if scheme is None:
        return
    if len(scheme) > 64 or not scheme[0].isalpha() or any(c not in _SCHEME_CHARS for c in scheme):
        f.leave("built")
        return
    f.add("desktop.protocol", scheme, f"The app registers the URL scheme {scheme}.", offset, {}, spans, limits)


# ------------------------------------------------------------------------------------------------ pages

def _page(f, preloads):
    """The page itself, the scripts it loads, and its inline scripts, read like any JavaScript."""
    f.secrets()
    if safety.scrub(f.stored)[1]:
        f.leave("secret")
    else:
        f.emit("desktop.process", f"renderer:{f.stored}", f"The app has the page {f.stored}.", {})
    jsscan.framework_markers(f.text, f.stored, f.digest, f.em, source="html", replaced=f.replaced)
    text, code, pos, inline = f.text, [], 0, []
    end = 0
    for g, m in f.matches(_SCRIPT_OPEN):
        if g < end:
            continue
        if m.group(0) == "<!--":  # as a browser reads it: "<!-->" and "<!--->" are whole ones
            end = text.find("-->", g + 2)
            if end < 0:
                break
            continue
        close = text.find(">", g)
        if close < 0:
            break
        found = _SCRIPT_CLOSE.search(text, close + 1)
        end = found.start() if found else len(text)
        tag = text[g:min(close + 1, g + _TAG_MAX)]
        _loads(f, tag, g)
        kind = _SCRIPT_TYPE.search(tag)
        if "__NEXT_DATA__" in tag or (kind and kind.group(1).lower() not in _SCRIPT_TYPES):
            continue
        code += [_spaces(text[pos:close + 1]), text[close + 1:end]]
        pos = end
        inline.append((close + 1, end))
    if inline:
        _facts(f, "".join(code) + _spaces(text[pos:]), inline, preloads)
    f.flush(html=True)
    for start, end in inline:
        f.em.budget.check_time()
        if text[start:end].strip():
            f.leave("route", jsscan.analyze(text[start:end], f.stored, f.digest, f.em, embedded=True,
                                            replaced=f.replaced, source="html", markers=False))


def _spaces(text):
    return "\n".join(" " * len(piece) for piece in text.split("\n"))


def _loads(f, tag, offset):
    """The script a <script src> names, when it is a file of the app."""
    for m in _SCRIPT_SRC.finditer(tag):
        if tag[m.start() - 1:m.start()].isspace() or tag[m.start() - 1:m.start()] in ("\"", "'", "/"):
            break
    else:
        return
    k = next(i for i in (1, 2, 3) if m.group(i) is not None)
    value, s, e = m.group(k), offset + m.start(k), offset + m.end(k)
    path = value.split("#", 1)[0].split("?", 1)[0]
    if f.secret(s, e):
        f.leave("secret")
        return
    if not path or path.startswith("//") or (":" in path and not f.local(path)):
        return  # another place, not a file of the app
    if f.local(path):
        f.leave("local")
        return
    here = f.stored_folder()
    place = f.resolve(("", here) if path.startswith("/") else (here,), path)
    if place is None:
        f.leave("built")
        return
    f.process("renderer", place[0], place[1], "A page loads the script {}.", offset,
              [(offset, offset + len("<script")), (offset + m.start(), s), (s, s + len(path))])
