"""study.importers: tier C, `study import --from rea|jadx|apktool` (contract 5.8, 6.10).

A rea bundle and a JADX or apktool output folder were made by another tool, possibly on another computer: every byte is
foreign. Nothing is run, loaded or fetched, `local_path` is never read, code is never stored, and every text taken into
a record loses secrets, e-mail addresses, the user part and query values of URLs and absolute paths of computers first.

Public: LANES ({--from value: lane object}), command().

Imports core and the shared study helpers (engine, safety, keys, jsscan); no other lane.
"""
import bisect
import hashlib
import heapq
import json
import os
import re
import time
import unicodedata
import xml.etree.ElementTree
from pathlib import Path
from urllib.parse import unquote, unquote_plus, urlsplit

from bp import core, evidence
from bp.core import BlueprintError, canonical_json
from bp.study import engine, jsscan, keys, safety

NOTE = "imported from rea; not re-checked by app-blueprint"
BAD_LINK = "link not understood; dropped"
DROPPED = "links to records that are not in this bundle, dropped: {}"
DOCTYPE = "DOCTYPE or ENTITY refused"
BY_TOOL = {"jadx": "decompiled by JADX", "apktool": "decoded by apktool"}
SDK_PREFIXES = ("com/google/firebase", "com/facebook", "io/sentry", "com/stripe", "okhttp3", "retrofit2",
                "com/onesignal", "io/branch")
COMMENTED = "the literal stands in a comment"
APPENDED = "the code appends to this literal; the endpoint may be longer"
NARROWED = "the filter also narrows the link by port, path suffix, pattern or mime type, which the key does not show"
YML_PARTLY = "some values of apktool.yml were not read"
STOPPED = "the reading stopped early; what was not yet read is missing from this study"
SHARED = "several literals of the source share this key"
UNCOMPARED = "the source holds more endpoints than are compared; other literals may share this key"
NOT_A_NAME = "a field of the record that should be a name was not one; not stored"
REPLACED = "some values of the result were not stored: a credential, or text that is not a name, a number or a URL"

REA_MAX = 16 * 1024 * 1024  # a larger bundle is not read: parsed, it takes many times its size in memory
BRACKETS_MAX = 2_000_000    # '[' and '{' in its bytes: each list or object costs far more than its two bytes
STRING_MAX = 65536        # a longer string of a bundle is not stored (cleaning it would cost its length again)
PIECE = 4 * 1024 * 1024   # a longer text is searched for secrets in pieces, the time looked at between them
ROOM = 3200               # characters of a rea result kept, so data stays under 4,096 bytes
DEPTH_MAX = 40
LINKS_MAX = 100           # links kept per record
LIMITATIONS_MAX = 20
VALUE_MAX = 512           # an attribute of a manifest; a longer one is not stored
LINK_PRODUCT = 500        # scheme x host x path combinations of one intent filter
LINK_TOTAL = 5000         # and of one manifest
TRACKED_MAX = 100_000     # endpoints of one study compared by the literals behind them

_HEX64 = re.compile(r"[0-9A-Fa-f]{64}")
_PACKAGE = re.compile(r"package[ \t]{1,16}([A-Za-z_$][\w$]{0,100}(?:\.[A-Za-z_$][\w$]{0,100}){0,30})")
# the directive stands at the start of its line: matched there only, never looked back for
_CLASS = re.compile(r"(?m)^[\ufeff \t]*\.class[ \t]{1,16}(?:[a-z-]{1,20}[ \t]{1,16}){0,8}L([^;\s\"]{1,512});")
_CONST = re.compile(r"const-string(?:/jumbo)?[ \t]{1,16}[vp][0-9]{1,5}[ \t]{0,16},[ \t]{0,16}")
# a comment of an XML file (taken whole, so what it holds is not counted) or the start of a <string element
_STRING_TAG = re.compile(r"<!--[^-]*(?:-(?!->)[^-]*)*(?:-->|\Z)|<string(?=[\s/>])")
# the comments and strings of Java, Kotlin or smali, in one pass: a '//' inside a string is no comment, and a quote
# inside a comment opens no string. Each alternative takes an unclosed one to its end, so the pass stays linear
_TOKEN = re.compile(r"//[^\n]*|/\*[^*]*(?:\*(?!/)[^*]*)*(?:\*/|\Z)|\"\"\"[^\"]*(?:\"(?!\"\")[^\"]*)*(?:\"\"\"|\Z)"
                    r"|\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\"?|'[^'\\\n]*(?:\\.[^'\\\n]*)*'?")
_STRING = re.compile(r"\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\"?")  # the strings of smali, whose comments start '#'
_ESCAPE = re.compile(r"\\(?:u+([0-9A-Fa-f]{4})|([0-7]{1,3})|(.))")
_ESCAPED_AS = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", "s": " ", '"': '"', "'": "'", "\\": "\\", "/": "/"}
# a segment that is an id whatever else it is: digits, a UUID, 16 or more hex characters (6.3)
_ID = re.compile(r"[0-9]+|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}|[0-9A-Fa-f]{16,}")
_ROUTE_START = re.compile(r"https?://|/api/|/v[0-9]/")  # as jsscan.endpoint_literals starts
_APPEND = re.compile(r"\s{0,16}\+")
# a word, and what parts it from what follows
_FREE = re.compile(r"(?<![A-Za-z0-9_.<-])([A-Za-z0-9_.-]{1,200})([\"'\])]{0,3}[^\S\n]{0,4}[:=]\s{0,4}"
                   r"|[^\S\n]{1,4}is(?![A-Za-z])[^\S\n]{0,4}|[^\S\n]{0,4}\n\s{0,4}|[^\S\n]{1,4})?")
_PAIR = re.compile(r"[^\s:]{1,64}:")  # user:password after -u
_SPLIT = re.compile(r"[\s\"'`<>(),;/=?&\[\]]+")
_NAME = re.compile(r"[\w.$:<>-]{1,120}")  # a string of a rea result that is kept as it is
# a key of a rea result whose number or boolean is a count or a time, not the credential it is named after
_COUNT_WORDS = frozenset(("count", "total", "num", "number", "size", "length", "len", "timeout", "ttl", "expiry",
                          "expires", "expiration", "age", "time", "duration", "seconds", "ms", "interval", "limit",
                          "max", "min", "retries"))
_PLURALS = frozenset(("tokens", "secrets", "passwords", "cookies", "sessions", "credentials"))
_HEADERS = frozenset(("header", "headers", "cookie", "cookies"))
_NAMERS = frozenset(("name", "key", "header", "id", "field", "param"))  # a key under which a value names another
_VALUES = frozenset(("value", "val"))
_FLAGS = ("-p", "-u")  # options of a command whose value is a credential
_EMBEDDED = re.compile(r"(?<![A-Za-z])(?:https?|wss?)://[^\s\"'<>`]{1,4096}")  # a URL among other words
_IDENTIFIER = re.compile(r"[\w.$-]{1,512}")
# the rule of the mobile lane (a placeholder too): Google's client ids are long and hold dots
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+._-]{0,254}|\$?\{[\w.-]{1,64}\}")
_HOST = re.compile(r"[\w.*-]{1,255}|\[[0-9A-Fa-f:.]{2,45}\]")
_PLACEHOLDER = re.compile(r"\$\{[\w.]{1,255}\}")  # a build placeholder
_RESOURCE = re.compile(r"@(?:[\w.]{1,100}:)?[A-Za-z_]{1,64}/[\w.]{1,255}")  # @type/name: one '/', never a folder
_PARTS = {"name": _IDENTIFIER, "package": _IDENTIFIER, "scheme": _SCHEME, "host": _HOST}
_LINK = ("scheme", "host", "path", "pathPrefix", "pathPattern")
_YML = re.compile(r"(minSdkVersion|targetSdkVersion|versionCode|versionName):")
_YML_BLOCK = {"minSdkVersion": "sdkInfo", "targetSdkVersion": "sdkInfo", "versionCode": "versionInfo",
              "versionName": "versionInfo"}  # where apktool writes each of them
# what may stand before the package declaration of a Java or Kotlin file: space, comments, file annotations
_HEAD = re.compile(r"(?:[\ufeff\s]+|//[^\n]*|/\*[^*]*(?:\*(?!/)[^*]*)*(?:\*/|\Z)|@[^\n]*){1,1000}")
_ANDROID = "{http://schemas.android.com/apk/res/android}"


# ------------------------------------------------------------------------------------------------ text rules
# The same in capture.py and importers.py, which may not import each other (contract 1.2: one rank); a test compares
# the two copies.

# user:password@host without its scheme, which no URL rule sees
_USERPASS = re.compile(r"(?<![\w.%+-])[\w.%+-]{1,64}:[^\s/:@\"'<>]{1,256}@(?=[\w\[])")
# a name and the ':' or '=' after it
_ASSIGNED = re.compile(r"(?<![A-Za-z0-9_.<-])([A-Za-z0-9_.-]{1,200})([\"'\])]{0,3}[^\S\n]{0,4}[:=][^\S\n]{0,4})")
_WORDS = frozenset(("pass", "passcode", "passphrase", "pin", "otp", "sid", "auth", "bearer", "jwt", "pw", "psk", "totp",
                    "creds", "csrf", "sig", "signature", "dbpass", "userpass", "accesskey"))  # names, as whole words
