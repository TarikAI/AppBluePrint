"""study.desktop: the desktop lane (contract 6.6): an Electron app.asar, or the folder of an installed Electron app.

The archive is read in memory through study.asar, nothing is extracted, run, loaded or fetched. Of an app the lane reads
its package.json, its JavaScript (.js, .mjs, .cjs) and its pages (.html, .htm); every other file is only counted. The
app's own files come before node_modules, so a limit costs the dependencies first.

A script is not parsed. One linear pass (_Code) tells code from comments, strings, templates and regular expressions,
and only a match in code is a fact; where a '/' can be read in two ways the facts behind it are partial. Of a page only
the scripts a browser runs are read (_scripts). A name counts when its literal is the whole argument or value; one that
code builds is left out and counted. What the scan can not see is named in one study note (SCAN).

Every excerpt holds matched expressions only (jsscan.excerpt_copy). A name that touches a credential-like string of the
whole text, may hold a credential itself (_unfit), or is a path on a computer is dropped, counted and told in one study
note per reason; what an excerpt hides is in no key, claim or data.

Imports evidence (machine_path) and study.asar, study.jsscan and study.safety.
"""
import bisect
import html
import itertools
import json
import re
import unicodedata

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
STRAY_SCRIPT = "the page also names a script by a path that leads out of the app; it was left out"
ODD_PAGE = "the page could not be followed to its end; more scripts are possible, and one here may not run"
ODD_BASE = "the page sets a base address (<base href>) that could not be followed; the scripts behind it were left out"
STRAY_MAIN = "main names a file by a path that leads out of the app; it was left out"
DEPENDENCY = "this belongs to a dependency of the app (node_modules), not to the app itself"
SIDE_NAMED = "the side is told by a webPreferences object that names this file as preload script"
SIDE_BRIDGE = "the side is told by the call of contextBridge.exposeInMainWorld in this file"
SIDE_GUESS = "the side is a guess: no page is known to load this file"
SCAN = ("Scripts are read as text. Not seen: a call through another name or written ipcMain[\"handle\"], a comment "
        "before the first argument or within a setting, a name with a backslash, a preload script that is not written "
        "as a literal, a main that is not text.")
MORE = "the file has more facts of this kind than are kept for one file; the rest were not stored"
CUT_OBJECT = "the object could not be read to its end; more names are possible"
UNSURE = "a '/' or a quote before this place can be read in two ways; what is code and what is text may be wrong here"
NO_VERSION = "package.json gives no version"
LONG_VERSION = "the version is too long to stand in the key"
WHY = {"too-large": "a script, page or package.json over 5 MiB was not read",
       "binary": "a script, page or package.json is not text and was not read",
       "malformed": "a package.json or an archive could not be parsed",
       "depth": "a package.json or an archive header is nested deeper than the parser allows"}
LEFT = {  # what was left out: the study note, with its count
    "secret": "{} names that hold a credential-like string were not recorded",
    "local": "{} names that are a path on a computer were not recorded",
    "url": "{} files named by a web address are no files of the app and were not recorded",
    "built": "{} names that code builds or that can not be a name were not recorded",
    "long": "{} names were not recorded because their key would be longer than 200 characters",
    "object": "{} exposeInMainWorld calls pass no object written in the call; its names were not read",
    "cut": "{} objects could not be read to their end",
    "unsure": "{} facts that stand in what may be a comment or a string were not recorded",
    "names": "{} dependency names were not kept (the record would be too large)",
    "more": "{} places with facts were not kept: of one file at most 10,000 facts of a kind are",
    "place": "{} records share their place with another one and were not stored",
    "route": "{} path literals that name a file on a computer were not recorded as routes",
}

NAME_MAX = 200           # characters of a channel, an API name, a package name, and of a key (the engine cuts there)
DEPENDENCIES_BYTES = 3000    # of the names in one record (a record holds 4,096 bytes of data)
OBJECT_MAX = 1024 * 1024     # characters of one object literal
FACTS_MAX = 10_000       # facts of one kind that are kept of one file
SHARE = 4                # members may share bytes; reading more than this many archives' worth stops

_LIT = r'''(?:"([^"\\\n]{0,2048})"|'([^'\\\n]{0,2048})'|`([^`\\\n]{0,2048})`)'''
_IPC = re.compile(r"(ipcMain|ipcRenderer|webContents)\s{0,32}\??\.\s{0,32}(handle|on|invoke|send)\s{0,8}\(\s{0,64}"
                  + _LIT)
_EXPOSE = re.compile(r"contextBridge\s{0,32}\??\.\s{0,32}exposeInMainWorld\s{0,8}\(\s{0,64}" + _LIT)
_SETTING = re.compile(r'''(nodeIntegration|contextIsolation|sandbox|webSecurity|allowRunningInsecureContent)["']?'''
                      r"\s{0,16}:\s{0,16}(true|false|!0|!1)")
_BRIDGE = re.compile(r"contextBridge\s{0,32}\??\.\s{0,32}exposeInMainWorld\s{0,8}\(")
_CLIENT = re.compile(r"setAsDefaultProtocolClient\s{0,8}\(\s{0,64}" + _LIT)
_PRIVILEGED = re.compile(r"registerSchemesAsPrivileged\s{0,8}\(\s{0,64}\[")
_SCHEME = re.compile(r'''scheme["']?\s{0,16}:\s{0,16}''' + _LIT)
_UPDATER = re.compile(r'''(?:from|require\s{0,8}\(|import\s{0,8}\(?)\s{0,64}'''
                      r'''["'`]electron-updater(?:/[^"'`\\\n]{0,200})?["'`]''')
_FEED = re.compile(r"autoUpdater\s{0,32}\??\.\s{0,32}setFeedURL\s{0,8}\(")
_PREFERENCES = re.compile(r'''webPreferences["']?\s{0,16}:\s{0,16}\{''')
_LITERAL = re.compile(_LIT)
_INTERPOLATION = re.compile(r"\$\{([^{}]{0,200})\}")
_TOKEN = re.compile(r'''["'`/(){}]|<!--|-->''')     # what tells code from comments, strings, templates and patterns
_EOL = re.compile(r"[\n\r\u2028\u2029]")
_TEMPLATE = re.compile(r"[`\\$]")
_PATTERN = re.compile(r"[\\\n\r\u2028\u2029/\[\]]")  # what matters inside a regular expression
_QUOTED = re.compile(r'''["'\\\n\r]''')
_JUMP = re.compile(r"[(){}\[\],]")                # ... while a value of an object is skipped
_CHOICE = re.compile(r"\|\||[?:(){}\[\]]")          # what matters while a value is split at ?: and ||
_TAG = re.compile(r"<(?:!--|[!?]|/?[A-Za-z][^\s/>]{0,64})")
_COMMENT_END = re.compile(r"--!?>")
_TEXT_END = re.compile(r"(?i)</(script|style|textarea|title|noscript|xmp|iframe|noembed|noframes)(?=[\s/>])")
_SCRIPT_OPEN = re.compile(r"(?i)<script(?=[\s/>])")
_NAME_END = re.compile(r"[\s/>=]")                 # what ends the name of an attribute ...
_VALUE_END = re.compile(r"[\s>]")                  # ... and its value without quotes
UPDATERS = {"electron-updater": "The app updates itself with electron-updater.",
            "autoUpdater": "The app sets the address autoUpdater asks for updates."}
