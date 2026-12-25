"""study.mobile: the mobile lane (contract 6.7): APK, AAB, IPA and XAPK/APKS archives, and folders of these.

An archive is read in memory through SafeZip; nothing is extracted, run or fetched. From an Android archive come the
manifest (AXML or aapt2 proto, its rows only through engine.manifest_facts), the string and type tables of every dex
file and the JavaScript bundle; from an iOS archive the Info.plist, the entitlements of embedded.mobileprovision and
the bundles; from both, the scripts among the web assets of Capacitor and Cordova apps, and what the names of members
show (6.3, name-only facts: no digest).

Names. A name that holds a credential-like string is looked at whole, before anything is cut or taken apart, and is
left out and counted. A URL or link loses its user part, query, fragment and ';name=value' parameters, as in the web
lane. Values longer than VALUE_MAX characters are left out.

Not read: resources.arsc, native code, the HTML and source maps of web assets, app extensions, and archives embedded in
an app. What was not read, or not completely, is a skip, a limitation or a study note.

Imports study.engine, study.safety, study.jsscan and the readers axml, aabproto, dex (contract 1.2).
"""
import bisect
import hashlib
import plistlib
import re
import struct

from bp import evidence
from bp.study import aabproto, axml, dex, engine, jsscan, safety

LANE = "mobile"
FORMATS = "an .apk, .aab, .ipa, .xapk or .apks archive, or a folder of them"
KINDS = dict(jsscan.KINDS, **{
    "mobile.package": "the app's id, versions and platform versions",
    "mobile.permission": "a permission, usage description or background mode the app declares",
    "mobile.screen": "an activity, storyboard or nib",
    "mobile.service": "a service, receiver or content provider",
    "mobile.deeplink": "a link the app opens",
    "mobile.endpoint": "a URL, API path or host named in the app",
    "mobile.sdk": "a known SDK or a bundled framework",
    "mobile.framework": "the framework the app is built with",
    "mobile.setting": "a security-relevant setting of the app",
    "secret.embedded": "a credential-like string embedded in a file",
})

SUFFIXES = (".apk", ".aab", ".ipa", ".xapk", ".apks")
NAME_ONLY = "name only; content not read"
VALUE_MAX = 2_048           # characters of one manifest, plist or dex value
ENDPOINTS_MAX = 300         # endpoints kept per dex file (6.7)
FILTER_LINKS_MAX = 10_000   # links (scheme x host x path) of one intent filter; URL types, or schemes of one, in a plist
LINKS_MAX = 20_000          # links of one manifest
SDK_MAX = 30                # packages in the SDK list (6.7)
PACKAGES_MAX = 50_000       # packages counted for it
BUNDLE_MAX = 16 * safety.MIB            # bytes of one JavaScript bundle; a script among web assets: textBytes
LINES_MAX = 1_000_000                   # lines of one, and
BUNDLE_ENDPOINTS_MAX = 20_000           # different endpoints taken from it
WEB_FILES_MAX = 500                     # scripts read among the web assets of one app
HINTS_MAX = 100_000         # beginnings of credentials in one text, and
TOKENS_MAX = 4_000_000      # characters of its token-like words: scrub() is slow on them and does not look at the clock
SDKS = ("com/google/firebase", "com/facebook", "io/sentry", "com/stripe", "okhttp3", "retrofit2", "com/onesignal",
        "io/branch")

STOPPED = "the reading stopped inside an archive; not all of its records are stored, and SDKs were not counted"
ARSC = "resources.arsc is not decoded; values that are resource references are stored as references"
SDK_PARTIAL = "not every dex file was read completely"
LOST = "some values of this file were left out"
UNREAD = "{} was not read: {}; {} in it are not reported"
JS_LOSS = "secrets, endpoints and routes"
WEB_CUT = f"only the first {WEB_FILES_MAX} scripts among the web assets of this app were read"
LEFT_OUT = {
    "folder": "{} values that name a folder of this machine were not recorded",
    "secret": "{} names that hold a credential-like string were not recorded",
    "long": "{} values longer than " + str(VALUE_MAX) + " characters were not recorded",
    "url": "{} URLs could not be read safely and were left out",
    "type": "{} values that are not text were not recorded",
    "list": "{} lists longer than " + str(FILTER_LINKS_MAX) + " entries were not read to their end",
    "links": "the links of {} intent filters were not recorded: too many combinations",
    "endpoints": "{} dex files hold more than " + str(ENDPOINTS_MAX) + " endpoints; the first ones were kept",
    "literals": "{} JavaScript files hold more than " + f"{BUNDLE_ENDPOINTS_MAX:,}" + " endpoints; the first ones were kept",
    "scripts": "{} scripts among web assets were not read: only the first " + str(WEB_FILES_MAX) + " of an app are",
    "html": "{} HTML files among web assets were not read; scripts inside them are not reported",
    "packages": "{} classes of further SDK packages were not counted",
    "files": "{} path literals that name a file on a computer were not recorded as routes",
}
FRAMEWORK_NAMES = {"flutter": "Flutter", "react-native": "React Native", "unity": "Unity", "xamarin": "Xamarin",
                   "capacitor": "Capacitor", "cordova": "Cordova"}