_WORD_PAIRS = frozenset(("accesskey", "signingkey", "encryptionkey"))  # and as two words side by side
_CAMEL = re.compile(r"[A-Z]{1,64}(?![a-z])|[A-Z]?[a-z]{1,64}|[0-9]{1,64}")  # the words of a name
# a path of a computer: a drive, a UNC or device path, a file: URL, a rooted folder of users or of the system
_FOREIGN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z](?::[\\/]|%3[Aa](?:[\\/]|%2[Ff]|%5[Cc]))"
                      r"|\\\\[A-Za-z0-9_.?$-]{1,255}\\"
                      r"|(?<![A-Za-z0-9])file:/{1,3}"
                      r"|(?<![A-Za-z0-9_])Users\\"
                      r"|(?<![\w.])(?:/[A-Za-z]|/mnt/[a-z]|/cygdrive/[a-z]|/usr|/export)?/(?:home|Users|root|var|tmp"
                      r"|private|mnt|opt|srv|Volumes)/")
_PATH_END = re.compile(r"[\"'`<>|\r\n]")
_RUN = re.compile(r"[A-Za-z0-9_-]+")  # where a token can stand in a path segment (abc.json, key:abc, abc=)

class _Long(float):
    """A number too long to be held (a very long one is slow to convert on Python 3.10): a number all the same, with
    its text kept so that nothing is made up in its place."""

    def __new__(cls, text):
        number = super().__new__(cls, 0)
        number.text = text
        return number


def _int(text):
    return int(text) if len(text) <= 30 else _Long(text)


def _float(text):
    return float(text) if len(text) <= 100 else _Long(text)


def credential_name(name):
    """True when a value under this name is a credential: a name of the shared mask (password, token, cookie, ...) or
    one of the short words, as a whole word of the name."""
    words = _CAMEL.findall(name)
    probe = "_".join(words) + '="x"'  # the words alone: an address or a URL in a key is not a credential name
    low = [word.lower() for word in words]
    return jsscan.mask(probe) != probe or any(word in _WORDS for word in low) \
        or any(a + b in _WORD_PAIRS for a, b in zip(low, low[1:]))


def _cut_assigned(text):
    """text with everything after a credential name and ':' or '=' replaced, to the end of its line."""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        for found in _ASSIGNED.finditer(line):
            if found.end() < len(line) and credential_name(found.group(1)):
                lines[i] = line[:found.end()] + "<redacted>"
                break
    return "\n".join(lines)


def hide_assigned(text):
    """_cut_assigned, and with the user and password of a URL written without its scheme replaced."""
    return _cut_assigned(_USERPASS.sub("<redacted>@", text))


def hide_paths(text):
    """text with every absolute path of a computer replaced by <path>, up to the end of its line or quote (a user name
    may hold spaces)."""
    parts, pos = [], 0
    while True:
        m = _FOREIGN.search(text, pos)
        if m is None:
            return "".join(parts) + text[pos:] if parts else text
        end = _PATH_END.search(text, m.end())
        stop = end.start() if end else len(text)
        parts += [text[pos:m.start()], "<path>"]
        pos = stop


def _token(run):
    """A run of 20 or more base64url characters that does not read as words: it holds a digit or strongly mixed case,
    and its pieces (at '-', '_', the humps of camel case and runs of digits) are under 3.5 characters on average. So
    getUserNotificationSettings is a name and a random key is not."""
    if len(run) < 20:
        return False
    letters, upper = sum(c.isalpha() for c in run), sum(c.isupper() for c in run)
    mixed = letters and 4 * min(upper, letters - upper) >= letters
    pieces = _CAMEL.findall(run)
    return bool(mixed or any(c.isdigit() for c in run)) and 2 * sum(map(len, pieces)) < 7 * len(pieces)


def secret_segment(segment):
    """True for a path segment that is or holds a token (a webhook or bot URL is a credential): {id} in a key. Two runs
    of 16 or more side by side are read as one."""
    if len(segment) < 20:
        return False
    runs = _RUN.findall(segment)
    return any(map(_token, runs)) or any(len(a) >= 16 and len(b) >= 16 and _token(a + b) for a, b in zip(runs, runs[1:]))


ROUNDS = 5  # of percent decoding a question is asked through; a text that still changes after them answers yes


def _straight(text):
    """text as it reads: NFKC, format characters (a zero-width space) out."""
    if text.isascii():
        return text
    return "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")


# the ways a text is decoded, round by round: '+' as itself and as a space, each also as it reads
READINGS = tuple((decode, fold) for decode in (unquote, unquote_plus) for fold in (str, _straight))


def views(text):
    """(every form a question is asked on: text as written first, then percent decoded until it stays the same, '+' as
    itself and as a space, each also as it reads (READINGS); True when that ended within ROUNDS). names_machine,
    holds_credential and the search for typed values all ask on these."""
    if "%" not in text and "+" not in text and text.isascii():
        return [text], True
    forms, settled = {text: None}, True
    for decode, fold in READINGS:
        now = text
        for _ in range(ROUNDS + 1):
            again = fold(decode(now))
            if again == now:
                break
            forms[again] = None
            now = again
        else:
            settled = False
    return list(forms), settled


def holds_credential(text, rules=(hide_assigned, jsscan.mask)):
    """True when a rule for credentials finds something in any form of text (views). Asked on a name or segment as
    given, and on every text as it is to be stored."""
    forms, settled = views(text)
    return not settled or any(safety.scrub(v)[1] or any(rule(v) != v for rule in rules) for v in forms)


def hides_credential(text, rules=(hide_assigned,)):
    """True when text holds a credential that only shows once it is decoded. Asked on a sentence before anything is
    taken out of it: a part taken out could be the name that gives the rest away. What the rules see as it is written
    they replace themselves."""
    forms, settled = views(_cut_assigned(safety.scrub(text)[0]))
    return not settled or any(safety.scrub(v)[1] or any(rule(v) != v for rule in rules) for v in forms[1:])


def token_segment(segment):
    """secret_segment in any form of the segment."""
    return any(map(secret_segment, views(segment)[0]))


def held_segment(segment):
    """True for a path segment that may not be stored, in any form: a token, or password=... and the like."""
    if len(segment) < 15 and segment.isascii() and segment.replace("-", "").replace("_", "").replace(".", "").isalnum():
        return False  # too short for every pattern, and nothing in it assigns
    return token_segment(segment) or holds_credential(segment)


# host and path without a scheme: what stands in a sentence or a label as a URL does
_BARE_URL = re.compile(r"(?<![\w.%-])((?:[\w-]{1,63}\.){1,10}[A-Za-z]{2,24}(?::[0-9]{1,5})?)(/[^\s\"'<>`]*)")


def hide_url_tokens(text):
    """text with {id} for each token segment of a URL written without its scheme (and of one with it)."""
    return _BARE_URL.sub(lambda m: m.group(1) + "/".join(
        "{id}" if token_segment(seg) else seg for seg in m.group(2).split("/")), text)


def without_query(rest):
    """What follows '://' of a URL, without its query and fragment, so that a long query does not lose the endpoint.
    Kept whole when an '@' after them could mean that they stand inside the user part."""
    cut = min((i for i in (rest.find("?"), rest.find("#")) if i >= 0), default=-1)
    if cut < 0 or "/" not in rest[:cut] and "@" in rest[cut:]:
        return rest
    return rest[:cut]


def _looks_encoded(text):
    """A long run of the base64 alphabet with upper case, lower case and digits: key material, never a name."""
    return (len(text) >= 40 and all(c.isascii() and (c.isalnum() or c in "+/=") for c in text)
            and any(c.isdigit() for c in text) and any(c.isupper() for c in text) and any(c.islower() for c in text))


# '//host', or a host name before its path, and the slashes after it but one: what follows is also looked at alone,
# since a folder that is not on a drive is not looked for behind a host name
_AUTHORITY = re.compile(r"//[^/\\\s\"'<>`]{1,512}/*(?=/)"
                        r"|(?<![\w.%-])(?:[\w-]{1,63}\.){1,10}[A-Za-z]{2,24}(?::[0-9]{1,5})?/*(?=/)")


def names_machine(text, known):
    """True when a text names a folder of this machine (known: evidence.known_folders), in any form (views), each also
    with the host of every URL taken away."""
    forms, settled = views(text)
    if not settled:
        return True
    for form in forms:
        alone = _AUTHORITY.sub("\n", form)
        if evidence.names_folder(form, known) or alone != form and evidence.names_folder(alone, known):
            return True
    return False


def _hash(text):
    """What is kept of a text only compared with others: its length does not count."""
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=8).digest(), "big") or 1


CUT = "the key was cut; different things may share it"
ALIKE = "{} different things read alike once parts were replaced or cut; this record stands for all of them"
ALIKE_MAX = 1000  # counted up to here