_TEXT_ONLY = ("script", "style", "textarea", "title", "noscript", "xmp", "iframe", "noembed", "noframes")
_ASKED = ("src", "type", "language", "nomodule", "id", "href")    # the attributes of a <script> or <base> that matter
_BLANK = "".join(map(chr, range(33)))    # what a browser cuts off an address ...
_BREAKS = dict.fromkeys(map(ord, "\t\n\r"))  # ... and leaves out inside it
_VALUE_MAX = 2048        # characters of the value of preload, and of src
_BRANCHES = 32           # steps while it is split
_ENDINGS = ("", ".js", ".json", ".node")            # what Node tries behind a name
_PATH_MODULES = tuple(f"require({q}{name}{q})" for q in "\"'" for name in ("path", "node:path"))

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
_STATEMENTS = ("return", "default", "break", "continue", "debugger")  # no division stands behind one of them ...
_OPERATORS = ("typeof", "case", "in", "of", "delete", "void", "instanceof", "new", "throw", "else", "do", "yield",
              "await", "extends")                        # ... nor behind one of these; some can be names, too
_KEYWORDS = frozenset(_CONTROL + _STATEMENTS + _OPERATORS)
_HEX = frozenset("0123456789abcdefABCDEF")
_SIGNS = frozenset("@%=?#;:,&")    # a name without any of them holds no credential jsscan.mask knows
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_SCRIPT_TYPES = frozenset(f"{top}/{x}{sub}" for top in ("text", "application") for x in ("", "x-")
                          for sub in ("javascript", "ecmascript")) \
    | {"text/jscript", "text/livescript"} | {f"text/javascript1.{n}" for n in range(6)}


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
        self.loaded = set()      # stored paths of the scripts its pages load
        self.mains = {}          # folder -> the main of its package.json, or ""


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
        if lane.scanned:
            em.note(SCAN)
        for name, text in LEFT.items():
            if lane.left[name]:
                em.note(text.format(lane.left[name]))