_ENDPOINT_HEADS = (b"http://", b"https://", b"/api/") + tuple(b"/v%d/" % n for n in range(10))
_CLASS_HEADS = tuple(b"L" + p.encode("ascii") + b"/" for p in SDKS)
_HINTS = (".eyJ", "AKIA", "AIza", "-----BEGIN ", "k_live_")
_WORDS = re.compile(r"[\w-]+")      # runs through one text, each run once
_REFERENCE = re.compile(r"[@?](?:0x[0-9a-f]{8}|[A-Za-z][\w.:+*-]{0,200}/[\w.$-]{1,200})")  # matched against one value
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+._-]{0,254}|\$?\{[\w.-]{1,64}\}")  # or a placeholder; matched against one value
_HOST = re.compile(r"(?:\[[0-9A-Fa-f:.]{2,64}\]|[^:\[\]]+)(?::(?:([0-9]{1,5})|\$?\{[\w.-]{1,64}\}))?")     # the same
_USER = re.compile(r"[^/]@")         # these two are searched in one value
_USER_URL = re.compile(r"//[^/]*@")
_PLIST_ERRORS = safety.PARSE_ERRORS + (AttributeError, TypeError, OverflowError, AssertionError)
_ATTRIBUTES = frozenset(("package", "versionName", "versionCode", "minSdkVersion", "targetSdkVersion", "name",
                         "exported", "autoVerify", "scheme", "host", "path", "pathPrefix", "pathPattern")
                        + engine.SETTINGS)
_LINK_PARTS = ("scheme", "host", "path", "pathPrefix", "pathPattern")
_WANTED = _ATTRIBUTES | {"android:" + name for name in _ATTRIBUTES}   # what the readers keep: some tools write the prefix


def detect(path):
    """A folder, or a zip archive with the layout of an app. A damaged zip is recognised: run() reports it."""
    if path.is_dir():
        return True
    try:
        budget = safety.Budget()
        if safety.read_head(path, 4, budget) != safety.ZIP_MAGIC:
            return False
        with safety.SafeZip(path, budget, count_files=False) as z:
            return _layout(z) is not None
    except safety.Skip:
        return True


def _layout(z):
    """"apk", "aab", "ipa" or "bundle" (XAPK, APKS) by the names of the members, unreadable ones included; or None."""
    names = {name for name, _ in z.members()} | {name for name, _, _ in z.skipped}
    if "AndroidManifest.xml" in names:
        return "apk"
    if "base/manifest/AndroidManifest.xml" in names:
        return "aab"
    if any(_is_info_plist(name) for name in names):
        return "ipa"
    return "bundle" if any(name.lower().endswith(".apk") for name in names) else None


def _is_info_plist(name):
    parts = name.split("/")
    return len(parts) == 3 and parts[0] == "Payload" and parts[1].endswith(".app") and parts[2] == "Info.plist"


def run(target, em, opts):
    lane = _Lane(target, em)
    try:
        if target.kind == "folder":
            lane.watch_skips()
            for rel in target.files():
                if rel.lower().endswith(SUFFIXES):
                    lane.file(rel)
        else:
            lane.archive(target.zip(), "", 0)
        lane.sdks()
    except safety.Stop:  # it goes on to the engine; the note says what it cost
        em.note(STOPPED, force=True)
        raise
    finally:
        for reason, count in lane.left.items():
            if count:
                em.note(LEFT_OUT[reason].format(count))


def _secret(text):
    return bool(safety.scrub(safety.clean_text(text))[1])


def _secret_url(text):
    """_secret for a URL as written, whose user part is dropped before it is kept: a password there is no reason to leave
    the URL out. What is kept is looked at again."""
    return bool(set(safety.scrub(safety.clean_text(text))[1]) - {"url-password"})


class _Member:
    """The member being read: what its records share. It has the emit() engine.manifest_facts calls, and leaves out a
    record whose key holds a credential-like string. While dry is set, nothing is stored (_Lane.told)."""

    def __init__(self, lane, path, digest, limitations=(), partial=False):
        self.lane, self.path, self.digest = lane, path, digest
        self.limitations, self.partial, self.dry = tuple(limitations), partial, False

    def lack(self, limitation):
        """Every record emitted from now on is partial and says why."""
        self.limitations, self.partial = tuple(dict.fromkeys(self.limitations + (limitation,))), True

    def emit(self, kind, key, claim, *, data=None, limitations=(), excerpt=None, line=None, col=None, basis="observed",
             by=None, path=None, digest=None):
        em = self.lane.em
        em.budget.check_time()
        if _secret(key):
            self.lane.left["secret"] += 1
            return None
        if self.dry:
            return None
        return em.emit(kind, key, claim, path=self.path, digest=self.digest, basis=basis, data=data, excerpt=excerpt,
                       line=line, col=col, limitations=tuple(dict.fromkeys(self.limitations + tuple(limitations))),
                       coverage="partial" if self.partial else "complete", by=by)


class _Partial:
    """The emitter handed to jsscan for a file whose records all have the limitations `cut`."""

    def __init__(self, em, cut):
        self.budget, self.text, self._emit, self._cut = em.budget, em.text, em.emit, cut

    def emit(self, *args, limitations=(), coverage=None, **fields):
        return self._emit(*args, limitations=self._cut + tuple(limitations), coverage="partial", **fields)