class _Guard:
    """The emitter as a lane uses it. A record any field of which names a folder of this machine is not stored: the
    last word, after each field has been treated by its own rule. A record that stands for several things says so."""

    def __init__(self, em):
        self.em = em
        self.forms = evidence.known_folders(em.target.root, em.target.folders)
        self.refused = 0
        self.stands = {}  # id -> the hashes of what the record stands for
        self.room = 10000

    def __getattr__(self, name):
        return getattr(self.em, name)

    def holds(self, value):
        """True when a string of value, keys included, names a folder of this machine."""
        stack = [value]
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                if names_machine(v, self.forms):
                    return True
            elif isinstance(v, dict):
                stack.extend(v)
                stack.extend(v.values())
            elif isinstance(v, (list, tuple)):
                stack.extend(v)
        return False

    def emit(self, kind, key, claim, was=None, **kwargs):
        """was: the text the key was made of, when parts of it may have been replaced."""
        if self.holds([key, claim] + [kwargs.get(k) for k in ("data", "limitations", "artifact", "path")]):
            self.refused += 1
            return None
        cut = len(key) > evidence.KEY_MAX
        if cut and kwargs.get("coverage", "complete") == "complete":
            kwargs.update(coverage="partial", limitations=list(kwargs.get("limitations", ())) + [CUT])
        made = self.em.emit(kind, key, claim, **kwargs)
        if (cut or was is not None) and made in self.em.records:
            held = self.stands.setdefault(made, set())
            if len(held) < ALIKE_MAX:
                held.add(_hash(key if was is None else was))
            if len(self.stands) > self.room:  # a record the cap of its kind took away never comes back
                self.stands = {k: v for k, v in self.stands.items() if k in self.em.records}
                self.room = 2 * len(self.stands) + 10000
        return made

    def close(self):
        """The last words of a lane: what the records stand for, and how many were not stored."""
        for made, held in self.stands.items():
            record = self.em.records.get(made)
            if record is not None and len(held) > 1:
                record["coverage"] = "partial" if record["coverage"] == "complete" else record["coverage"]
                many = len(held) == ALIKE_MAX
                record["limitations"].append(ALIKE.format(f"{ALIKE_MAX} or more" if many else len(held)))
        self.stands = {}
        if self.refused:
            self.em.note(f"{self.refused} records were not stored: a value names a folder of this computer",
                         force=True)


# ------------------------------------------------------------------------------------------------ text

def _no_files(path):
    """A development server's /@fs/ names a file of its computer: nothing after it is kept."""
    head, sep, _ = path.partition("/@fs/")
    return head + sep + "{rest*}" if sep else path


def _template(path):
    """A URL path as keyed: the shared templating of an observed path (6.3), except that a long segment is {id} only
    when it is a token (or holds a credential): an endpoint written in code keeps its name."""
    path = path.split("#", 1)[0].split("?", 1)[0]
    return "/" + "/".join("{id}" if _ID.fullmatch(seg) or held_segment(seg) else seg
                          for seg in path.split("/") if seg)


def _literal(value):
    """The endpoint of a source literal with its path templated; scheme and host stay."""
    scheme, sep, rest = value.partition("://")
    if not sep:
        return _template(_no_files(value))
    host, slash, path = rest.partition("/")
    return scheme + sep + host + (_template(_no_files(slash + path)) if slash else "")


def _token_spans(text, start, end):
    """(start, end) of the path segments of a quoted literal that are tokens: '*' in the excerpt."""
    raw = text[start + 1:end - 1].split("?", 1)[0].split("#", 1)[0]
    pos = raw.find("://") + 3 if "://" in raw else 0
    pos = raw.find("/", pos)
    out = []
    while pos >= 0:
        stop = raw.find("/", pos + 1)
        segment = raw[pos + 1:stop if stop >= 0 else len(raw)]
        if held_segment(segment):
            out.append((start + 2 + pos, start + 2 + pos + len(segment)))
        pos = stop
    return out


def _url(text):
    """A string that is one http or websocket URL: without user part, query and fragment, id-like segments {id}; the
    web lane's rules through the shared helpers. None when it is not one."""
    scheme, sep, rest = text.partition("://")
    if not sep or scheme.lower() not in ("http", "https", "ws", "wss") or any(c.isspace() for c in text):
        return None
    plain = "http" if scheme.lower() in ("http", "ws") else "https"
    quoted = f'"{plain}://{without_query(rest)}"'
    found = list(jsscan.endpoint_literals(quoted))
    if len(found) != 1 or found[0][:2] != (0, len(quoted)):
        return "<url not stored>"
    try:
        parts = urlsplit(found[0][2])
        parts.port  # noqa: B018 - a port that is not a number: the URL is not what it looks like
        host = keys.url_host(found[0][2])
    except ValueError:
        return "<url not stored>"
    if not host or not all(c.isalnum() or c in ".-_:[]" for c in host):
        return "<url not stored>"
    path = _no_files(parts.path or "/")
    return f"{scheme.lower()}://{host}" + hide_paths(_template(path))


def _route(text):
    """A string that is one route as source code writes it (/api/..., /v1/...), as its template; else None."""
    if not text.startswith("/") or any(c.isspace() for c in text):
        return None
    text = text.split("#", 1)[0].split("?", 1)[0]  # never stored; the values in it would hide the route
    quoted = f'"{text}"'
    found = list(jsscan.endpoint_literals(quoted))
    if len(found) != 1 or found[0][:2] != (0, len(quoted)) or holds_credential(text):
        return None
    return hide_paths(_template(_no_files(found[0][2])))


def hide_free(text):
    """A foreign sentence with what follows a credential hidden, to the end of its line: a flag of a command (-p...,
    --password, -u a:b), Bearer or Basic, or a credential word with ':', '=', ' is ' or a line break."""
    parts, pos, known = [], 0, {}
    for m in _FREE.finditer(text):
        name, mark = m.group(1), m.group(2) or ""
        end = m.end()
        if end <= pos:
            continue
        if name not in known:
            known[name] = credential_name(name)
        if name.startswith("-p") and len(name) > 2:
            end = m.start() + 2
        elif mark and not mark.strip() and "\n" not in mark:  # a space alone: only after a flag or a scheme
            if not (name.startswith("-") and (known[name] or name == "-p") or name in ("Bearer", "bearer", "Basic")
                    or name == "-u" and _PAIR.match(text, end)):
                continue
        elif not (mark and known[name]):
            continue
        stop = text.find("\n", end)
        stop = len(text) if stop < 0 else stop
        if stop > end >= pos:
            parts += [text[pos:end], "<redacted>"]
            pos = stop
    return "".join(parts) + text[pos:]


FREE_RULES = (hide_assigned, jsscan.mask, hide_free)


def free_text(value):
    """A limitation or a question as stored: cleaned, and only its length when it still holds a token, an address or a
    credential, or held one that shows only once it is decoded."""
    if len(value) > STRING_MAX:
        return "<long text not stored>"
    text = safety.scrub(safety.clean_text(value))[0]
    # the query of a URL is never stored: what it holds does not cost the sentence
    asked = hide_free(_EMBEDDED.sub(lambda m: _url(m.group(0)) or m.group(0), text))
    if hides_credential(asked, FREE_RULES):
        return f"<text:{len(value)} chars>"
    out = safety.one_line(clean(hide_free(text)))
    if jsscan.hide_emails(out) != out or any(map(token_segment, _SPLIT.split(out))) \
            or holds_credential(out, FREE_RULES):
        return f"<text:{len(value)} chars>"
    return out


def clean(value):
    """A foreign string as stored. Secrets are found on the whole string before anything is changed or cut."""
    if len(value) > STRING_MAX:
        return "<long text not stored>"
    text = safety.clean_text(value)
    if _looks_encoded(text.strip()):
        return "<encoded text not stored>"
    url = _url(safety.scrub(text)[0])  # a URL alone loses its user part and query by being taken apart
    if url is None:
        text = _EMBEDDED.sub(lambda m: _url(m.group(0)) or m.group(0), safety.scrub(text)[0])
        url = safety.one_line(safety.scrub(jsscan.mask(text))[0])  # mask() covers whole a secret; one line first
        url = hide_url_tokens(hide_paths(url))
    return hide_assigned(url)


def _sentence(value, most, holds):
    """A foreign sentence as stored: free_text, one line, cut; None when it is not text or blank. holds: names a folder
    of this machine; asked on the text as given, before a part of the folder reads {id}, and on what is stored."""
    if not isinstance(value, str):
        return None
    if len(value) <= STRING_MAX and holds(value):
        return "<path>"
    out = free_text(value)[:most].strip()
    return "<path>" if holds(out) else out or None