class _Lane:
    def __init__(self, target, em, root):
        self.target, self.em, self.root = target, em, root
        self.left = dict.fromkeys(LEFT, 0)
        self.scanned = False     # a script, a page or a package.json was read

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

    def read(self, app, path, stored=None):
        """The bytes of a file of the app; Skip when they can not be read. stored: the file beside an archive."""
        entry, cap = None if stored else app.members.get(path), self.em.budget.limits["textBytes"]
        self.em.budget.check_time()
        if entry is None:
            return self.target.read(stored or app.stored[path], cap)
        if min(entry[1], cap) > app.room:
            raise safety.Skip("limit", SHARED)
        data = asar.read_file(app.data, entry, cap)
        app.room -= len(data)
        return data

    def main_of(self, app, folder):
        """The main its package.json gives to a folder of the app, or "" when it gives none that can be read."""
        if folder not in app.mains:
            app.mains[folder] = ""
            path = folder + "/package.json"
            if path in app.stored:
                try:
                    doc = json.loads(safety.decode_text(self.read(app, path))[0], parse_int=_no_number,
                                     parse_float=_no_number)
                    main = doc.get("main") if isinstance(doc, dict) else None
                    app.mains[folder] = main.replace("\\", "/")[:1024] if isinstance(main, str) else ""
                except (safety.Skip, RecursionError) + safety.PARSE_ERRORS:
                    pass  # the file is not one the lane reports on; index.js is what is left
        return app.mains[folder]

    def file(self, app, path, scan, preloads=(), waiting=None, stored=None):
        try:
            data = self.read(app, path, stored)
            stored = stored or app.stored[path]
            if path in app.members and stored == app.stored[path]:
                self.em.budget.scanned()
        except safety.Skip as e:
            self.skip(stored or app.stored[path], e.reason, e.note)
            return
        self.text(app, path, stored, data, scan, preloads, waiting)

    def text(self, app, path, stored, data, scan, preloads, waiting):
        try:
            text, replaced = safety.decode_text(data)
        except safety.Skip as e:
            self.skip(stored, e.reason, e.note)
            return
        self.scanned = True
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
        self.facts = {}          # kind -> {parts: (offset, spans, limitations)}; _record() makes the texts of parts
        self.over = set()        # the kinds that have more facts than are kept
        self.html = path.lower().endswith(PAGES)
        self.odd = False         # a page whose tags could not be followed
        self.base = None         # what the <base href> of a page says: see _base()
        self.code = None         # the _Code of its JavaScript
        self.work = 0            # characters of object literals that may still be read
        self.steps = 0           # characters of the values of preload that may still be looked at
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
        """True for a value that is a path on a computer, as it stands or once it is decoded: a drive, a file: URL, a
        backslash, or a folder of this one."""
        for v in _readings(value):
            if v is None or "\\" in v or v[:5].lower() == "file:" or (v[1:2] in (":", "|") and v[2:3] == "/"
                                                                      and v[:1].isalpha()):
                return True
            if "/" in v and evidence.machine_path(self.lane.root, v, folders=self.lane.target.folders):
                return True
        return False

    def strays(self, path, based=False):
        """True when path, the final text that names a file, is no path inside the app: local(), or in any reading of
        it absolute or on a drive. based: it is read below a known folder, where a '/' before it means nothing."""
        for v in _readings(path):
            if v is None or self.local(v):
                return True
            while v.startswith("./"):
                v = v[2:]
            parts = v.split("/")
            if (v.startswith("/") and not based) or v.lstrip("/")[:5].lower() == "file:" \
                    or any(p[1:2] in (":", "|") and p[0].isalpha() and (len(p) == 2 or p is parts[0]) for p in parts):
                return True
        return False

    def leave(self, why, count=1):
        self.lane.left[why] += count

    def name(self, value, start, end, quote=""):
        """The name written at [start, end) as it may be stored, or None (counted): not one that touches a secret, is
        a path on a computer, is built by code, holds an e-mail address, or can not be a name."""
        if self.secret(start, end):
            self.leave("secret")
            return None
        if quote == "`":
            value = _INTERPOLATION.sub(lambda m: "{" + (_names(m.group(1)) or ["param"])[-1] + "}", value)
        if len(value) <= 4096 and self.local(value):
            self.leave("local")
            return None
        if not value.strip() or len(value) > NAME_MAX or "${" in value or value != safety.one_line(value) \
                or any(c in "<>\"'`" for c in value):
            self.leave("built")
            return None
        why = _unfit(value)
        if why:
            self.leave(why)
            return None
        return value

    # ---- facts

    def more(self, kind, count):
        """count places with facts of this kind are not kept."""
        if count:
            self.over.add(kind)
            self.em.coverage["truncated"] = True
            self.leave("more", count)

    def full(self, kind, count=1):
        """True when no more facts of this kind are kept (a cap on what is held); then count places are counted."""
        if len(self.facts.get(kind, ())) < FACTS_MAX:
            return False
        self.more(kind, count)
        return True

    def add(self, kind, parts, offset, spans, limitations=()):
        """One fact per kind and parts (what _record() makes the record of): the first place. spans: the callee, and
        each literal exactly."""
        kept = self.facts.setdefault(kind, {})
        if parts in kept or self.full(kind):
            return
        if kind in ("desktop.exposed-api", "desktop.process") and len(parts[0]) + 1 + len(parts[1]) > NAME_MAX:
            self.leave("long")  # the engine would cut the key, and two names could become one record
            return
        self.em.budget.check_time()
        kept[parts] = (offset, spans, limitations)

    def chosen(self):
        """[offset, kind, parts, spans, limitations] of the facts that may be stored, in text order."""
        out, seen = [], set()
        for kind, kept in self.facts.items():
            for parts, (offset, spans, limitations) in kept.items():
                self.em.budget.check_time()
                key, _, data = _record(kind, parts)
                same = (kind, key, *data.values())
                if same in seen:  # a.b + c and a + b.c
                    continue
                if safety.scrub(key)[1] or (kind == "desktop.exposed-api" and _unfit(key)):
                    self.leave("secret")  # two halves of one, joined by the key
                    continue
                seen.add(same)
                if self.code is not None and UNSURE not in limitations and self.code.unsure(offset):
                    limitations = (*limitations, UNSURE)
                out.append((offset, kind, parts, spans, limitations + ((MORE,) if kind in self.over else ())))
        self.facts = {}
        return sorted(out, key=lambda x: x[0])

    def flush(self):
        """Register the copy that holds the matched expressions, then emit the records in text order. A name the copy
        hides, for what it is or for what stands before it, is in no record."""
        self.em.budget.check_time()
        found = self.chosen()
        keep = [span for _, _, _, spans, _ in found for span in spans]
        hidden = {}  # the code of ${...} that is more than a dotted name
        for s, e in keep:
            if self.text[s] == "`":
                hidden.update((s + m.start(1), s + m.end(1)) for m in _INTERPOLATION.finditer(self.text[s:e])
                              if not _names(m.group(1)))
        copy = jsscan.excerpt_copy(self.text, keep, hide=hidden.items(), html=self.html)
        self.em.text(self.stored, copy)
        line, at, size = 1, 0, 3 if self.data.startswith(b"\xef\xbb\xbf") else 0
        placed = set()
        for offset, kind, parts, spans, limitations in found:
            self.em.budget.check_time()
            if not all(self.shown(copy, s, e, hidden) for s, e in spans[1:]):
                self.leave("secret")
                continue
            key, claim, data = _record(kind, parts)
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

    def shown(self, copy, s, e, hidden):
        """True when copy shows [s, e) of the text whole, but for the code of a ${...} that is hidden."""
        if copy[s:e] == self.text[s:e]:
            return True
        while s < e:
            if s in hidden:
                s = hidden[s]
            elif copy[s] != self.text[s]:
                return False
            else:
                s += 1
        return True

    def emit(self, kind, key, claim, data, limitations=(), **place):
        if _dependency(self.path) or (kind == "desktop.process" and _dependency(key.partition(":")[2])):
            limitations = (*limitations, DEPENDENCY)
        if self.odd:
            limitations = (*limitations, ODD_PAGE)
        partial = self.replaced or not {CUT_OBJECT, UNSURE, MORE, STRAY_SCRIPT, ODD_PAGE,
                                        ODD_BASE}.isdisjoint(limitations)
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

    def read_code(self, text, parts, modules=()):
        """The _Code of text, read once."""
        if self.code is None:
            self.code = _Code(text, parts, self.em.budget.check_time, modules)
        return self.code

    def dead(self, offset):
        """A match at offset stands in a comment or a string: no fact, and counted when that is not certain."""
        if self.code.unsure(offset):
            self.leave("unsure")

    def calls(self, rx, count=True):
        """The matches of rx whose first character is code and does not go on a longer word."""
        text, mask = self.code.text, self.code.mask
        for g, m in self.matches(rx, text):
            if g and text[g - 1] in _WORD:
                continue
            if not mask[g]:
                yield g, m
            elif count:
                self.dead(g)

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

    def resolve(self, bases, value, exact=False):
        """(stored path, is it in the app) of a file named by value, tried below each folder of bases; None when it
        lies outside the app or names no file. exact: only as written (a script of a page); else as Node reads a name:
        the file, with .js, .json or .node, then the folder: the main of its package.json (one level), its index.js."""
        first = None
        for base in bases:
            path = _join(base, value)
            if path is None:
                continue
            first = first or path
            found = self.known(path, ("",) if exact else _ENDINGS)
            if found is None and not exact:
                main = self.lane.main_of(self.app, path) if path else ""
                inner = _join(path, main) if main else None
                found = (inner and (self.known(inner, _ENDINGS) or self.known(inner + "/index.js"))) \
                    or self.known(path + "/index.js" if path else "index.js")
            if found:
                return found, True
        return (self.app.prefix + first, False) if first and value.strip("./") else None

    def known(self, path, endings=("",)):
        """The stored path of the first of path + ending that is a file of the app, or None."""
        for ending in endings if path else ():
            found = self.app.stored.get(path + ending) or self.app.named.get(path + ending)
            if found:
                return found
        return None

    def process(self, role, stored, there, offset, spans):
        if self.full("desktop.process"):
            return
        why = "built" if not there and stored != safety.one_line(stored) else _unfit(stored)
        if why:
            self.leave(why)
            return
        self.add("desktop.process", (role, stored), offset, spans, () if there else (NOT_IN_APP,))

    def preloads(self):
        """(stored path, is it in the app, offset, spans) of every preload script named in a webPreferences object."""
        text, end = self.code.text, 0
        self.work = 4 * len(text) + 4096
        self.steps = len(text) + 65536  # any one value whole, and about each character once
        for g, m in self.matches(_PREFERENCES, text):
            start = g + len(m.group(0))
            if start < end or not self.is_key(g, len("webPreferences")):
                continue
            members, more, stop, closed = self.object(start, "preload")
            self.more("desktop.process", more)
            if closed:
                end = stop
            else:
                self.leave("cut")
            for _, ks, ke, vs, ve in members:
                yield from self.preload(ks, ke, vs, ve)

    def preload(self, ks, ke, vs, ve):
        """(stored path, is it in the app, offset, spans) of each file the value of preload at [vs, ve) names."""
        for s, e in self.branches(vs, ve):
            found = self.names(s, e)
            if isinstance(found, str):
                self.leave(found)
                continue
            bases, value, spans, sure = found
            place = self.resolve(bases, value)
            if place is None or not (sure or place[1]):
                self.leave("built")
                continue
            yield place + (ks, [(ks, ke)] + spans)

    def branches(self, s, e):
        """The values a choice (?: and ||) can give, each as (start, end); one of too many characters or steps is left
        out."""
        text, todo, steps = self.code.text, [(s, e)], 0
        if e - s > _VALUE_MAX:
            self.leave("built")
            return
        while todo:
            steps += 1
            if steps > _BRANCHES or self.steps < 0:
                self.leave("built", len(todo))
                return
            s, e = todo.pop()
            self.em.budget.check_time()
            self.steps -= e - s
            s, e = self.code.blank(s, e), self.code.back(e) + 1
            marks, groups = self.split(s, e)
            choice = next((k for k, (_, c) in enumerate(marks) if c == "?"), None)
            if choice is not None:
                colon, open_ = None, 0
                for at, c in marks[choice:]:
                    open_ += {"?": 1, ":": -1}.get(c, 0)
                    if not open_:
                        colon = at
                        break
                if colon is not None:
                    todo += [(colon + 1, e), (marks[choice][0] + 1, colon)]
                    continue
            elif marks and marks[0][1] == "||":
                ends = [at for at, _ in marks] + [e]
                todo += reversed(list(zip([s] + [at + 2 for at in ends[:-1]], ends)))
                continue
            elif len(groups) == 1 and groups[0] == (s, e - 1) and text[s] == "(":
                todo.append((s + 1, e - 1))
                continue
            yield s, e

    def split(self, s, e):
        """(the '?', ':' and '||' outside every bracket as (place, sign), the outermost brackets as (open, close))."""
        text, mask, marks, groups, depth, skip = self.code.text, self.code.mask, [], [], 0, -1
        for m in _CHOICE.finditer(text, s, e):
            i, c = m.start(), m.group()
            if mask[i] or i < skip:
                continue
            if c in "([{":
                if not depth:
                    groups.append((i, None))
                depth += 1
            elif c in ")]}":
                depth -= 1
                if not depth:
                    groups[-1] = (groups[-1][0], i)
                if depth < 0:
                    break  # it does not fit together
            elif c == "?" and (text.startswith("?", i + 1)
                               or (text.startswith(".", i + 1) and not text[i + 2:i + 3].isdigit())):
                skip = i + 2  # a ?? b, a?.b
            elif not depth:
                marks.append((i, c))
        return marks, groups

    def literal(self, s, e):
        """The text of the literal that is all of [s, e), or None; one of a template with code in it as written."""
        m = _LITERAL.fullmatch(self.code.text, s, e) if s < e and self.code.mask[s] == _OPEN else None
        return None if m is None else next(x for x in m.groups() if x is not None)

    def names(self, s, e):
        """(folders it can lie below, path, literal spans, may it be said to be missing) of the file [s, e) names: one
        literal, __dirname + "/x", `${__dirname}/x`, or one join() or resolve() of literals behind an optional
        __dirname or app.getAppPath(); else why it is left out."""
        text, code, here = self.code.text, self.code, self.stored_folder()
        value = self.literal(s, e)
        if value is not None:
            if not value.startswith("${__dirname}/"):
                return self.checked((here, ""), [(value, s, e)], 1)
            return self.checked((here,), [(value[len("${__dirname}"):], s, e)])
        if text.startswith("__dirname", s, e):
            plus = code.blank(s + len("__dirname"), e)
            i = code.blank(plus + 1, e)
            value = self.literal(i, e) if text[plus:plus + 1] == "+" else None
            return self.checked((here,), [(value, i, e)]) if value and value.startswith("/") else "built"
        _, groups = self.split(s, e)
        if not groups or groups[-1][1] != e - 1 or text[groups[-1][0]] != "(":
            return "built"
        i, name = groups[-1][0] + 1, _joins(text[s:groups[-1][0]])
        bases, values = (here, ""), []
        while name and i < e - 1:
            end, _ = self.value_end(i, e - 1)
            a, b = code.blank(i, end), code.back(end) + 1
            value = self.literal(a, b)
            if a >= end == e - 1:  # a comma behind the last one
                break
            if value is not None:
                values.append((value, a, b))
            elif values or len(bases) == 1:
                return "built"
            elif text[a:b] == "__dirname":
                bases = (here,)
            elif _names(text[a:b].removesuffix("()"))[-2:] == ["app", "getAppPath"] and text[a:b].endswith("()"):
                bases = ("",)
            else:
                return "built"
            i = end + 1
        if not values:
            return "built"
        free = len(values) if name == "resolve" else len(bases) - 1
        return self.checked(bases, values, free,
                            len(values) > 1 or len(bases) == 1)  # x.join("-") may be anything

    def checked(self, bases, values, free=0, sure=True):
        """What names() gives for these literals (value, start, end). free: how many of them, from the first, are
        absolute when they begin with '/'."""
        if any(self.secret(s, e) for _, s, e in values):
            return "secret"
        if any(self.local(v) for v, _, _ in values):
            return "local"
        if any(_url(v) for v, _, _ in values):
            return "url"
        why = next(filter(None, (_unfit(v.replace("${__dirname}", "")) for v, _, _ in values)), None)
        if why:
            return why
        if any(v.startswith("/") for v, _, _ in values[:free]):
            return "local"
        if any("${" in v for v, _, _ in values):
            return "built"
        joined = "/".join(v for v, _, _ in values)
        if _url(joined):
            return "url"
        if self.strays(joined, len(bases) == 1):
            return "local"
        return _unfit(joined) or (bases, joined, [(s, e) for _, s, e in values], sure)

    def stored_folder(self):
        """The folder of this file in the app."""
        return self.path.rpartition("/")[0]

    # ---- object literals

    def object(self, start, only=None):
        """(members, how many more there are, end, closed) of the object literal whose '{' stands before start. A
        member is (name or None, name start, name end, value start, value end); None for a spread or a computed name.
        only: the one name that is asked for."""
        text, blank = self.code.text, self.code.blank
        stop = min(self.code.part(start)[1], start + OBJECT_MAX, start + max(0, self.work))
        members, more, i, closed = [], 0, start, False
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
            if only is None or name == only:
                v = blank(e, end)
                if len(members) < FACTS_MAX:
                    members.append((name, s, e, v + 1 if text[v:v + 1] == ":" else v, end))
                else:
                    more += 1
            i = end
            if not ok:
                break
        self.work -= i - start
        return members, more, i, closed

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