class _Lane:
    def __init__(self, target, em):
        self.target, self.em = target, em
        self.left = dict.fromkeys(LEFT_OUT, 0)
        self.packages = {}          # SDK package -> hashes of its classes, over every dex file of the study
        self.dex_partial = False
        self.forms = None           # the known folders of this machine, looked up once

    def folder(self, text):
        """Whether a text of the target names a known folder of this machine (5.9). The emitter looks at every record; a
        value is looked at here before it becomes a part of one: "a.b" + "." + "/home/me" reads as a relative path there."""
        self.em.budget.check_time()
        if self.forms is None:
            self.forms = evidence.known_folders(self.target.root, self.target.folders)
        return evidence.names_folder(safety.clean_text(text), self.forms)

    def told(self, member, emit_all):
        """Run emit_all twice, first without storing anything: when it leaves something out, every record of the member
        says so, the first ones too."""
        before, member.dry = dict(self.left), True
        emit_all()
        if self.left != before:
            member.lack(LOST)
        self.left, member.dry = before, False
        emit_all()

    # -------------------------------------------------------------------------------------------- archives

    def watch_skips(self):
        """An app archive the folder walk does not hand out (a link, for example) hides its dex files too."""
        report = self.target.on_skip

        def skipped(rel, reason, note=None):
            self.dex_partial = self.dex_partial or rel.lower().endswith(SUFFIXES)
            if report is not None:
                report(rel, reason, note)
        self.target.on_skip = skipped

    def file(self, rel):
        """One archive of a folder."""
        em = self.em
        try:
            if self.target.head(rel, 4) != safety.ZIP_MAGIC:
                raise safety.Skip("unsupported", "a file named like an app archive is not a zip archive")
            with safety.SafeZip(self.target.read(rel, em.budget.limits["totalBytes"]), em.budget) as z:
                self.archive(z, rel + "!/", 0)
        except safety.Skip as e:
            self.dex_partial = True
            em.skip(rel, e.reason, e.note)

    def archive(self, z, prefix, depth):
        em = self.em
        for name, reason, note in z.skipped:
            em.skip(prefix + name, reason, note)
        layout = _layout(z)
        if layout is None:
            raise safety.Skip("unsupported", "a zip archive without the layout of an app")
        hides = (".dex", ".apk") if layout == "bundle" else (".dex",)
        if any(reason == "limit" or name.lower().endswith(hides) for name, reason, _ in z.skipped):
            self.dex_partial = True
        names = sorted(name for name, _ in z.members())
        if layout == "bundle":
            for name in names:
                if name.lower().endswith(".apk"):
                    self.nested(z, name, prefix, depth)
        elif layout == "ipa":
            self.ios(z, names, prefix)
        else:
            self.android(z, names, prefix, layout == "aab")

    def nested(self, z, name, prefix, depth):
        em = self.em
        try:
            data = z.read(name, em.budget.limits["memberBytes"])
            if data[:4] != safety.ZIP_MAGIC:
                raise safety.Skip("unsupported", "a file named like an app archive is not a zip archive")
            with safety.SafeZip(data, em.budget, depth=depth + 1) as inner:
                self.archive(inner, f"{prefix}{name}!/", depth + 1)
        except safety.Skip as e:
            self.dex_partial = True
            em.skip(prefix + name, e.reason, e.note or f"an APK inside an archive was not read ({e.reason})")

    def read(self, z, name, prefix, cap="memberBytes", most=None):
        """The bytes of a member, or None when it cannot be read (reported). most: a smaller limit, for JavaScript."""
        cap = self.em.budget.limits[cap]
        if most:
            cap = min(cap, most)
        try:
            return z.read(name, cap)
        except safety.Skip as e:
            note = e.note
            if most and e.reason == "too-large":
                note = UNREAD.format("a JavaScript bundle", f"it is larger than {cap:,} bytes", JS_LOSS)
            self.em.skip(prefix + name, e.reason, note)
            return None

    def member(self, path, data, limitations=(), partial=False):
        return _Member(self, path, self.target.digest_of(path, data), limitations, partial)

    def malformed(self, path, error, what):
        if isinstance(error, RecursionError):
            self.em.skip(path, "depth", f"{what} is nested too deeply")
        else:
            self.em.skip(path, "malformed", f"{what} is damaged and was not read")

    # -------------------------------------------------------------------------------------------- facts from names

    def by_name(self, prefix, kind, facts, data):
        """facts: {key: (first member that shows it, claim)}; the key is part of that member's name, so a name with a
        credential-like string anywhere gives nothing."""
        for key in sorted(facts):
            name, claim = facts[key]
            if _secret(name):
                self.left["secret"] += 1
                continue
            path = None if kind == "mobile.sdk" else prefix + name
            _Member(self, path, None, (NAME_ONLY,)).emit(kind, key, claim, data=data)

    def frameworks(self, prefix, shown):
        self.by_name(prefix, "mobile.framework",
                     {key: (name, f"The app is built with {FRAMEWORK_NAMES[key]}.") for key, name in shown.items()}, {})

    # -------------------------------------------------------------------------------------------- Android

    def android(self, z, names, prefix, aab):
        shown, bundles, scripts = {}, [], []
        for name in names:
            rel = name.split("/", 1)[-1] if aab else name  # an AAB keeps each module in a folder
            framework = _android_framework(rel)
            if framework:
                shown.setdefault(framework, name)
            if rel == ("manifest/AndroidManifest.xml" if aab else "AndroidManifest.xml"):
                self.manifest(z, name, prefix)
            elif name.endswith(".dex"):
                self.dex(z, name, prefix)
            elif rel == "assets/index.android.bundle" or name.endswith(".jsbundle"):
                bundles.append(name)
            elif rel.startswith(("assets/public/", "assets/www/")):
                self.web_asset(name, scripts)
            if rel.endswith("/capacitor.config.json"):
                self.config(z, name, prefix)
        for name in bundles:
            react = name.endswith("assets/index.android.bundle")
            if self.bundle(z, name, prefix, react):
                shown.pop("react-native", None)
            elif react:
                shown.setdefault("react-native", name)
        self.web(z, scripts, prefix)
        self.frameworks(prefix, shown)

    def manifest(self, z, name, prefix):
        data = self.read(z, name, prefix)
        if data is None:
            return
        path = prefix + name
        try:
            if data.startswith(axml.MAGIC):
                elements, limitations = axml.read(data, self.em.budget, _WANTED)
            elif data.startswith(aabproto.MAGIC):
                elements, limitations = aabproto.read(data, self.em.budget, _WANTED)
            else:
                raise ValueError("neither AXML nor proto")
            seen = {name: self.element(name) for name in {name for _, name, _ in elements}}
            if "manifest" not in seen.values():
                raise ValueError("no manifest element")
        except safety.PARSE_ERRORS as e:
            self.malformed(path, e, "an AndroidManifest.xml")
            return
        for limitation in limitations:
            self.em.note(f"an AndroidManifest.xml was not read completely: {limitation}")
        before = dict(self.left)
        elements, references = self.clean([(depth, seen[name], attrs) for depth, name, attrs in elements])
        if references:
            self.em.note(ARSC)
        member = self.member(path, data, limitations, bool(limitations))
        if self.left != before:
            member.lack(LOST)
        self.told(member, lambda: engine.manifest_facts(elements, member, path=path, digest=member.digest, by=self.em.by))

    def element(self, name):
        """An element name as engine.manifest_facts compares it: without its prefix or namespace, however many there are,
        so that the engine finds nothing left to remove and both see the same element."""
        self.em.budget.check_time()
        while True:
            local = engine._local(name)
            if local == name:
                return name
            name = local

    def clean(self, elements):
        """(the elements with the attributes manifest_facts reads, their values safe to store or to compose; whether a
        value is a resource reference). A scheme that has to be left out costs only itself: the links of a filter's other
        schemes are declared all the same. A host or path costs the filter all its links: the rest would claim links the
        app does not declare."""
        out, references, total = [], False, 0
        parts = {}                  # (attribute, value) -> its link part: many elements may share one long value,
        folders = {}                # and value -> whether it names a folder of this machine
        filters = []                # of the filter being read: its depth, its data elements, whether they are sound
        for i, (depth, name, attrs) in enumerate(elements):
            if not i % 256:
                self.em.budget.check_time()
            if filters and (depth <= filters[0] or name == "intent-filter"):
                total = self.links(out, filters, total)
                filters = []
            kept, bad, scheme = {}, None, None
            for key, value in sorted(attrs.items(), key=lambda kv: kv[0].startswith("android:")):
                local = key[8:] if key.startswith("android:") else key
                if local not in _ATTRIBUTES:
                    continue
                kept.pop(local, None)   # android's attribute replaces the one without a namespace, also when it is left out
                text = isinstance(value, str)
                references = references or (text and len(value) <= VALUE_MAX and _REFERENCE.fullmatch(value) is not None)
                if local in _LINK_PARTS:
                    if (local, value) not in parts:
                        part, why = _link_part(local, value)
                        parts[local, value] = (part, "folder") if part and self.folder(part) else (part, why)
                    value, why = parts[local, value]
                    if why:
                        if local == "scheme":
                            scheme = why
                        else:
                            bad = bad or why
                        continue
                elif text and len(value) > VALUE_MAX:
                    self.left["long"] += 1
                    continue
                elif text:
                    if value not in folders:
                        folders[value] = self.folder(value)
                    if folders[value]:
                        self.left["folder"] += 1
                        continue
                kept[local] = value
            if name == "data" and filters and depth == filters[0] + 1:
                filters[1].append((depth, name, kept))
                filters[2] = filters[2] or bad
                if scheme:
                    self.left[scheme] += 1
                continue
            out.append((depth, name, kept))
            if name == "intent-filter":
                filters = [depth, [], None]
        if filters:
            self.links(out, filters, total)
        return out, references

    def links(self, out, filters, total):
        """Add the data elements of a finished intent filter, unless one is unsound or they make too many links.
        Returns the number of links of the manifest so far."""
        _, datas, bad = filters
        count = 1
        for parts in (("scheme",), ("host",), ("path", "pathPrefix", "pathPattern")):
            count *= max(1, sum(1 for _, _, attrs in datas for part in parts if part in attrs))
        if bad:
            self.left[bad] += 1
        elif count > FILTER_LINKS_MAX or total + count > LINKS_MAX:
            self.left["links"] += 1
        else:
            out += datas
            return total + count
        return total

    def dex(self, z, name, prefix):
        data = self.read(z, name, prefix)
        if data is None:
            self.dex_partial = True
            return
        path = prefix + name
        found, more, classes = {}, False, {}
        secrets = unsafe = folders = 0
        try:
            reader = dex.Reader(data, self.em.budget)
            for text in reader.strings(_ENDPOINT_HEADS, VALUE_MAX):
                literals = [v for g, end, v in jsscan.endpoint_literals(f'"{text}"') if end - g == len(text) + 2]
                if _secret_url(text) or any(map(_secret, literals)):
                    secrets += 1
                elif any(map(self.folder, literals)):
                    folders += 1
                elif not literals:
                    unsafe += not any(c.isspace() for c in text)  # a sentence is not a URL
                elif len(found) < ENDPOINTS_MAX:
                    found[literals[0]] = None
                elif literals[0] not in found:
                    more = True
            urls = secrets + reader.longer
            for text in reader.types(_CLASS_HEADS, VALUE_MAX):
                if _secret(text):
                    secrets += 1
                    continue
                package = text[1:].rsplit("/", 1)[0]
                classes.setdefault(package, set()).add(hashlib.blake2b(text.encode("utf-8", "replace"),
                                                                       digest_size=8).digest())
        except safety.PARSE_ERRORS as e:
            self.dex_partial = True
            self.malformed(path, e, "a dex file")
            return
        self.left["secret"] += secrets
        self.left["url"] += unsafe
        self.left["folder"] += folders
        self.left["long"] += reader.longer
        self.left["endpoints"] += more
        limitations = list(reader.limitations)
        for limitation in limitations:
            self.em.note(f"a dex file was not read completely: {limitation}")
        if limitations or secrets + reader.longer > urls:
            self.dex_partial = True
        if secrets or unsafe or folders or reader.longer:
            limitations.append(LOST)
        if more:
            limitations.append(f"more than {ENDPOINTS_MAX} endpoints in this dex file; the first ones were kept")
        for package, hashes in classes.items():
            if package in self.packages or len(self.packages) < PACKAGES_MAX:
                self.packages.setdefault(package, set()).update(hashes)
            else:
                self.left["packages"] += len(hashes)
                self.dex_partial = True
        member = self.member(path, data, limitations, bool(limitations))
        for value in found:
            member.emit("mobile.endpoint", value, f"The app's code names {value}.", data={"from": "dex"},
                        excerpt=value)

    def sdks(self):
        """The SDK list of the whole study (an aggregate: no path, no digest, no number in the claim)."""
        top = sorted(self.packages, key=lambda p: (-len(self.packages[p]), p))[:SDK_MAX]
        for package in top:
            _Member(self, None, None, (SDK_PARTIAL,) if self.dex_partial else (), self.dex_partial).emit(
                "mobile.sdk", package, f"The app contains classes of {package}.",
                data={"classes": len(self.packages[package])})

    # -------------------------------------------------------------------------------------------- JavaScript bundles

    def text(self, path, data, what, loss, whole=None, script=False, cut=()):
        """(text, member) of a text member, its secret.embedded records emitted before anything else can end the
        reading; raises Skip, with what is lost in its note. whole: the bytes of the member when the text is a part of
        it. cut: limitations of all its records."""
        text, replaced = safety.decode_text(data)
        text = safety.clean_text(text)
        if script and text.count("\n") >= LINES_MAX:
            raise safety.Skip("limit", UNREAD.format(what, f"it has more than {LINES_MAX:,} lines", loss))
        if self.crowded(text):
            raise safety.Skip("limit", UNREAD.format(what, "it holds too many beginnings of credentials", loss))
        cut = cut + ((safety.UTF8_NOTE,) if replaced else ())
        member = self.member(path, whole or data, cut, bool(cut))
        names = safety.scrub(text)[1]
        for name in sorted(set(names)):
            self.em.emit("secret.embedded", f"{name}@{path}",
                         f"A credential-like string ({name}) is embedded in {path}.", path=path, digest=member.digest,
                         data={"count": names.count(name)}, limitations=member.limitations,
                         coverage="partial" if member.partial else "complete")
        return text, member

    def crowded(self, text):
        """True for a text on which scrub() would run past the time limit by far: no real file looks like it."""
        if sum(text.count(hint) for hint in _HINTS) > HINTS_MAX:
            return True
        total = 0
        if ".eyJ" in text:  # the words around it are walked character by character
            for i, m in enumerate(_WORDS.finditer(text)):
                if not i % 4096:
                    self.em.budget.check_time()
                start, end = m.span()
                if end - start > 64 and (text.startswith(".eyJ", end) or text.startswith(".eyJ", start - 1)):
                    total += end - start
        return total > TOKENS_MAX

    def web_asset(self, name, scripts):
        """Sort one file among the web assets: a script is read later, HTML is counted, anything else is passed over."""
        kind = name.lower().rpartition(".")[2]
        if kind in ("js", "mjs"):
            scripts.append(name)
        elif kind in ("html", "htm"):
            self.left["html"] += 1

    def web(self, z, scripts, prefix):
        """The scripts among the web assets of one app, each like a bundle."""
        cut = (WEB_CUT,) if len(scripts) > WEB_FILES_MAX else ()
        self.left["scripts"] += max(0, len(scripts) - WEB_FILES_MAX)
        for name in scripts[:WEB_FILES_MAX]:
            self.bundle(z, name, prefix, False, self.em.budget.limits["textBytes"], cut)

    def config(self, z, name, prefix):
        """capacitor.config.json: its secrets, and nothing else."""
        data = self.read(z, name, prefix, "textBytes")
        if data is not None:
            try:
                self.text(prefix + name, data, "a capacitor.config.json", "secrets")
            except safety.Skip as e:
                self.em.skip(prefix + name, e.reason, e.note)

    def bundle(self, z, name, prefix, react, most=BUNDLE_MAX, cut=()):
        """One JavaScript file; True when it was read (react: it then shows the framework with its digest)."""
        data = self.read(z, name, prefix, most=most)
        if data is None:
            return False
        path = prefix + name
        if jsscan.is_hermes(data):
            member = self.member(path, data)
            member.emit("mobile.framework", "hermes", "The app ships Hermes bytecode.", data={},
                        limitations=(jsscan.HERMES_NOTE,))
        else:
            try:
                text, member = self.text(path, data, "a JavaScript bundle", JS_LOSS, script=True, cut=cut)
            except safety.Skip as e:
                self.em.skip(path, e.reason, e.note)
                return False
            self.left["files"] += jsscan.analyze(text, path, member.digest, _Partial(self.em, cut) if cut else self.em,
                                                 replaced=safety.UTF8_NOTE in member.limitations)
            self.bundle_endpoints(text, member)
        if react:
            member.emit("mobile.framework", "react-native", "The app is built with React Native.", data={})
        return True

    def bundle_endpoints(self, text, member):
        """The URL and API path literals of a bundle, by the web lane's rules."""
        blocks = safety.pem_spans(text)
        starts = [s for s, _ in blocks]
        found, spans, before = {}, [], dict(self.left)
        line, counted = 1, 0
        for i, (start, end, value) in enumerate(jsscan.endpoint_literals(text)):
            if not i % 256:
                self.em.budget.check_time()
            raw = text[start:end]
            k = bisect.bisect_left(starts, end) - 1
            if (k >= 0 and blocks[k][1] > start) or _secret_url(raw):
                self.left["secret"] += 1
                continue
            if raw[0] == "`" and "${" in raw:
                value = next((v for _, _, v in jsscan.endpoint_literals(f'"{jsscan._interpolate(raw[1:-1])}"')), "${")
                if "${" in value:
                    self.left["url"] += 1
                    continue
            if value in found:
                continue
            if _secret(value):
                self.left["secret"] += 1
                continue
            if self.folder(value):
                self.left["folder"] += 1
                continue
            if len(found) == BUNDLE_ENDPOINTS_MAX:
                self.left["literals"] += 1
                break
            line += text.count("\n", counted, start)
            counted = start
            found[value] = (line, start)
            spans.append((start, end))
        self.em.budget.check_time()
        self.em.text(member.path, jsscan.excerpt_copy(text, spans))
        if self.left != before:
            member = _Member(self, member.path, member.digest, member.limitations, member.partial)  # not the framework
            member.lack(LOST)
        for value, (line, start) in found.items():
            member.emit("mobile.endpoint", value, f"The app's JavaScript names {value}.", data={"from": "bundle"},
                        line=line, col=start)

    # -------------------------------------------------------------------------------------------- iOS

    def ios(self, z, names, prefix):
        frameworks, sdks, screens = {}, {}, {}
        apps = {}                   # app folder -> its web assets, and the members that say what they are
        for i, name in enumerate(names):
            if not i % 1024:
                self.em.budget.check_time()
            parts = name.split("/")
            if len(parts) < 3 or parts[0] != "Payload" or not parts[1].endswith(".app"):
                continue
            for folder, part in zip(parts[1:], parts[2:]):
                if folder == "Frameworks" and part.endswith(".framework") and part != ".framework":
                    sdk = part[:-len(".framework")]
                    sdks.setdefault(sdk, (name, f"The app bundles the framework {sdk}."))
                    known = {"Flutter": "flutter", "UnityFramework": "unity"}.get(sdk)
                    if known:
                        frameworks.setdefault(known, name)
            own = parts[2:parts.index("Frameworks", 2)] if "Frameworks" in parts[2:] else parts[2:]  # not an SDK's
            screen = next((p.rsplit(".", 1)[0] for p in own if p.endswith((".storyboardc", ".nib"))), None)
            if screen:  # the nibs inside a compiled storyboard are parts of it
                screens.setdefault(screen, (name, f"The app has the screen {screen}."))
            if parts[2] in ("public", "www") and len(parts) > 3:
                apps.setdefault(parts[1], {}).setdefault(parts[2], []).append(name)
            elif parts[2] in ("capacitor.config.json", "config.xml") and len(parts) == 3:
                apps.setdefault(parts[1], {})[parts[2]] = name
            if _is_info_plist(name):
                self.info_plist(z, name, prefix)
            elif len(parts) == 3 and parts[2] == "embedded.mobileprovision":
                self.provision(z, name, prefix)
            elif name.endswith(".jsbundle"):
                main = parts[2:] == ["main.jsbundle"]
                if not self.bundle(z, name, prefix, main) and main:
                    frameworks.setdefault("react-native", name)
        for _, app in sorted(apps.items()):
            config, scripts = app.get("capacitor.config.json"), []
            if config:
                frameworks.setdefault("capacitor", config)
                self.config(z, config, prefix)
            if "config.xml" in app and "www" in app:
                frameworks.setdefault("cordova", app["config.xml"])
            if config or "config.xml" in app:
                for name in app.get("public", []) + app.get("www", []):
                    self.web_asset(name, scripts)
                self.web(z, scripts, prefix)
        self.frameworks(prefix, frameworks)
        self.by_name(prefix, "mobile.sdk", sdks, {"classes": None})
        self.by_name(prefix, "mobile.screen", screens, {"exported": None, "launcher": False})

    def info_plist(self, z, name, prefix):
        data = self.read(z, name, prefix, "textBytes")
        if data is None:
            return
        path = prefix + name
        try:
            if data.startswith(b"bplist00"):
                member = self.member(path, data)
                doc = _binary_plist(data, self.em.budget)
            else:
                text, member = self.text(path, data, "an Info.plist", "secrets and settings")
                doc = _xml_plist(text)
            if not isinstance(doc, dict):
                raise ValueError("not a dictionary")
        except safety.Skip as e:
            self.em.skip(path, e.reason, e.note)
            return
        except _PLIST_ERRORS as e:
            self.malformed(path, e, "an Info.plist")
            return
        self.told(member, lambda: self.info_facts(doc, member))

    def info_facts(self, doc, member):
        app = doc.get("CFBundleIdentifier")
        if app is not None and not isinstance(app, str):
            self.left["type"] += 1
            app = None
        app = self.value(app)
        if app:
            member.emit("mobile.package", app, f"The iOS app's bundle id is {app}.", excerpt=app,
                        data={"version": self.value(doc.get("CFBundleShortVersionString")),
                              "build": self.value(doc.get("CFBundleVersion")),
                              "minimumOS": self.value(doc.get("MinimumOSVersion"))})
        else:
            self.em.missing("CFBundleIdentifier in the Info.plist")
        seen = set()
        for key in self.items(doc, set()):
            if isinstance(key, str) and key.startswith("NS") and key.endswith("UsageDescription") and self.value(key):
                member.emit("mobile.permission", key, f"The app declares {key}.", data={})
        for mode in self.items(doc.get("UIBackgroundModes"), set()):
            mode = self.value(mode)
            if mode:
                member.emit("mobile.permission", mode, f"The app runs in the background for {mode}.", data={},
                            excerpt=mode)
        for item in self.items(doc.get("CFBundleURLTypes"), seen, FILTER_LINKS_MAX):
            for scheme in self.items(_dict(item).get("CFBundleURLSchemes"), seen, FILTER_LINKS_MAX):
                scheme, bad = _link_part("scheme", scheme)
                if bad:
                    self.left[bad] += 1
                else:
                    self.link(member, f"{scheme}://", scheme)
        ats = _dict(doc.get("NSAppTransportSecurity"))
        loads = self.value(ats.get("NSAllowsArbitraryLoads"))
        if loads is not None:
            member.emit("mobile.setting", "NSAllowsArbitraryLoads", f"The app sets NSAllowsArbitraryLoads to {loads}.",
                        data={"value": loads}, excerpt=loads)
        for domain in self.items(ats.get("NSExceptionDomains"), set()):
            host = self.host(domain)
            if host:
                member.emit("mobile.endpoint", host, f"The app has a transport security exception for {host}.",
                            data={"from": "ats"}, excerpt=host)

    def items(self, value, seen, most=None):
        """The entries of a plist list (the keys of a dictionary), each object once: a binary plist may refer to one
        object any number of times. A list in seen (ids) is not read again; past `most` entries it is cut (counted)."""
        if not isinstance(value, (list, dict)) or id(value) in seen:
            return
        seen.add(id(value))
        done = set()
        for i, item in enumerate(value):
            if not i % 256:
                self.em.budget.check_time()
            if id(item) in done:
                continue
            if len(done) == most:
                self.left["list"] += 1
                return
            done.add(id(item))
            yield item

    def provision(self, z, name, prefix):
        """The entitlements in a provisioning profile: an XML plist inside a signed container."""
        data = self.read(z, name, prefix, "textBytes")
        if data is None:
            return
        path = prefix + name
        start = data.find(b"<?xml")
        end = data.find(b"</plist>", start)
        try:
            if start < 0 or end < 0:
                raise ValueError("no property list")
            text, member = self.text(path, data[start:end + len(b"</plist>")], "a provisioning profile",
                                     "secrets and entitlements", data)
            doc = _xml_plist(text)
        except safety.Skip as e:
            self.em.skip(path, e.reason, e.note)
            return
        except _PLIST_ERRORS as e:
            self.malformed(path, e, "a provisioning profile")
            return
        self.told(member, lambda: self.rights_facts(_dict(_dict(doc).get("Entitlements")), member))

    def rights_facts(self, rights, member):
        for domain in self.items(rights.get("com.apple.developer.associated-domains"), set()):
            if isinstance(domain, str) and domain.startswith("applinks:"):
                host = self.host(domain, len("applinks:"))
                if host:
                    self.link(member, f"https://{host}", host)
        push = self.value(rights.get("aps-environment"))
        if push:
            member.emit("mobile.setting", "aps-environment", f"The app sets aps-environment to {push}.",
                        data={"value": push}, excerpt=push)

    def link(self, member, key, excerpt):
        member.emit("mobile.deeplink", key, f"The app opens links to {key}.",
                    data={"activity": None, "autoVerify": None}, excerpt=excerpt)

    def value(self, value):
        """A plist value as text (6.7: every iOS value is a string), or None for a container, an empty text, a number
        no version has, or a text that is too long (counted)."""
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            return str(int(value)) if abs(value) < 1 << 64 else None
        if isinstance(value, float):
            return repr(value)
        if not isinstance(value, str) or not value.strip():
            return None
        if len(value) > VALUE_MAX:
            self.left["long"] += 1
            return None
        if self.folder(value):
            self.left["folder"] += 1
            return None
        return value

    def host(self, value, start=0):
        """The host named by a plist value from `start`, the whole value looked at for credentials first."""
        value = self.value(value) if isinstance(value, str) else None
        if value is None:
            return None
        if _secret(value):
            self.left["secret"] += 1
            return None
        host = _host(value[start:])
        self.left["url"] += not host
        return host