def _named(value, most, refused):
    """A field that should be a name: kept when it is one, else None, and noted in refused."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and len(value) <= most and _NAME.fullmatch(value) \
            and not holds_credential(value) and not token_segment(value) and not _looks_encoded(value):
        return value
    refused.append(NOT_A_NAME)
    return None


def _secret_name(key):
    """credential_name in any form of the key."""
    return any(map(credential_name, views(key)[0]))


def _words(key):
    return [word.lower() for word in _CAMEL.findall(key)]


def _counted(key, value):
    """True when value may stay under a credential-like key: a number or boolean that counts or times something."""
    if not isinstance(value, (int, float)):
        return False
    words = _words(key)
    return any(w in _COUNT_WORDS for w in words) or bool(words) and words[-1] in _PLURALS


class _Result:
    """A cut copy of a rea normalized_result, as much as data can hold, in the order of the trim (object keys sorted,
    list items in order). No value of unknown meaning is stored as free text: numbers, booleans, null, names, digests,
    addresses and URLs (host and path template) are kept, any other string is its length; under a credential name
    everything is replaced."""

    def __init__(self, budget, room=ROOM, holds=lambda value: False):
        self.budget, self.room = budget, room
        self.holds = holds  # names a folder of this machine
        self.cut = False
        self.replaced = False
        self.dropped = 0      # keys that held a secret
        self.key_open = False  # inside a private-key block that runs over several strings
        self.seen = 0

    def opens_key(self, value):
        """Note a private-key block that begins in this string and does not end in it."""
        spans = safety.pem_spans(value) if "-----BEGIN " in value else []
        if spans and "-----END " not in value[spans[-1][0]:]:
            self.key_open = True

    def text(self, value):
        """A limitation as stored: free text, cleaned (the only place a foreign sentence is kept); None when blank."""
        if len(value) > STRING_MAX:
            self.budget.check_time()
            return "<long text not stored>"
        if self.key_open:
            if "-----END " in value:
                self.key_open = False
            return safety.PLACEHOLDER
        self.opens_key(value)
        return _sentence(value, 300, self.holds)

    def name(self, value):
        """A string of the result as stored: a name, a URL or its length."""
        if len(value) > STRING_MAX:
            self.cut = True
            self.budget.check_time()
            out = "<long text not stored>"
        elif self.key_open:
            if "-----END " in value:
                self.key_open = False
            out = safety.PLACEHOLDER
        else:
            self.opens_key(value)
            out = safety.clean_text(value)
            scrubbed = safety.scrub(out)[0]
            url = _url(scrubbed)
            if self.holds(value):
                out = "<path>"
            elif url is not None:
                out = hide_assigned(url)
            elif _looks_encoded(scrubbed):
                out = "<encoded text not stored>"
            elif _route(scrubbed) is not None:
                out = _route(scrubbed)
            elif _NAME.fullmatch(scrubbed) and hide_assigned(scrubbed) == scrubbed:
                out = scrubbed
            else:
                out = f"<text:{len(value)} chars>"
            # and once more as it is stored: a template joins what stood apart
            if self.holds(out):
                out = "<path>"
            elif holds_credential(out):
                out = f"<text:{len(value)} chars>"
        if out != value:
            self.replaced = True
        return out

    def walk(self, v, depth=0, headed=False, listed=False):
        """headed: v stands under headers or cookies; listed: it is an item of a list."""
        self.seen += 1
        if not self.seen % 64:
            self.budget.check_time()
        if isinstance(v, str):
            out = self.name(v)
            if len(out) > max(self.room, 0):
                self.cut = True
                out = safety.final(out[:max(self.room, 0)])
            self.room -= len(out) + 3
            return out
        if isinstance(v, (dict, list)):
            if depth >= DEPTH_MAX:
                self.cut = True
                return "..."
            self.room -= 2
            if isinstance(v, list):
                out = []
                pair = len(v) == 2
                before = None
                for i, item in enumerate(v):
                    if self.room <= 0:
                        self.cut = True
                        break
                    flagged = isinstance(before, str) and len(before) <= 200 and not any(map(str.isspace, before)) \
                        and (before in _FLAGS or (pair or before.startswith("-")) and _secret_name(before))
                    before = item
                    # under headers every value is hidden; of a [name, value] pair in the list, the name stays
                    if item is not None and not isinstance(item, bool) and (flagged or headed and not (
                            isinstance(item, (dict, list)) or listed and pair and not i)):
                        out.append("<redacted>")
                        self.replaced = True
                        self.room -= 12
                        continue
                    out.append(self.walk(item, depth + 1, headed, True))
                return out
            return self.object(v, depth, headed)
        self.room -= 8
        if isinstance(v, _Long):
            self.replaced = True
            return f"<number:{sum(c.isdigit() for c in v.text)} digits>"
        return v

    def object(self, v, depth, headed):
        named = paired = False
        for i, (key, value) in enumerate(v.items()):
            if not i % 1024:
                self.budget.check_time()
            low = key.lower() if len(key) <= 8 else ""
            paired = paired or low in _VALUES
            named = named or low in _NAMERS and isinstance(value, str) and _secret_name(value[:200])
        out, repeats = {}, {}
        for i, key in enumerate(sorted(v)):
            if not i % 64:
                self.budget.check_time()
            if self.room <= 0:
                self.cut = True
                break
            if len(key) > 200:
                self.cut = True
                continue
            if self.key_open or safety.scrub(safety.clean_text(key))[1]:
                self.opens_key(key)
                self.dropped += 1
                continue
            name = plain = self.name(key)
            while name in out:  # two keys of one length: both are kept
                repeats[plain] = repeats.get(plain, 1) + 1
                name = f"{plain}#{repeats[plain]}"
            self.room -= len(name) + 4
            value = v[key]
            low, inside = key.lower(), any(w in _HEADERS for w in _words(key))
            hidden = _secret_name(key) or (low in _VALUES and named) or not isinstance(value, (dict, list)) and (
                headed and not (paired and low in _NAMERS) or inside and low not in _NAMERS)
            if hidden and value is not None and not _counted(key, value):
                out[name] = "<redacted>"
                self.replaced = True
                self.room -= 12
                continue
            out[name] = self.walk(value, depth + 1, headed or inside)
        return out


def _compact(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ------------------------------------------------------------------------------------------------ files

def _found(em, text):
    """The names of the secrets of a text, one per match. A large text is taken in pieces, each ending at a quote or a
    comma (no pattern holds one) where there is one near."""
    names, start = [], 0
    while True:
        em.budget.check_time()
        end = start + PIECE
        if end < len(text):
            cuts = [i for i in (text.find('"', end, end + 65536), text.find(",", end, end + 65536)) if i >= 0]
            end = min(cuts, default=end)
        names += safety.scrub(text[start:end])[1]
        if end >= len(text):
            return names
        start = end


def _secrets(em, rel, text, digest, pieces=()):
    """One secret.embedded per pattern of a file (6.2), before anything else is made of the file."""
    found, inside = [], []
    try:
        found = _found(em, text)
        for piece in pieces:
            inside += _found(em, piece)
    finally:  # what was found is stored even when the time runs out here
        for name in sorted(set(found) | set(inside)):
            em.emit("secret.embedded", f"{name}@{rel}", f"A credential-like string ({name}) is embedded in {rel}.",
                    path=rel, digest=digest, data={"count": max(found.count(name), inside.count(name))})


class _Lane:
    def __init__(self, name, kinds, formats):
        self.LANE, self.KINDS, self.FORMATS = name, kinds, formats
        self.BY = f"import:{name}"


# ------------------------------------------------------------------------------------------------ rea

def _bundle(data):
    """(document, text, replaced) of a rea bundle's bytes, or None when they are not one."""
    try:
        text, replaced = safety.decode_text(data)
        doc = json.loads(text, parse_int=_int, parse_float=_float)
    except (safety.Skip, ValueError, RecursionError):
        return None
    if not (isinstance(doc, dict) and isinstance(doc.get("records"), list) and type(doc.get("evidence_format")) is int):
        return None
    return doc, text, replaced


def _strings(value, budget):
    stack, n = [value], 0
    while stack:
        v = stack.pop()
        n += 1
        if not n % 4096:
            budget.check_time()
        if isinstance(v, str):
            yield v
        elif isinstance(v, dict):
            stack.extend(v)
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)


def _bare(name):
    """True for a name emit takes as artifact (6.3 G3); a path is refused, never cut to its last part."""
    return (0 < len(name) <= 255 and name not in (".", "..") and "/" not in name and "\\" not in name
            and not re.match(r"[A-Za-z]:", name) and bool(name.strip()))


def _relative(path, holds):
    """A location's path as source.path, or None when it does not name a member inside the artifact."""
    p = path.replace("\\", "/")
    if not p.strip() or len(p) > 1024 or p.startswith("/") or re.match(r"[A-Za-z]:", p) or "://" in p:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in p) or ".." in p.split("/"):
        return None
    if holds_credential(safety.clean_text(p)) or holds(p):
        return None
    return safety.clean_text(p)


def _numbered(seen, kind, key, counts):
    """key, or key#2, #3, ... when a record of its kind has it already, in bundle order: without the number they would
    be one record wherever the claim is not part of the id."""
    base = key[:evidence.KEY_MAX]
    n = seen.get((kind, base), 0)
    while True:  # counts on from the last number given for this key; a key of the bundle may look numbered
        n += 1
        out = key if n == 1 else f"{base[:evidence.KEY_MAX - len(str(n)) - 1]}#{n}"
        if (kind, out[:evidence.KEY_MAX], None) not in seen:
            break
    seen[(kind, base)] = n
    seen[(kind, out[:evidence.KEY_MAX], None)] = True
    counts["repeats"] += n > 1
    return out