def _record(kind, parts):
    """(key, claim, data) of a fact."""
    first, *more = parts
    if kind == "desktop.exposed-api":
        key = f"{first}.{more[0]}"
        return key, f"The pages can use {key}.", {}
    if kind == "desktop.process":
        return f"{first}:{more[0]}", {"preload": "A window preloads {}.",
                                      "renderer": "A page loads the script {}."}[first].format(more[0]), {}
    if kind == "desktop.ipc":
        return first, f"The {more[0]} side uses the channel {first} ({more[1]}).", {"side": more[0], "style": more[1]}
    if kind == "desktop.setting":
        return first, f"A window sets {first} to {more[0]}.", {"value": more[0]}
    if kind == "desktop.protocol":
        return first, f"The app registers the URL scheme {first}.", {}
    return first, UPDATERS[first], {}


def _url(value):
    return "://" in value


def _unfit(value):
    """Why value, a name as it stands in quotes in a text, may not be stored, or None: "built" for one with an e-mail
    address or a character nobody sees (U+202E), "secret" for one that may hold a credential: what jsscan hides in an
    excerpt, "text:text@", an '=' behind a '?', "name=value". All of it is asked of each of its _readings(), too: with
    its %XX, its HTML entities and both decoded. One that can not be read to its end may hold anything."""
    if value.isascii() and _SIGNS.isdisjoint(value):
        return None
    for value in _readings(value):
        if value is None:
            return "secret"
        if not value.isascii() and any(unicodedata.category(c) == "Cf" for c in value):
            return "built"
        if jsscan.hide_emails(value) != value:
            return "built"
        quoted = f'"{value}"'
        colon, at = value.find(":", 1), value.rfind("@")
        if jsscan.excerpt_copy(quoted, [(0, len(quoted))]) != quoted or (colon > 0 and at > colon + 1) \
                or "=" in value.partition("?")[2]:
            return "secret"
        for i, c in enumerate(value):
            if c == "=" and i and not value[i - 1].isspace() and value[i - 1] not in "=!<>" \
                    and value[i + 1:i + 2].strip("=>"):
                return "secret"
    return None