def _android_framework(rel):
    """The framework a member's path shows (6.7), or None."""
    parts = rel.split("/")
    base = parts[-1]
    if (len(parts) == 3 and parts[0] == "lib" and base == "libflutter.so") or rel.startswith("assets/flutter_assets/"):
        return "flutter"
    if base == "libreactnativejni.so":
        return "react-native"
    if base == "libunity.so":
        return "unity"
    if len(parts) > 1 and parts[-2] == "assemblies" and base.endswith(".dll"):
        return "xamarin"
    if rel.startswith("assets/public/") or base == "capacitor.config.json":
        return "capacitor"
    return "cordova" if rel.startswith("assets/www/") else None


# ------------------------------------------------------------------------------------------------ values

def _dict(value):
    return value if isinstance(value, dict) else {}


def _link_part(local, value):
    """(what is kept of one part of a link, None), or (None, why it is unsound): "url" for a scheme that is none, and for
    a host or path that cannot be read safely or is not text."""
    if not isinstance(value, str):
        return None, "url"
    if len(value) > VALUE_MAX:
        return None, "long"
    if _secret_url(value):
        return None, "secret"
    if _REFERENCE.fullmatch(value) or (not value and local != "scheme"):
        return value, None
    if local == "scheme":
        value = value if _SCHEME.fullmatch(value) else ""
    else:
        value = _host(value) if local == "host" else _path(value)
        if _secret(value):
            return None, "secret"
    return (value, None) if value else (None, "url")