class _Rea(_Lane):
    def __init__(self):
        super().__init__("rea", {"rea.<operation>": "a record of a rea evidence bundle",
                                 "rea.unknown": "an open question of a rea bundle",
                                 "secret.embedded": "a credential-like string embedded in a file"},
                         "a rea evidence bundle: a JSON object with \"records\" and \"evidence_format\", at most "
                         "16 MiB and 2,000,000 '[' and '{' together")
        self._cache = None  # (sha256 of the bytes, what _bundle gave): detect and run parse the file once
        self._parsed = 0.0  # the seconds that parse took, before the study's clock started

    def _read(self, data):
        key = hashlib.sha256(data).digest()
        if self._cache is None or self._cache[0] != key:
            if data.count(b"[") + data.count(b"{") > BRACKETS_MAX:  # counted in strings too: the safe side
                return None
            started = time.monotonic()
            self._cache = (key, _bundle(data))
            self._parsed = time.monotonic() - started
        return self._cache[1]

    def detect(self, path):
        self._parsed = 0.0
        try:
            data = safety.read_file(path, min(REA_MAX, safety.LIMITS["reaBundleBytes"]), safety.Budget())
        except (safety.Skip, safety.Stop, OSError):
            return False
        return self._read(data) is not None

    def run(self, target, em, opts):
        em = _Guard(em)
        em.budget.started -= self._parsed  # the time limit includes the parse that detection did
        self._parsed = 0.0
        try:
            data = target.read(".", min(REA_MAX, em.budget.limits["reaBundleBytes"]))
            found = self._read(data)
            em.budget.check_time()
        finally:
            self._cache = None
        if found is None:
            em.skip(".", "malformed", "the bundle changed while it was studied")
            return
        doc, text, replaced = found
        digest = target.digest_of(".", data)
        _secrets(em, ".", text, digest, _strings(doc, em.budget))
        if doc["evidence_format"] not in (1, 2):
            em.note(f"unrecognised evidence_format {doc['evidence_format']}", force=True)
        counts = {"records": 0, "unknowns": 0, "keys": 0, "links": 0, "names": 0, "repeats": 0}
        try:
            self._records(em, doc["records"], [safety.UTF8_NOTE] if replaced else [], counts)
            self._unknowns(em, doc.get("unknowns"), digest, [safety.UTF8_NOTE] if replaced else [], counts)
        finally:
            for name, text_ in (("records", "{} records of the bundle were not understood and were skipped"),
                                ("unknowns", "{} unknowns of the bundle were not understood and were skipped"),
                                ("names", "{} records were skipped: their operation is not a name that can be stored"),
                                ("keys", "{} keys of results held a credential-like string or repeated another and "
                                         "were not recorded"),
                                ("links", "{} records had more links than are kept"),
                                ("repeats", "{} records or unknowns repeat the key of an earlier one and carry a "
                                            "number")):
                if counts[name]:
                    em.note(text_.format(counts[name]), force=True)
            em.close()

    def _record(self, em, record, counts):
        """The emit arguments of one record, without links; None when it is not understood."""
        if not isinstance(record, dict):
            return None
        operation, subject = record.get("operation"), record.get("subject")
        if not (isinstance(operation, str) and operation.strip() and isinstance(subject, dict)):
            return None
        name = subject.get("name")
        if not (isinstance(name, str) and _bare(name)):
            return None
        operation = _named(operation.strip(), 80, [])
        if operation is None:
            counts["names"] += 1
            return False
        name = safety.clean_text(name)
        encoded = hides_credential(name)
        name = hide_assigned(jsscan.hide_emails(safety.scrub(jsscan.mask(name))[0]))
        if encoded or holds_credential(name):
            name = "<name not stored>"
        identity = subject.get("identity")
        sha = identity.get("sha256") if isinstance(identity, dict) else None
        digest = "sha256:" + sha.lower() if isinstance(sha, str) and _HEX64.fullmatch(sha) else None

        lims, refused = [], []
        path = offset = address = rendered = None
        locations = record.get("locations")
        for i, location in enumerate(locations if isinstance(locations, list) else []):
            if not i % 1024:
                em.budget.check_time()
            if not isinstance(location, dict):
                continue
            kind = location.get("kind")
            shown = None
            if kind == "artifact-path" and isinstance(location.get("path"), str):
                shown = _relative(location["path"], em.holds)
                if shown is None:
                    if "a location path was not a path inside the artifact; not stored" not in lims:
                        lims.append("a location path was not a path inside the artifact; not stored")
                elif path is None:
                    path = shown
            elif kind == "file-offset" and type(location.get("offset")) is int and location["offset"] >= 0:
                shown = str(location["offset"])
                offset = location["offset"] if offset is None else offset
            elif kind == "address":
                value = location.get("address")
                shown = str(value) if type(value) is int else _named(value, 80, refused)
                address = shown if address is None else address
            if i == 0:
                rendered = shown

        confidence = record.get("confidence")
        basis = confidence if confidence in ("observed", "derived", "inferred") else "inferred"
        provider = record.get("provider")
        provider = provider if isinstance(provider, dict) else {}
        meta = {"id": _named(record.get("evidence_id"), 80, refused), "operation": operation,
                "authority": _named(record.get("authority"), 80, refused),
                "provider": " ".join(x for x in (_named(provider.get("name"), 80, refused),
                                                 _named(provider.get("version"), 40, refused)) if x) or None}
        if refused:
            lims.append(NOT_A_NAME)
        room = ROOM
        while True:
            result = _Result(em.budget, room, em.holds)
            body = {"rea": meta, "result": result.walk(record.get("normalized_result"))}
            if address is not None:
                body["address"] = address
            if len(canonical_json(body)) <= evidence.DATA_MAX:
                break
            room //= 2  # ends: with no room the result is empty
        counts["keys"] += result.dropped

        listed = record.get("limitations")
        kept, block = [], _Result(em.budget, holds=em.holds)  # a key block may run over several limitations
        for i, x in enumerate(listed if isinstance(listed, list) else []):
            if len(kept) >= LIMITATIONS_MAX:
                kept.append(f"{len(listed) - i} more rea limitations not kept")
                break
            em.budget.check_time()
            x = block.text(x) if isinstance(x, str) else None
            if x:
                kept.append(x)
        claim = f"rea {operation} on {name}: {_compact(body['result'])}"
        if result.replaced:
            lims.append(REPLACED)
        return {"kind": "rea." + core.slug(operation), "key": f"{operation}:{rendered or name}", "claim": claim[:1000],
                "basis": basis, "artifact": name, "path": path, "offset": offset, "digest": digest, "data": body,
                "limitations": kept + [NOTE] + lims + ([evidence.DATA_TRIMMED] if result.cut else [])}

    def _records(self, em, records, extra, counts):
        """Two passes: every record is emitted, then linked to the records that were stored."""
        keys, ids, linked = {}, {}, []  # our keys so far; rea id -> our id; (our id, what the record links to)
        try:
            for i, record in enumerate(records):
                em.budget.check_time()
                args = self._record(em, record, counts)
                if not args:
                    if args is None:
                        counts["records"] += 1
                    em.skip(f"records[{i}]", "malformed")
                    continue
                key = _numbered(keys, args["kind"], args["key"], counts)
                made = em.emit(args["kind"], key, args["claim"], path=args["path"], digest=args["digest"],
                               basis=args["basis"], offset=args["offset"], artifact=args["artifact"],
                               data=args["data"], limitations=args["limitations"] + extra, coverage="unknown")
                if made is None:
                    continue
                own = record.get("evidence_id")
                if isinstance(own, str):
                    ids.setdefault(own, made)
                if record.get("evidence_links") is not None:
                    linked.append((made, record["evidence_links"]))
        finally:  # a Stop too: what was stored is linked among itself
            self._link(em, linked, ids, counts)

    def _link(self, em, linked, ids, counts):
        """The emitter takes a record's links with the record, before it can be known which records are stored (one is
        refused when it names a folder of this machine); so they are set here, on the records it holds. A record the
        cap of its kind removes when the study ends is the engine's."""
        ids = {own: made for own, made in ids.items() if made in em.records}
        for made, listed in linked:
            record = em.records.get(made)
            if record is None:
                continue
            links, dropped = self._links(listed, ids, counts)
            record["links"] = links
            record["limitations"] += [x for x in dropped if x not in record["limitations"]]

    def _links(self, listed, ids, counts):
        """(our ids, limitations) of a record's evidence_links (the second pass)."""
        if not isinstance(listed, list):
            return [], [BAD_LINK]
        links, dropped, more, gone = {}, {}, 0, 0
        for entry in listed:  # in memory already: bounded by the file, and run when the time is up too
            if isinstance(entry, dict):
                entry = entry.get("evidence_id")
            if not isinstance(entry, str):
                dropped[BAD_LINK] = None
            elif entry not in ids:
                gone += 1  # counted, never stored as text: it may be anything
            elif len(links) < LINKS_MAX or ids[entry] in links:
                links[ids[entry]] = None
            else:
                more += 1
        if gone:
            dropped[DROPPED.format(gone)] = None
        if more:
            counts["links"] += 1
            dropped[f"more than {LINKS_MAX} links; the rest dropped"] = None
        return list(links), list(dropped)

    def _unknowns(self, em, unknowns, digest, extra, counts):
        if unknowns is None:
            return
        if not isinstance(unknowns, list):
            counts["unknowns"] += 1
            em.skip("unknowns", "malformed")
            return
        keys = {}
        for i, unknown in enumerate(unknowns):
            em.budget.check_time()
            item = unknown if isinstance(unknown, dict) else {}
            key, question = _sentence(item.get("unknown_id"), 200, em.holds), \
                _sentence(item.get("question"), 1000, em.holds)
            if not key or not question:
                counts["unknowns"] += 1
                em.skip(f"unknowns[{i}]", "malformed")
                continue
            key = _numbered(keys, "rea.unknown", key, counts)
            refused = []
            data = {name: _named(item.get(name), 40, refused) for name in ("severity", "status")}
            em.emit("rea.unknown", key, question, path=".", digest=digest, basis="inferred", data=data,
                    limitations=[NOTE] + extra + refused[:1], coverage="unknown")