def _names(expression):
    """The names of a dotted expression (a.b, a?.b), or [] when it is anything else."""
    names = [p.strip() for p in expression.replace("?.", ".").split(".")]
    return names if all(n.isidentifier() for n in names) else []


def _joins(callee):
    """"join" or "resolve" when callee is that function of the path module as code writes it: join, path.join,
    require("path").join, (0, path.join); else ""."""
    callee = callee.strip()
    if callee.startswith("(") and callee.endswith(")"):
        zero, _, callee = callee[1:-1].partition(",")
        if zero.strip() != "0":
            return ""
    head, _, last = callee.rpartition(".")
    known = "".join(head.split()) in _PATH_MODULES and last.strip() or (_names(callee) or [""])[-1]
    return known if known in ("join", "resolve") else ""


def _readings(value):
    """value, and each text it becomes when its %XX and its HTML entities are decoded in turn, up to three times each,
    beginning with either; None behind them when that still changes it."""
    yield value
    seen = {value}
    for steps in ((html.unescape, _decoded), (_decoded, html.unescape)):
        text = value
        for i in range(4):
            before = text
            for step in steps:
                text = step(text) if "%" in text or "&" in text else text
                if text not in seen:
                    if i == 3:
                        yield None
                        return
                    seen.add(text)
                    yield text
            if text == before:
                break


def _decoded(value):
    """value with every %XX decoded once, as a browser does with the address of a file."""
    head, *rest = value.split("%")
    out = head.encode("utf-8", "replace")
    for piece in rest:
        code = piece[:2]
        if len(code) == 2 and all(c in "0123456789abcdefABCDEF" for c in code):
            out += bytes((int(code, 16),)) + piece[2:].encode("utf-8", "replace")
        else:
            out += b"%" + piece.encode("utf-8", "replace")
    return out.decode("utf-8", "replace")


def _join(base, value):
    """value read as a path below the folder base, '.' and '..' resolved ("" is the app's own folder); None when it
    leaves the app."""
    out = [p for p in base.split("/") if p]
    for part in value.split("/"):
        if part == "..":
            if not out:
                return None
            out.pop()
        elif part not in ("", "."):
            out.append(part)
    return "/".join(out)


# ------------------------------------------------------------------------------------------------ what is code

_COMMENT, _INSIDE, _OPEN = 1, 2, 3