def _path(value):
    """A link path without its query, fragment and ';name=value' parameters; "" for one that begins with a host (//) or
    holds a user part."""
    value = value.split("#", 1)[0].split("?", 1)[0]
    path = jsscan.path_of(value)     # writes a segment that is an e-mail address, also one that is a user part, {id}
    return "" if path.startswith("//") or _USER_URL.search(value) or _USER.search(path) else path


def _host(value):
    """The host of a link as written, with its port, without a user part or anything after the host; "" when there is
    none. A wildcard (*.example.com), a placeholder and a resource reference stay."""
    if _REFERENCE.fullmatch(value):
        return value
    end = min([i for i in (value.find(c) for c in "/?#") if i >= 0], default=len(value))
    if "@" in value[end:]:
        return ""  # where the user part ends cannot be told
    host = value[:end].rsplit("@", 1)[-1]
    m = _HOST.fullmatch(host)
    if m is None or (m.group(1) and not 0 < int(m.group(1)) <= 65535):
        return ""
    return host if all(c.isalnum() or c in ".-_:[]*{}$" for c in host) else ""


# ------------------------------------------------------------------------------------------------ property lists

def _xml_plist(text):
    """An XML plist by plistlib.loads, which refuses entity declarations. A number longer than any real one is refused
    here: it is slow to convert on Python 3.10."""
    pos = 0
    while True:
        pos = text.find("<integer", pos)
        if pos < 0:
            break
        end = text.find("</integer", pos)
        if (len(text) if end < 0 else end) - pos > 1_000:
            raise ValueError("an integer that is too long")
        pos = end
    text = text.lstrip()
    if text.startswith("<?xml"):  # the text is decoded: its encoding declaration no longer holds
        text = text.partition("?>")[2]
    return plistlib.loads(('<?xml version="1.0" encoding="UTF-8"?>' + text).encode("utf-8"), fmt=plistlib.FMT_XML)