# ------------------------------------------------------------------------------------------------ Android folders

def _listing(path):
    """{name: path} of a folder's entries that are not links."""
    try:
        with os.scandir(path) as entries:
            return {e.name: e.path for e in entries if not safety.is_link(e.path)}
    except OSError:
        return {}


def _folder(path):
    return path is not None and os.path.isdir(path)


def _file(path):
    return path is not None and os.path.isfile(path)


def _modules(path, budget=None):
    """The module folders of an export-gradle layout: <module>/src/main/AndroidManifest.xml."""
    out = []
    for name, sub in sorted(_listing(path).items()):
        if budget is not None:
            budget.check_time()
        main = _listing(_listing(sub).get("src", "")).get("main")
        if main and _file(_listing(main).get("AndroidManifest.xml")):
            out.append(name)
    return out


class _Android(_Lane):
    """The parts JADX and apktool output share: a text manifest, code scanned for endpoint literals and packages."""

    def __init__(self, name, formats):
        super().__init__(name, dict({k: k.split(".")[1] for k in (
            "mobile.package", "mobile.permission", "mobile.screen", "mobile.service", "mobile.deeplink",
            "mobile.setting", "mobile.endpoint", "mobile.sdk")},
            **{"secret.embedded": "a credential-like string embedded in a file"}), formats)

    def run(self, target, em, opts):
        em = _Guard(em)
        state = {"packages": {}, "binary": 0, "too-large": 0, "other": 0, "literals": 0, "escaped": 0, "folder": 0, "partial": False,
                 "strings": None, "literals_of": {}, "endpoints": {}, "uncompared": 0}
        # literals_of: hash of a key -> hash of the one literal behind it, 0 for several; endpoints: record id -> hash
        finished = False
        try:
            self.scan(target, em, state)
            finished = True
        finally:
            for reason in ("binary", "too-large", "other"):
                if state[reason]:
                    em.note(f"{state[reason]} files were not read ({'unreadable' if reason == 'other' else reason})",
                            force=True)
            if state["literals"]:
                em.note(f"{state['literals']} literals or names held a credential-like string and were not recorded",
                        force=True)
            if state["folder"]:
                em.note(f"{state['folder']} endpoints named a folder of this machine and were not recorded", force=True)
            if state["escaped"]:
                em.note(f"{state['escaped']} literals with an escape were not read as endpoints", force=True)
            if state["uncompared"]:
                em.note(f"more than {TRACKED_MAX} different endpoints: for {state['uncompared']} more (counted in each "
                        "file) it is not known whether several literals share their key", force=True)
            if state["strings"] is not None:
                em.note(f"res/values/strings.xml holds {state['strings']} strings (counted only; no text stored)")
            if not finished:
                em.note(STOPPED, force=True)
            self.sdks(em, state, finished)
            self.shared(em, state)
            em.close()

    def shared(self, em, state):
        """An endpoint under whose key two different literals of the source fall says so: the key shows neither."""
        for made, key in state["endpoints"].items():
            record = em.records.get(made)
            behind = state["literals_of"].get(key)
            if record is not None and not behind:
                record["coverage"] = "partial"
                record["limitations"].append(UNCOMPARED if behind is None else SHARED)

    def track(self, state, key, literal):
        """Note the literal behind a key. Of both only hashes are kept, and no more than TRACKED_MAX."""
        of, key, literal = state["literals_of"], _hash(key), _hash(literal.rstrip("/"))
        if key in of:
            if of[key] != literal:
                of[key] = 0
        elif len(of) < TRACKED_MAX:
            of[key] = literal

    def judge(self, em, value):
        """(the key of a literal, None), or (None, what it is counted as) when it is not stored. Each question is
        asked on the literal as it is written and on its key."""
        if holds_credential(value):
            return None, "literals"
        key = _literal(value)
        for text in {value: None, key: None}:  # mostly the same
            _, sep, rest = text.partition("://")
            if em.holds([text, "/" + rest.partition("/")[2]] if sep else text):
                return None, "folder"
        return key, None

    def sdks(self, em, state, finished):
        partial = not finished or state["partial"] or bool(em.coverage["skipped"])  # anything not read
        for prefix in sorted(state["packages"]):
            em.emit("mobile.sdk", prefix, f"The app holds classes of the package {prefix}.", path=None, digest=None,
                    data={"classes": state["packages"][prefix]}, limitations=(BY_TOOL[self.LANE],),
                    coverage="partial" if partial else "complete")

    def read(self, target, em, rel, state):
        """(text, digest, replaced) of one text file, its secrets reported; None when it was skipped."""
        em.budget.check_time()
        try:
            data = target.read(rel, em.budget.limits["textBytes"])
            text, replaced = safety.decode_text(data)
        except safety.Skip as e:
            state[e.reason if e.reason in ("binary", "too-large") else "other"] += 1
            em.skip(rel, e.reason, e.note)
            return None
        digest = target.digest_of(rel, data)
        _secrets(em, rel, text, digest)
        return text, digest, replaced

    def count_package(self, state, package):
        for prefix in SDK_PREFIXES:
            if package == prefix or package.startswith(prefix + "/"):
                state["packages"][prefix] = state["packages"].get(prefix, 0) + 1

    def endpoints(self, em, rel, text, digest, replaced, state, wanted=None):
        """mobile.endpoint of the quoted literals of a source file, the first of each in the file (the first outside a
        comment when there is one). wanted: a smali file, where only those literals count."""
        comments, escaped = [], []  # spans of comments; (start, end, decoded) of literals written with an escape
        read = {}  # such a literal -> what _escaped_literal gave: a file may hold one many thousand times
        if "\\" in text or wanted is None and ("//" in text or "/*" in text):
            for i, m in enumerate((_TOKEN if wanted is None else _STRING).finditer(text)):
                if not i % 4096:
                    em.budget.check_time()
                token = m.group(0)
                if token[0] == "/":
                    comments.append(m.span())
                elif token[0] == '"' and "\\" in token and len(token) <= 4096 \
                        and (wanted is None or wanted(text, m.start())):
                    if token not in read:
                        counted = state["literals"], state["escaped"]
                        literal = _escaped_literal(token[1:-1], state)
                        read[token] = literal, state["literals"] - counted[0], state["escaped"] - counted[1]
                    else:
                        literal, held, unread = read[token]
                        state["literals"] += held
                        state["escaped"] += unread
                    if literal is not None:
                        escaped.append((m.start(), m.end(), literal))
        starts = [s for s, _ in comments]
        spans = None
        found, judged = {}, {}  # key -> its first place; literal -> what judge said: a file may hold one many times
        literals = ((s, e, v, False) for s, e, v in jsscan.endpoint_literals(text))
        if escaped:
            literals = heapq.merge(literals, ((s, e, v, True) for s, e, v in escaped), key=lambda x: x[0])
        for i, (start, end, value, decoded) in enumerate(literals):
            if not i % 256:
                em.budget.check_time()
            done = judged.get(value)
            if done is not None and done[0] is not None and not found[done[0]][2]:
                # already found outside a comment: nothing more to learn
                continue
            if text[start] != '"' or (wanted is not None and not wanted(text, start)):
                continue
            if spans is None:
                # the password of a URL is in the user part, which the literal has lost already
                spans = [s for s in safety.Prepared(text).secret_spans() if s[2] != "url-password"]
                ends = [e for _, e, _ in spans]
            k = _first_after(ends, start)
            if k < len(spans) and spans[k][0] < end:
                state["literals"] += 1
                continue
            if done is None:
                done = judged[value] = self.judge(em, value)
                if done[0] is not None:
                    self.track(state, done[0], value)
            key, counted = done
            if key is None:
                state[counted] += 1
                continue
            commented = bisect.bisect_right(starts, start) - 1
            commented = commented >= 0 and start < comments[commented][1]
            if key not in found or found[key][2] and not commented:
                appended = wanted is None and _APPEND.match(text, end) is not None
                found[key] = (start, end, commented, appended, decoded)
        if not found:
            return
        hide = []
        for start, end, _, _, decoded in found.values():
            # an escaped literal is shown as '*': what hides a query does not read it
            hide += [(start + 1, end - 1)] if decoded else _token_spans(text, start, end)
        em.text(rel, jsscan.excerpt_copy(text, [(f[0], f[1]) for f in found.values()], hide=hide))
        lines = _line_index(text)
        base = [BY_TOOL[self.LANE]] + ([safety.UTF8_NOTE] if replaced else [])
        for value, (start, _, commented, appended, _) in found.items():
            em.budget.check_time()
            lims = base + ([COMMENTED] if commented else []) + ([APPENDED] if appended else [])
            made = em.emit("mobile.endpoint", value, f"The code holds the endpoint {value}.", path=rel, digest=digest,
                    line=_line_of(lines, start), col=start, data={"from": "source"}, limitations=lims,
                    coverage="partial" if replaced or commented or appended else "complete")
            key = _hash(value)
            state["uncompared"] += key not in state["literals_of"]
            if made in em.records:  # past the cap of its kind it is not
                state["endpoints"][made] = key
        if len(state["endpoints"]) > 4 * em.budget.limits["evidencePerKind"]:
            state["endpoints"] = {k: v for k, v in state["endpoints"].items() if k in em.records}

    def manifest(self, target, em, rel, state, fill=None, partly=False):
        found = self.read(target, em, rel, state)
        if found is None:
            return
        text, digest, replaced = found
        head = text.lstrip("\ufeff").lstrip()
        if not head:
            em.skip(rel, "malformed", "an empty AndroidManifest.xml")
            return
        if not head.startswith(("<?xml", "<manifest")):
            em.skip(rel, "unsupported", "an AndroidManifest.xml that is not text XML")
            return
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            em.skip(rel, "malformed", DOCTYPE)
            return
        try:
            root = xml.etree.ElementTree.fromstring(text.encode("utf-8"))
        except safety.PARSE_ERRORS + (LookupError,):
            em.skip(rel, "malformed", "an AndroidManifest.xml that does not parse")
            return
        lims = [BY_TOOL[self.LANE]] + ([safety.UTF8_NOTE] if replaced else [])
        _facts(em, root, rel, digest, self.BY, lims, replaced, fill or {}, partly)