class _Code:
    """What of a JavaScript text is code: one linear pass that marks comments, strings, templates (but not the code of
    their ${...}) and regular expressions. mask holds one number per character: 0 for code, _COMMENT, _INSIDE, and
    _OPEN for the quote a string or template begins with.

    parts: the (start, end) of each script in text; each is read by itself. A '/' divides or begins a regular
    expression. What stands before it tells which, but not for certain behind the ')' of an if, a while or a for, a '}',
    '++', '--' or an operator word, or in a later line than the word or string before it; then, when the line has a '/'
    that could end the expression, everything behind that place is unsure. So is what follows a string without an end.
    modules: the numbers of the parts that are modules, where '<!--' and '-->' begin no comment."""

    def __init__(self, text, parts, tick, modules=()):
        self.text, self.tick, self.mask, self.modules = text, tick, bytearray(len(text)), modules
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
        """True for a place of a script (its end too) behind its first '/' or quote that can be read in two ways."""
        k = max(0, bisect.bisect_right(self.starts, i) - 1)
        return self.doubts[k] is not None and self.doubts[k] <= i <= self.ends[k]

    def blank(self, i, stop):
        """The first place from i that is neither white space nor inside a comment."""
        text, mask = self.text, self.mask
        while i < stop and (mask[i] == _COMMENT or text[i].isspace()):
            i += 1
        return i

    def back(self, i):
        """The last place before i that is neither white space nor inside a comment; before the script when none is."""
        text, mask, first, i = self.text, self.mask, self.part(i)[0], i - 1
        while i >= first and (mask[i] == _COMMENT or text[i].isspace() or text[i] == "\ufeff"):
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
            elif c == "<!--" or c == "-->":
                i = self.line(i, stop) if k not in self.modules and (c == "<!--" or self.first(i)) else m.end()
            elif c == "(":
                control = text[i - 1:i] not in _BEFORE_PATTERN and self.controls(i)  # no word ends in a sign
                stack.append("if" if control else "(")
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

    def controls(self, i):
        """True when the '(' at i belongs to an if, a while, a for, a for await or a with."""
        word = self.word(i)
        return word in _CONTROL or (word == "await" and self.word(self.back(i) + 1 - len(word)) == "for")

    def first(self, i):
        """True when only white space and comments stand before i in its line (or none is seen in 256 characters: then
        it is unsure)."""
        start = max(self.starts[self.k], i - 256)
        for k in range(i - 1, start - 1, -1):
            if self.text[k] in "\n\r\u2028\u2029" and self.mask[k] in (0, _COMMENT):
                return True
            if self.mask[k] != _COMMENT and not self.text[k].isspace():
                return False
        if start > self.starts[self.k]:
            self.doubt(i)
            return False
        return True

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
        if self.mask[k]:  # a string, a template or a regular expression: a value, or the end of an import
            return False, not (c in "\"'" and self.breaks(k, i))
        if c == ")":
            return closed == "if", closed == "("
        if c == "}" or (c == "<" and k == i - 1) or (c in "+-" and k and text[k - 1] == c):
            return False, False
        if c in _BEFORE_PATTERN or c == "/" or text.endswith("...", self.starts[self.k], k + 1):  # "/": it divides
            return True, True
        word = self.word(i)
        if word in _STATEMENTS:
            return True, True
        return word in _OPERATORS, word not in _OPERATORS and not (c not in ").]" and self.breaks(k, i))

    def breaks(self, k, i):
        """True when a line ends between k and i: without a semicolon a statement may end there, too (let q)."""
        return _EOL.search(self.text, k + 1, i) is not None

    def word(self, i):
        """The word before i, when it is one of the KEYWORDS and a word of its own: not the end of a longer name
        (\u00e9return), not a private one (#return), and not a member (x.return), whatever stands behind the dot."""
        text, end = self.text, self.back(i) + 1
        k, first = end, max(self.starts[self.k], end - 12)
        while k > first and text[k - 1] in _WORD:
            k -= 1
        word = text[k:end]
        if word not in _KEYWORDS or text[k - 1:k] == "#" or self.name_start(k) < k:
            return ""
        dot = self.back(k)
        if dot < self.starts[self.k] or text[dot] != "." or self.mask[dot] \
                or text.endswith("...", self.starts[self.k], dot + 1):
            return word
        number = text[self.name_start(dot):dot]  # the dot of "1." belongs to the number; that of 010. and .5. does not
        digits, before = number.replace("_", ""), dot - len(number)
        if not (digits.isascii() and digits.isdigit()) or text[before - 1:before] in (".", "#") \
                or (len(digits) > 1 and digits[0] == "0" and not set(digits) & {"8", "9"}):
            return ""
        return word

    def name_start(self, i):
        """Where the name or number that ends at i begins (i when none does): _WORD, every other sign that is no ASCII
        and no white space, and an escape in braces, \\u{61}."""
        text, first = self.text, self.starts[self.k]
        while i > first:
            self.check()
            c = text[i - 1]
            if c in _WORD or (c > "\x7f" and not c.isspace() and c != "\ufeff"):
                i -= 1
                continue
            k = i - 1
            while c == "}" and k > first and text[k - 1] in _HEX:
                k -= 1
            if c != "}" or not text.endswith("\\u{", first, k):
                break
            i = k - 3
        return i

    def pattern(self, i, stop):
        """The end of the regular expression that would begin at i, or None when its line has no end for it."""
        text, k, bracket = self.text, i + 1, False
        last = min(stop, i + max(0, self.work))
        while True:
            self.check()
            m = _PATTERN.search(text, k, last)
            if m is None:
                break
            if m.group() in "\n\r\u2028\u2029":
                k = m.start()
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

    def address(value):
        """True, and counted, for a main that is a web address."""
        if _url(value) and not f.local(value):
            f.leave("url")
            return True
        return False

    def clean(value, most=NAME_MAX):
        """value when it may be stored as a name; else None, counted."""
        if safety.scrub(value)[1] or any(json.dumps(value, ensure_ascii=False) in t for t in held):
            f.leave("secret")
        elif len(value) <= 4096 and (f.local(value) or value.startswith("/")):
            f.leave("local")
        elif not value.strip() or len(value) > most or value != safety.one_line(value):
            f.leave("built")
        elif _unfit(value):
            f.leave(_unfit(value))
        else:
            return value
        return None

    def text(value):
        return clean(safety.clean_text(value)) if isinstance(value, str) and value else None

    raw = doc.get("main") if isinstance(doc.get("main"), str) else ""
    name, version = text(doc.get("name")), text(doc.get("version"))
    main = None if address(raw) else text(raw.replace("\\", "/"))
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
    place = None
    if raw and main is None and f.strays(raw):
        limits += (STRAY_MAIN,)
    elif main:
        strays = f.strays(main)
        place = None if strays else f.resolve(("",), main)
        if place is None:
            f.leave("local" if strays else "built")
            main, limits = None, limits + (STRAY_MAIN,)
    # with the '@' of the key a name with a ':' reads like user:password@host
    if name and version and any(":" in v[1:-1] for v in _readings(name) if v):
        f.leave("secret")
        name = None
    if name and version and len(name) + 1 + len(version) > NAME_MAX:
        f.leave("long")
        version, limits = None, (LONG_VERSION,) + limits
    if over:
        f.leave("names", over)
        limits += (f"{over} more dependency names not kept",)
    if name:
        key = f"{name}@{version}" if version else name
        f.em.emit("desktop.package", key, f"The app is {key}.", path=f.stored, digest=f.digest,
                  data={"main": main, "dependencies": names},
                  limitations=limits + ((safety.UTF8_NOTE,) if f.replaced else ()),
                  coverage="partial" if f.replaced or over or STRAY_MAIN in limits else "complete")
    else:
        f.em.note("package.json gives no usable name; its package record was not stored")
    if place:
        if safety.scrub(place[0])[1]:
            f.leave("secret")
        elif _unfit(place[0]):
            f.leave(_unfit(place[0]))
        elif len("main:") + len(place[0]) > NAME_MAX:
            f.leave("long")
        else:
            f.emit("desktop.process", f"main:{place[0]}", f"The main process runs {place[0]}.", {},
                   () if place[1] else (NOT_IN_APP,), excerpt=safety.clean_text(raw))
    if isinstance(listed, dict) and "electron-updater" in listed:
        f.emit("desktop.updater", "electron-updater", UPDATERS["electron-updater"], {},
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
    _facts(f, f.text, [(0, len(f.text))], preloads, (0,) if f.path.lower().endswith(".mjs") else ())
    f.flush()
    f.leave("route", jsscan.analyze(f.text, f.stored, f.digest, f.em, replaced=f.replaced))


def _facts(f, text, parts, preloads, modules=()):
    """The desktop facts of JavaScript text: a file's whole text, or the same length with everything that is not a
    script (parts: where each script stands; modules: which of them are modules) blank. Adds to preloads the preload
    scripts the text names."""
    if not any(word in text for word in _NEEDLES):
        return
    code = f.read_code(text, parts, modules)

    def whole(end, closing):
        """True when what ends at end is the whole argument or value: only ',' or the closing bracket follows."""
        after = code.blank(end, code.part(end - 1)[1])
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
        if there:
            preloads.add(stored)
        f.process("preload", stored, there, offset, spans)
    f.work = 4 * len(text) + 4096
    end = 0
    for g, m, spans, world in call(_EXPOSE):
        world = f.name(*world) if g >= end else None
        if world is None:
            continue
        start = code.blank(spans[1][1], len(text))
        start = code.blank(start + 1, len(text)) if text[start:start + 1] == "," else start
        if text[start:start + 1] != "{":
            f.leave("object")
            continue
        members, more, stop, closed = f.object(start + 1)
        if closed:
            end = stop
            if not whole(stop, ")"):
                continue
        else:
            f.leave("cut")
        limits = (() if closed else (CUT_OBJECT,)) + ((UNSURE,) if code.unsure(stop) else ())
        for i, (name, s, e, _, _) in enumerate(members):
            if (world, name) not in f.facts.get("desktop.exposed-api", ()) \
                    and f.full("desktop.exposed-api", len(members) - i + more):
                more = 0
                break
            if name is None:
                f.leave("built")
                continue
            name = f.name(name, s, e)
            if name is not None:
                f.add("desktop.exposed-api", (world, name), s, spans + [(s, e)], limits)
        f.more("desktop.exposed-api", more)
    if f.stored in preloads:
        side, how = "preload", (SIDE_NAMED,)
    elif any(True for _ in f.calls(_BRIDGE, count=False)):
        side, how = "preload", (SIDE_BRIDGE,)
    else:
        side, how = "renderer", () if f.html or f.stored in f.app.loaded else (SIDE_GUESS,)
    for g, m, spans, channel in call(_IPC, 3, lambda m: m.groups()[:2] in _PAIRS):
        where, style = side if m.group(1) == "ipcRenderer" else "main", m.group(2)
        if (channel[0], where, style) in f.facts.get("desktop.ipc", ()) or f.full("desktop.ipc"):
            continue
        channel = f.name(*channel)
        if channel is not None:
            f.add("desktop.ipc", (channel, where, style), g, spans, () if where == "main" else how)
    for g, m in f.matches(_SETTING, text):
        name, value, stop = m.group(1), m.group(2), g + len(m.group(0))
        if _VALUES[value] != _UNSAFE[name] or not f.is_key(g, len(name)):
            continue
        after = code.blank(stop, len(text))
        if text[after:after + 1] not in ("", ",", "}"):
            continue
        f.add("desktop.setting", (name, value), g, [(g, stop)])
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
        end = g + m.group(0).index("electron-updater") + len("electron-updater")  # not the path behind it
        f.add("desktop.updater", ("electron-updater",), g, [(g, end + (text[end] in "\"'`"))])
    for g, m in f.calls(_FEED):
        f.add("desktop.updater", ("autoUpdater",), g, [(g, g + len(m.group(0)))])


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
    f.add("desktop.protocol", (scheme,), offset, spans, limits)


# ------------------------------------------------------------------------------------------------ pages

class _Odd:
    """em for the web facts of a page that could not be followed: each record is partial and says why."""

    def __init__(self, em):
        self._em = em

    def __getattr__(self, name):
        return getattr(self._em, name)

    def emit(self, *args, limitations=(), coverage=None, **more):
        self._em.emit(*args, limitations=(*limitations, ODD_PAGE), coverage="partial", **more)


def _page(f, preloads):
    """The page itself, the scripts it loads, and its inline scripts, read like any JavaScript."""
    f.secrets()
    text, code, pos, inline, modules = f.text, [], 0, [], []
    stray, named = False, 0
    for offset, attributes, start, end in _scripts(f):
        kind = _script_kind(attributes)
        if kind is None:
            continue
        if "src" in attributes:  # then a browser does not run what the element holds
            named += 1
            if named > FACTS_MAX:
                f.more("desktop.process", 1)
            else:
                stray = _loads(f, attributes["src"], offset) or stray
        elif text[start:end].strip():
            code += [_spaces(text[pos:start]), text[start:end]]
            pos = end
            if kind == "module":
                modules.append(len(inline))
            inline.append((start, end))
    if safety.scrub(f.stored)[1]:
        f.leave("secret")
    elif _unfit(f.stored):
        f.leave(_unfit(f.stored))
    elif len("renderer:") + len(f.stored) > NAME_MAX:
        f.leave("long")
    else:
        owner = "A dependency of the app" if _dependency(f.path) else "The app"
        f.emit("desktop.process", f"renderer:{f.stored}", f"{owner} has the page {f.stored}.", {},
               (STRAY_SCRIPT,) * stray + (ODD_BASE,) * (f.base == ("built", "")) + (MORE,) * (named > FACTS_MAX))
    em = _Odd(f.em) if f.odd else f.em
    jsscan.framework_markers(f.text, f.stored, f.digest, em, source="html", replaced=f.replaced)
    if inline:
        _facts(f, "".join(code) + _spaces(text[pos:]), inline, preloads, frozenset(modules))
    f.flush()
    for start, end in inline:
        f.em.budget.check_time()
        f.leave("route", jsscan.analyze(text[start:end], f.stored, f.digest, em, embedded=True, replaced=f.replaced,
                                        source="html", markers=False))


def _spaces(text):
    return "\n".join(" " * len(piece) for piece in text.split("\n"))


def _scripts(f):
    """(offset, attributes, start, end) of each script element of a page that a browser reads as such, start to end
    being what they hold. Not one inside a comment, an attribute, a <template> or an element that holds only text. Sets
    f.odd when the page can not be followed: something is not closed, or is nested in a way this does not read; and
    f.base at the first <base href>, which counts for the scripts behind it."""
    text, i, steps = f.text, 0, 0
    drawing, templates = 0, 0  # how many <svg> or <math>, and <template>, are open
    while True:
        steps += 1
        if not steps % 256:
            f.em.budget.check_time()
        m = _TAG.search(text, i)
        if m is None:
            f.odd = f.odd or bool(drawing or templates)
            return
        g, i, name = m.start(), m.end(), m.group()[1:].lower()
        if name == "!--":
            i = _comment_end(text, g)
        elif name in ("!", "?"):
            i = text.find(">", i) + 1
        else:
            close, attributes = text.find(">", i), {}
            if name in ("script", "base") or text.find('"', i, close) >= 0 or text.find("'", i, close) >= 0:
                attributes, close = _attributes(text, i, f.em.budget.check_time)
            i = close + 1
        if not i:  # it has no end
            f.odd = True
            return
        whole = text[i - 2] == "/"
        if name in ("svg", "math"):
            drawing += not whole
        elif name in ("/svg", "/math"):
            drawing = max(0, drawing - 1)
        elif name == "template":
            templates += 1
        elif name == "/template":
            templates = max(0, templates - 1)
        elif name == "plaintext":
            return
        elif name == "base" and f.base is None and "href" in attributes and not templates:
            f.base = ("built", "") if drawing else _base(f, attributes["href"])
        elif name in _TEXT_ONLY and not (drawing and (whole or name in ("title", "style"))):
            start, end = i, i
            while True:
                m = _TEXT_END.search(text, end)
                if m is None or m.group(1).lower() == name:
                    break
                end = m.end()
            i = m.start() if m else len(text)
            f.odd = f.odd or m is None
            if name == "script" and not templates:
                yield g, attributes, start, i
                inner = text.find("<!--", start, i)
                if drawing or (inner >= 0 and _SCRIPT_OPEN.search(text, inner, i)):  # </script> may not end it here
                    f.odd = True


def _comment_end(text, start):
    """Behind the comment that begins at start, as a browser reads it ("<!-->" and "<!--->" are whole ones), or 0."""
    m = _COMMENT_END.search(text, start + 2)
    if m and m.group() == "--!>" and m.start() < start + 4:
        m = _COMMENT_END.search(text, start + 4)
    return m.end() if m else 0


def _attributes(text, i, tick):
    """({name: (value, its start, its end, start of the name)}, place of the '>') of the tag whose name ends at i; the
    place is -1 when the tag has no end. Only the attributes in _ASKED are kept, the first of each name."""
    out, size, steps = {}, len(text), 0

    def skip(i, signs=""):
        while i < size and (text[i].isspace() or text[i] in signs):
            i += 1
        return i
    while True:
        steps += 1
        if not steps % 1024:
            tick()
        i = skip(i, "/")
        if text[i:i + 1] in ("", ">"):
            return out, i if i < size else -1
        name = i
        m = _NAME_END.search(text, i + 1)
        if m is None:
            return out, -1
        end = m.start()
        start = stop = i = skip(end)
        if text[i:i + 1] == "=":
            start = stop = i = skip(i + 1)
            quote = text[i:i + 1]
            if quote in ("\"", "'"):
                start, stop = i + 1, text.find(quote, i + 1)
                i = stop + 1
            elif quote != ">":
                m = _VALUE_END.search(text, i)
                stop = i = m.start() if m else -1
            if stop < 0:
                return out, -1
        if end - name <= 8 and text[name:end].lower() in _ASKED:
            out.setdefault(text[name:end].lower(), (text[start:stop], start, stop, name))


def _script_kind(attributes):
    """"module", "script", or None for an element whose text a browser with modules does not run."""
    if attributes.get("id", ("",))[0] == "__NEXT_DATA__":
        return None
    kind = html.unescape(attributes["type"][0]).strip().lower() if "type" in attributes else ""
    if "type" not in attributes and attributes.get("language", ("",))[0]:
        kind = "text/" + attributes["language"][0].lower()
    if kind == "module":
        return kind
    return "script" if (not kind or kind in _SCRIPT_TYPES) and "nomodule" not in attributes else None


def _base(f, source):
    """(why, folder) of a <base href>: folder, decoded once for all scripts, is what stands before each relative address
    of the page ("" for none); why is "" or, when no script behind it can be told to be a file of the app, the reason in
    LEFT ("built": the address is not understood). source: as for _loads()."""
    value, s, e, _ = source
    if f.secret(s, e) or len(value) > _VALUE_MAX:
        return "built", ""
    path = html.unescape(value).strip(_BLANK).translate(_BREAKS).split("#", 1)[0].split("?", 1)[0]
    scheme, colon, _ = path.partition("/")[0].lower().partition(":")
    if path.startswith("//") or (colon and scheme in ("http", "https")):
        return "url", ""
    if f.strays(path, path.startswith("/")):
        return "local", ""
    if colon or _unfit(path) or any(c in "{}<>%" for c in _decoded(path)):  # an unknown scheme, or a place holder
        return "built", ""
    last = path.rpartition("/")[2]
    return "", _decoded(path + "/" if _decoded(last) in (".", "..") else path[:len(path) - len(last)])


def _loads(f, source, offset):
    """The script a <script src> names, when it is a file of the app. True when its path leads out of the app. source:
    the attribute, as _attributes() gives it."""
    value, s, e, attribute = source
    if f.secret(s, e):
        f.leave("secret")
        return False
    if len(value) > _VALUE_MAX:
        f.leave("url" if ":" in value[:64].partition("/")[0] else "built")
        return False
    address = html.unescape(value).strip(_BLANK).translate(_BREAKS)  # as a browser reads it
    path = address.split("#", 1)[0].split("?", 1)[0]
    if not path:
        return False
    name, rooted = _decoded(path), path.startswith("/")
    if f.strays(path, rooted):
        f.leave("local")
        return True
    if path.startswith("//") or ":" in path.partition("/")[0] or _url(name):
        f.leave("url")
        return False
    if _unfit(path):
        f.leave(_unfit(path))
        return False
    why, folder = f.base or ("", "")
    if why:
        f.leave(why)
        return why == "local"
    if folder and not rooted:
        name, rooted = folder + name, folder.startswith("/")
        if f.strays(folder + path, rooted):
            f.leave("local")
            return True
    here = f.stored_folder()
    place = f.resolve(("", here) if rooted else (here,), name, exact=True)
    if place is None or (rooted and not place[1]):  # from the root of the app, or of the computer
        f.leave("local" if place else "built")
        return True
    if place[1]:
        f.app.loaded.add(place[0])
    at = s + value.find(path)
    f.process("renderer", place[0], place[1], offset, [(offset, offset + len("<script")), (attribute, s)]
              + ([(at, at + len(path))] if at >= s else []))
    return False