def _binary_plist(b, budget):
    """A binary plist by plistlib.loads, after every offset was checked and the objects were found not to overlap: they
    are then together no longer than the file, and plistlib decodes each once."""
    offset_size, ref_size, count, _, table = struct.unpack(">6xBBQQQ", b[-32:])
    end = len(b) - 32
    if not (1 <= offset_size <= 8 and 1 <= ref_size <= 8 and table + count * offset_size <= end):
        raise ValueError("a trailer that does not fit the file")
    room = table - 8
    for i in range(count):
        if not i % 1024:
            budget.check_time()
        at = table + i * offset_size
        at = int.from_bytes(b[at:at + offset_size], "big")
        if at >= table:
            raise ValueError("an object outside the file")
        kind, size = b[at] >> 4, b[at] & 0x0F
        start = at + 1
        if kind in (1, 2, 3):
            size = 1 << size
        elif kind == 8:
            size += 1
        elif kind in (4, 5, 6, 0xA, 0xB, 0xC, 0xD):
            if size == 0x0F:
                width = 1 << (b[start] & 3)
                size = int.from_bytes(b[start + 1:start + 1 + width], "big")
                start += 1 + width
            size *= {4: 1, 5: 1, 6: 2, 0xD: 2 * ref_size}.get(kind, ref_size)
        else:
            size = 0
        room -= start + size - at
        if room < 0:
            raise ValueError("objects that overlap or run past the table")
    return plistlib.loads(b, fmt=plistlib.FMT_BINARY)