def _line_index(text):
    breaks, i = [], text.find("\n")
    while i >= 0:
        breaks.append(i)
        i = text.find("\n", i + 1)
    return breaks


def _line_of(breaks, offset):
    return _first_after(breaks, offset - 1) + 1


def _first_after(ordered, value):
    """The index of the first item of a sorted list that is greater than value."""
    low, high = 0, len(ordered)
    while low < high:
        mid = (low + high) // 2
        if ordered[mid] <= value:
            low = mid + 1
        else:
            high = mid
    return low


# attributes of a <data> element that narrow a link and are in no key
_NARROWING = tuple("{http://schemas.android.com/apk/res/android}" + x
                   for x in ("port", "pathSuffix", "pathAdvancedPattern", "mimeType"))
# the elements engine.manifest_facts reads, by parent
_CHILDREN = {"manifest": ("uses-sdk", "uses-permission", "application"),
             "application": ("activity", "activity-alias", "service", "receiver", "provider"),
             "activity": ("intent-filter",), "activity-alias": ("intent-filter",), "service": ("intent-filter",),
             "receiver": ("intent-filter",), "provider": ("intent-filter",),
             "intent-filter": ("action", "category", "data")}
_ATTRS = ("package", "versionName", "versionCode", "minSdkVersion", "targetSdkVersion", "name", "exported",
          "autoVerify", "scheme", "host", "path", "pathPrefix", "pathPattern") + engine.SETTINGS


def _local(name):
    return name.split("}", 1)[-1]


class _Marked:
    """The emitter as manifest_facts sees it when the text was damaged or values were left out: partial records, and
    one more limitation on the records of the kinds named."""

    def __init__(self, em, coverage, extra):
        self.em, self.coverage, self.extra = em, coverage, extra

    def emit(self, kind, *args, **kwargs):
        coverage = self.coverage
        if kind in self.extra:
            coverage, kwargs["limitations"] = "partial", list(kwargs["limitations"]) + [self.extra[kind]]
        return self.em.emit(kind, *args, coverage=coverage, **kwargs)


def _value(name, value, left, holds):
    """An attribute value as manifest_facts may take it; None when it is left out (counted)."""
    if len(value) > VALUE_MAX:
        left["long"] += 1
        return None
    if safety.scrub(safety.clean_text(value))[1]:
        left["secret"] += 1
        return None
    if holds(value):
        left["url"] += 1  # a folder of this machine
        return None
    route = name in ("path", "pathPrefix", "pathPattern")
    if name == "host":
        value = value.rsplit("@", 1)[-1]
    if route and ("://" in value or value.startswith("//")):
        left["url"] += 1  # a whole URL where a path belongs
        return None
    if route:
        value = jsscan.path_of(value.split("#", 1)[0].split("?", 1)[0])
    value = safety.clean_text(value)
    rule = _PARTS.get(name)
    # a component or package name is never a resource reference: the engine writes it into a longer key
    also = (_PLACEHOLDER,) if name in ("name", "package") else (_PLACEHOLDER, _RESOURCE)
    if rule is not None and value and not (rule.fullmatch(value) or any(r.fullmatch(value) for r in also)):
        left["url"] += 1  # a URL, an address or a password where a name belongs
        return None
    value = jsscan.hide_emails(value, "{id}")
    if holds_credential(value):  # password=..., a query value, the user part of a URL
        left["secret"] += 1
        return None
    if holds(value):
        left["url"] += 1
        return None
    # a deep link's /home/... is a route of the app; anywhere else it is a path of the computer
    return value if route and value.startswith("/") else hide_paths(value)


def _node(element, em, left):
    """(name, attrs, children) of an element with only what manifest_facts reads (manifest, application, component,
    intent filter, data: no deeper)."""
    name = _local(element.tag)
    attrs = {}
    for key, value in element.attrib.items():
        if name == "data" and key in _NARROWING:
            attrs["narrowed"] = True
        # only the Android namespace says anything about the app (tools: and the like do not); package has none
        if key.startswith(_ANDROID):
            key = key[len(_ANDROID):]
        elif not (key == "package" and name == "manifest"):
            continue
        if key in _ATTRS:
            value = _value(key, value, left, em.holds)
            if value is not None:
                attrs[key] = value
            elif name == "data" and key in _LINK and key != "scheme":  # without a scheme the links are only fewer
                attrs["unsound"] = True
    children = []
    for i, child in enumerate(element):
        if not i % 512:
            em.budget.check_time()
        if isinstance(child.tag, str) and _local(child.tag) in _CHILDREN.get(name, ()):
            children.append(_node(child, em, left))
    return name, attrs, children


def _bounded_links(node, total, left):
    """The data elements of an intent filter cut so scheme x host x path stays small: the engine writes one key for
    each combination."""
    name, attrs, children = node
    if any(c[0] == "data" and c[1].get("unsound") for c in children):
        # without the part left out the filter would declare a wider link than the app does
        children = [c for c in children if c[0] != "data"]
    schemes = hosts = paths = 0
    kept = []
    for child in children:
        if child[0] != "data":
            kept.append(child)
            continue
        a = child[1]
        s = schemes + bool(a.get("scheme"))
        h = hosts + bool(a.get("host"))
        p = paths + sum(bool(a.get(k)) for k in ("path", "pathPrefix", "pathPattern"))
        size = s * max(h, 1) * max(p, 1)
        if size > LINK_PRODUCT or total[0] + size > LINK_TOTAL:
            left["links"] += 1
            break
        schemes, hosts, paths = s, h, p
        kept.append(child)
    total[0] += schemes * max(hosts, 1) * max(paths, 1)
    return name, attrs, kept


def _flatten(node, depth, out):
    out.append((depth, node[0], node[1]))
    for child in node[2]:
        _flatten(child, depth + 1, out)


def _facts(em, root, rel, digest, by, lims, replaced, fill, partly):
    """engine.manifest_facts over a parsed manifest, in pieces so the time limit is looked at between them."""
    if _local(root.tag) != "manifest":
        em.skip(rel, "unsupported", "an XML file that is not an Android manifest")
        return
    left = {"long": 0, "secret": 0, "links": 0, "url": 0}
    _, attrs, children = _node(root, em, left)
    for key in ("versionName", "versionCode"):
        if key in fill and attrs.get(key) is None:
            attrs[key] = fill[key]
    sdk = next((c[1] for c in children if c[0] == "uses-sdk"), {})
    for key in ("minSdkVersion", "targetSdkVersion"):
        if key in fill and sdk.get(key) is None:
            sdk[key] = fill[key]
    total = [0]
    chunks = []
    permissions = [c for c in children if c[0] == "uses-permission"]
    for i in range(0, len(permissions), 100):
        chunks.append(permissions[i:i + 100])
    narrowed = []  # components whose links are wider in the keys than in the app, apart and after the others
    for app in (c for c in children if c[0] == "application"):
        components = []
        for comp in app[2]:
            narrow = any(c[1].get("narrowed") for f in comp[2] for c in f[2])
            item = (comp[0], comp[1], [_bounded_links(f, total, left) for f in comp[2]])
            if narrow:
                narrowed.append([("application", app[1], [item])])
            else:
                components.append(item)
        for i in range(0, max(len(components), 1), 50):
            chunks.append([("application", app[1], components[i:i + 50])])
    lims, cut = list(lims), any(left.values())
    if cut:
        lims.append("some values of the manifest were not read")
        em.note("some values of a manifest were not read: too long, holding a credential-like string, naming a "
                "folder of this machine, not the name or link part they stand for, or too many link combinations",
                force=True)
    extra = {"mobile.package": YML_PARTLY} if partly else {}
    coverage = "partial" if replaced or cut else "complete"
    for chunk, more in [(c, {}) for c in chunks or [[]]] + [(c, {"mobile.deeplink": NARROWED}) for c in narrowed]:
        em.budget.check_time()
        elements = []
        _flatten(("manifest", attrs, [("uses-sdk", sdk, [])] + chunk), 0, elements)
        engine.manifest_facts(elements, _Marked(em, coverage, dict(extra, **more)), path=rel, digest=digest, by=by,
                              limitations=lims)


class _Jadx(_Android):
    def __init__(self):
        super().__init__("jadx", "a JADX output folder (resources/AndroidManifest.xml or sources/, or the "
                                 "--export-gradle layout <module>/src/main/AndroidManifest.xml)")

    def detect(self, path):
        if not path.is_dir():
            return False
        top = _listing(path)
        resources = _listing(top.get("resources", ""))
        if _folder(top.get("sources")) or _file(resources.get("AndroidManifest.xml")):
            return True
        try:
            return bool(_modules(path, safety.Budget()))  # one look into every folder: under the time limit
        except safety.Stop:
            return False

    def scan(self, target, em, state):
        top = _listing(target.path)
        manifest = _file(_listing(top.get("resources", "")).get("AndroidManifest.xml"))
        sources = _folder(top.get("sources"))
        modules = _modules(target.path, em.budget)
        manifests, plain = [], False
        if manifest or sources or not modules:
            if manifest:
                manifests.append("resources/AndroidManifest.xml")
            else:
                em.missing("resources/AndroidManifest.xml")
            if sources:
                plain = True
            else:
                em.missing("sources/")
        for name in modules:
            manifests.append(f"{name}/src/main/AndroidManifest.xml")
            main = _listing(_listing(_listing(top[name]).get("src", "")).get("main", ""))
            if not (_folder(main.get("java")) or _folder(main.get("kotlin"))):
                em.missing(f"{name}/src/main/java/")
        modules, manifests = set(modules), set(manifests)
        for rel in target.files():
            module, _, below = rel.partition("/")
            if rel in manifests:
                self.manifest(target, em, rel, state)
            elif rel.endswith((".java", ".kt")) and (
                    (module == "sources" and plain) or
                    (module in modules and below.startswith(("src/main/java/", "src/main/kotlin/")))):
                self.source(target, em, rel, state)

    def source(self, target, em, rel, state):
        found = self.read(target, em, rel, state)
        if found is None:
            return
        text, digest, replaced = found
        state["partial"] = state["partial"] or replaced
        package = _package(em, text)
        if package:
            self.count_package(state, package.replace(".", "/"))
        self.endpoints(em, rel, text, digest, replaced, state)


def _package(em, text):
    """The package a Java or Kotlin file declares: the first thing in it after comments and annotations, else None.
    A mention in a comment or a string is not a declaration."""
    pos = 0
    while True:
        m = _HEAD.match(text, pos)  # up to a thousand comments at a time
        if m is None:
            break
        pos = m.end()
        em.budget.check_time()
    found = _PACKAGE.match(text, pos)
    return found and found.group(1)


def _unescape(raw):
    """What a Java literal says, with its standard escapes decoded; None when one is not standard."""
    bad = []

    def one(m):
        code, octal, char = m.groups()
        if code or octal:
            return chr(int(code, 16) if code else int(octal, 8))
        if char not in _ESCAPED_AS:
            bad.append(char)
        return _ESCAPED_AS.get(char, "")

    out = _ESCAPE.sub(one, raw)
    return None if bad else safety.clean_text(out)


def _escaped_literal(raw, state):
    """The endpoint a literal written with an escape names, as jsscan.endpoint_literals gives one; None when it names
    none. One that looks like a route and cannot be read is counted."""
    decoded = _unescape(raw)
    if not _ROUTE_START.match(decoded if decoded is not None else raw.replace("\\/", "/")):
        return None
    if decoded is not None and safety.scrub(decoded)[1]:
        state["literals"] += 1
        return None
    quoted = f'"{decoded}"'
    found = [] if decoded is None else list(jsscan.endpoint_literals(quoted))
    if len(found) != 1 or found[0][:2] != (0, len(quoted)) or "\\" in decoded:
        state["escaped"] += 1
        return None
    return found[0][2]


def _const_string(text, start):
    """True when the literal at start is the operand of a const-string instruction."""
    low = max(start - 80, 0)  # no further back: a look to the start of a long line for each literal is quadratic
    line = text[max(text.rfind("\n", low, start) + 1, low):start].lstrip(" \t")
    return _CONST.fullmatch(line) is not None


class _Apktool(_Android):
    def __init__(self):
        super().__init__("apktool", "an apktool output folder (apktool.yml)")

    def detect(self, path):
        return path.is_dir() and _file(_listing(path).get("apktool.yml"))

    def yml(self, target, em, state):
        """(the four values apktool keeps in apktool.yml, True when one of them may be missing). By line (no YAML
        parser), each at its own place: a key of its block, at the depth of the block's first key. The first one
        counts, and one that is left out is not filled from anywhere else."""
        found = self.read(target, em, "apktool.yml", state)
        values, seen = {}, set()
        if found is None:
            return values, True
        partly, block, depth = found[2], None, None
        for i, line in enumerate(found[0].split("\n")):
            if not i % 1024:
                em.budget.check_time()
            body = line.strip(" \t\r")
            if not body or body.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" \t"))
            if not indent:
                block, depth = body[:-1] if body.endswith(":") else None, None
                continue
            depth = indent if depth is None else depth
            m = _YML.match(body)
            if m is None or indent != depth or _YML_BLOCK[m.group(1)] != block or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            value = body[m.end():].strip()
            if value[:1] in ("'", '"'):
                whole = len(value) > 1 and value.endswith(value[0])
                value = value[1:-1].strip() if whole else None
            elif value.startswith(("|", ">", "&", "*", "!", "[", "{")):
                value = None
            if value in ("", "null"):
                continue
            if value is not None:
                value = _value(m.group(1), value, {"long": 0, "secret": 0, "url": 0}, em.holds)
            if value is None:
                partly = True
            else:
                values[m.group(1)] = value
        return values, partly

    def scan(self, target, em, state):
        top = _listing(target.path)
        manifest = _file(top.get("AndroidManifest.xml"))
        strings = _listing(_listing(top.get("res", "")).get("values", "")).get("strings.xml")
        smali = {n for n, p in top.items() if (n == "smali" or n.startswith("smali_")) and _folder(p)}
        if not manifest:
            em.missing("AndroidManifest.xml")
        if not smali:
            em.missing("smali/")
        if not _file(strings):
            em.missing("res/values/strings.xml")
        fill, partly = self.yml(target, em, state)
        for rel in target.files():
            if rel == "AndroidManifest.xml":
                self.manifest(target, em, rel, state, fill, partly)
            elif rel == "res/values/strings.xml":
                found = self.read(target, em, rel, state)
                if found is not None:
                    state["strings"] = sum(1 for m in _STRING_TAG.finditer(found[0]) if m.group(0)[1] != "!")
            elif rel.endswith(".smali") and rel.startswith("smali") and rel.split("/", 1)[0] in smali:
                self.smali(target, em, rel, state)

    def smali(self, target, em, rel, state):
        found = self.read(target, em, rel, state)
        if found is None:
            return
        text, digest, replaced = found
        state["partial"] = state["partial"] or replaced
        found = _CLASS.search(text)  # the first directive; one pass over the file, whatever its lines
        if found:
            self.count_package(state, found.group(1).rsplit("/", 1)[0])
        self.endpoints(em, rel, text, digest, replaced, state, wanted=_const_string)


LANES = {"rea": _Rea(), "jadx": _Jadx(), "apktool": _Apktool()}


# ------------------------------------------------------------------------------------------------ the command

def command(sub, args, root):
    """`study import` (7.2)."""
    lane = LANES.get(args.source)
    if lane is None:
        raise BlueprintError("usage", "--from must be rea, jadx or apktool", code=64,
                             next=f"{core.AGAIN} with --from rea, jadx or apktool")
    # nothing of the app is looked at before the user has said it may be analysed
    engine.authorize("import", False, False, args.authorization, args.own, root)
    study = engine.run_study(root, "import", Path(args.path), study_id=args.id, authorization=args.authorization,
                             own=args.own, lanes=[lane])
    cov, counts = study["coverage"], study["counts"]
    skipped = sum(cov["skipped"].values())
    line = (f"Imported {study['target']['name']} ({lane.LANE}): {counts['evidence']} evidence records, "
            f"{skipped} skipped, {counts['secrets']} secrets redacted.")
    if cov["truncated"]:
        line += f" Stopped by the {cov['stoppedBy']}: what was read before is kept."
    lines = [line + " Next: " + core.run_hint(root, f"study synth {study['id']}", "commands/study")]
    if not study["target"]["own"]:
        lines.append("Not committed: remove .gitignore in the study folder to share it.")
    core.emit(args, args.cmd, {"study": study}, lines)
    return 0
