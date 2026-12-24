"""study.jsscan: the JavaScript scanner of the web, desktop and mobile lanes (contract 6.5).

It reads text only: nothing is parsed as a program, run or loaded. Every regular expression starts with a literal or an
alternation of literals, captures quoted literals with the bounded classes of 6.2 rule 7 and runs through
safety.finditer, so a scan is linear on every input.

Public: KINDS, HERMES_MAGIC, HERMES_NOTE, analyze(), framework_markers(), is_hermes(), emit_hermes(),
endpoint_literals(), mask(), hide_emails(), path_of().

Excerpts are taken from a masked copy of the text (mask(), same length, same lines): e-mail addresses, the user part of
a URL, query values and literals named like a credential never reach an excerpt, whatever the secret patterns match.

Imports core, study.safety and study.keys only (contract 1.2), so the desktop and mobile lanes use it without web.
"""
import bisect
import re
from urllib.parse import urlsplit

from bp.study import keys, safety

KINDS = {
    "web.route": "a route of the app, as written in its JavaScript or HTML",
    "web.api-call": "a call to an HTTP API written in the JavaScript",
    "web.flag": "a feature flag name",
    "web.i18n-key": "a translation key (never the translation)",
    "web.framework": "a framework the app is built with",
}

HERMES_MAGIC = bytes((0xC6, 0x1F, 0xBC, 0x03, 0xC1, 0x03, 0x19, 0x1F))
HERMES_NOTE = "Hermes bytecode present; not decoded (tier C: study import --from rea)"

# a quoted literal (6.2 rule 7): three groups, one of which matches
_LIT = r'''(?:"([^"\\\n]{0,2048})"|'([^'\\\n]{0,2048})'|`([^`\\\n]{0,2048})`)'''

_PATH_KEY = re.compile(r"path\s{0,16}:\s{0,16}" + _LIT)
_JSX_ROUTE = re.compile(r"<Route\b[^<>]{0,300}?\spath\s{0,16}=\s{0,16}" + _LIT)
_MANIFEST = re.compile(r"__BUILD_MANIFEST\s{0,16}=(?!=)")
_MANIFEST_KEY = re.compile(r'''(?:"(/[^"\\\n]{0,2048})"|'(/[^'\\\n]{0,2048})')\s{0,16}:''')
_NEXT_ASSIGN = re.compile(r"__NEXT_DATA__\s{0,16}=\s{0,16}\{")
_NEXT_PAGE = re.compile(r'''"page"\s{0,16}:\s{0,16}"(/[^"\\\n]{0,2048})"''')
_FETCH = re.compile(r"fetch\s{0,16}\(\s{0,64}" + _LIT)
_VERB_CALL = re.compile(r"\.(get|post|put|patch|delete)\(\s{0,64}" + _LIT)
_XHR = re.compile(r'''\.open\(\s{0,64}(?:"([A-Za-z]{3,7})"|'([A-Za-z]{3,7})'|`([A-Za-z]{3,7})`)\s{0,64},\s{0,64}'''
                  + _LIT)
_METHOD = re.compile(r'''method\s{0,16}:\s{0,16}["'`]([A-Za-z]{1,10})["'`]''')
_ABSOLUTE = re.compile(r'''(?:"(https://[^"\\\n]{0,2048})"|'(https://[^'\\\n]{0,2048})'|`(https://[^`\\\n]{0,2048})`)''')
_FLAG_CALL = re.compile(r"(?:isEnabled|useFlag|useFeatureFlag|getFeatureValue|variation)\(\s{0,64}" + _LIT)
_FLAG_LIB = re.compile(r"(?:from|require\s{0,16}\(|import\s{0,16}\(?)\s{0,64}" + _LIT)
_FLAGS_DOT = re.compile(r"flags\.([A-Za-z_$][\w$]{0,100})")
_T_CALL = re.compile(r"t\(\s{0,64}" + _LIT)
_FORMAT_MESSAGE = re.compile(r'''formatMessage\(\s{0,16}\{\s{0,16}id\s{0,16}:\s{0,16}''' + _LIT)
_INTERPOLATION = re.compile(r"\$\{([^{}]{0,200})\}")
_ENDPOINT = re.compile(r'''(?:"((?:https?://|/api/|/v[0-9]/)[^"\\\s]{0,2048})"'''
                       r"""|'((?:https?://|/api/|/v[0-9]/)[^'\\\s]{0,2048})'"""
                       r"""|`((?:https?://|/api/|/v[0-9]/)[^`\\\s]{0,2048})`)""")
# masking (excerpts only)
_QUERY_HEAD = re.compile(r"[?&][A-Za-z0-9_.\-\[\]%]{1,64}=(?!=)")
_SECRET_NAME = re.compile(r'''(?i)(?:passw|pwd|secret|token|api_?key|api-key|authorization|cookie|credential|session'''
                          r'''|private_?key|client_?id)[\w-]{0,40}["'`]?\s{0,8}([:=,])\s{0,8}''')
_HTML_VALUE = re.compile(r'''(?i)(?:value|content)\s{0,8}(=)\s{0,8}''')

_FLAG_LIBRARIES = ("launchdarkly", "unleash", "growthbook")
_MARKERS = (("__NEXT_DATA__", "next"), ("__NUXT__", "nuxt"), ("ng-version", "angular"), ("data-reactroot", "react"),
            ("__SVELTEKIT", "sveltekit"))
_FRAMEWORK_NAMES = {"next": "Next.js", "nuxt": "Nuxt", "angular": "Angular", "react": "React",
                    "sveltekit": "SvelteKit"}

_WORD = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")
_EMAIL_LOCAL = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-")
_EMAIL_DOMAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.:/")
_KEY_PART = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_ROUTE_CHARS = _KEY_PART | frozenset(":*./?()[]{}@~$+%")  # a path without a leading '/' (Angular)
_PASSWORD_MAX = 1024
_VALUE_MAX = 4096


# ------------------------------------------------------------------------------------------------ e-mail addresses

def _email_spans(text):
    """(start, end) of every e-mail address (a local part, an at sign, a domain whose last label is letters). Each character is looked at a
    bounded number of times: '@' is in neither character set, so no run reaches over another '@'."""
    pos, n = 0, len(text)
    while True:
        at = text.find("@", pos)
        if at < 0:
            return
        start = at
        while start > 0 and text[start - 1] in _EMAIL_LOCAL:
            start -= 1
        end = at + 1
        while end < n and text[end] in _EMAIL_DOMAIN:
            end += 1
        labels = text[at + 1:end].rstrip(".-").split(".")
        if start < at and len(labels) > 1 and len(labels[-1]) > 1 and labels[-1].isalpha():
            yield start, end
        pos = at + 1


def hide_emails(text, mark="<email>"):
    """text with every e-mail address (a '%40' counts as '@') replaced by mark."""
    if "@" not in text and "%40" not in text:
        return text
    plain = text.replace("%40", "@")
    parts, pos = [], 0
    for start, end in _email_spans(plain):
        if start >= pos:
            parts += [plain[pos:start], mark]
            pos = end
    return "".join(parts) + plain[pos:] if parts else text


def path_of(path):
    """A URL path as a lane may key it: a ';jsessionid=...' parameter (a cookie value carried in the path) is dropped
    and a segment that holds an e-mail address becomes '{id}'."""
    out = []
    for seg in str(path).split("/"):
        cut = seg.lower().find(";jsessionid=")
        if cut >= 0:
            seg = seg[:cut]
        out.append("{id}" if hide_emails(seg) != seg else seg)
    return "/".join(out)


# ------------------------------------------------------------------------------------------------ masking

def _userinfo_spans(text):
    pos = 0
    while True:
        i = text.find("://", pos)
        if i < 0:
            return
        start = pos = i + 3
        last = -1
        for j in range(start, min(len(text), start + _PASSWORD_MAX)):
            c = text[j]
            if c == "@":
                last = j
            elif c in "/?#\"'`<>\\" or c.isspace():
                break
        if last > start:
            yield start, last


def _query_spans(text):
    done, n = 0, len(text)
    for g, m in safety.finditer(_QUERY_HEAD, text):
        start = g + len(m.group(0))
        if start < done:
            continue
        end, stop = start, min(n, start + _VALUE_MAX)
        while end < stop and text[end] not in "&#\"'`<>\\" and not text[end].isspace():
            end += 1
        done = end
        if end > start:
            yield start, end


def _named_spans(rx, text):
    """The value after a credential-like name: a quoted literal (to its closing quote on the same line), or after '='
    an unquoted run."""
    done, n = 0, len(text)
    for g, m in safety.finditer(rx, text):
        start = g + len(m.group(0))
        if start < done or start >= n:
            continue
        stop = min(n, start + _VALUE_MAX)
        if text[start] in "\"'`":
            quote, start = text[start], start + 1
            end = text.find(quote, start, stop)
            if end < 0:
                end = stop
            line_end = text.find("\n", start, end)
            if line_end >= 0:
                end = line_end
        elif m.group(1) == "=":
            end = start
            while end < stop and text[end] not in "&\"'`;,<>" and not text[end].isspace():
                end += 1
        else:
            continue
        done = max(end, start)
        if end > start:
            yield start, end


def mask(text, *, html=False):
    """A copy of text for excerpts, the same length with the same line feeds: e-mail addresses, the user part of a
    URL, query values and the values named like a credential (in HTML also value= and content= attributes) are '*'.
    A secret of safety.SECRET_PATTERNS that such a span touches is covered whole, so no part of it is left that the
    patterns would no longer recognise."""
    spans = list(_email_spans(text))
    spans += _userinfo_spans(text)
    spans += _query_spans(text)
    spans += _named_spans(_SECRET_NAME, text)
    if html:
        spans += _named_spans(_HTML_VALUE, text)
    if not spans:
        return text
    spans.sort()
    starts = [s for s, _ in spans]
    reach, high = [], 0
    for _, e in spans:
        high = max(high, e)
        reach.append(high)
    for s, e, _ in safety.Prepared(text)._secret_spans():
        k = bisect.bisect_left(starts, e) - 1
        if k >= 0 and reach[k] > s:
            spans.append((s, e))
    spans.sort()
    parts, pos = [], 0
    for start, end in spans:
        start = max(start, pos)
        if end <= start:
            continue
        parts.append(text[pos:start])
        parts.append("\n".join("*" * len(piece) for piece in text[start:end].split("\n")))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


# ------------------------------------------------------------------------------------------------ one text

class _Text:
    """One text being scanned: where its records point and how they are emitted."""

    def __init__(self, text, path, digest, em, embedded, replaced, html=False):
        self.text = safety.clean_text(text)
        self.path, self.digest, self.em, self.embedded = path, digest, em, embedded
        self.coverage = "partial" if replaced else "complete"
        self.limitations = (safety.UTF8_NOTE,) if replaced else ()
        self.breaks = None
        self.seen = set()
        em.text(path, mask(self.text, html=html))

    def line(self, offset):
        if self.embedded:
            return None
        if self.breaks is None:
            breaks, i = [], self.text.find("\n")
            while i >= 0:
                breaks.append(i)
                i = self.text.find("\n", i + 1)
            self.breaks = breaks
        return bisect.bisect_left(self.breaks, offset) + 1

    def emit(self, kind, key, claim, offset, data, basis="observed"):
        if (kind, key) in self.seen:  # one record per key and text: the first occurrence
            return
        self.seen.add((kind, key))
        self.em.budget.check_time()
        self.em.emit(kind, key, claim, path=self.path, digest=self.digest, basis=basis, line=self.line(offset),
                     col=offset, data=data, coverage=self.coverage, limitations=self.limitations)

    def matches(self, rx):
        for i, (g, m) in enumerate(safety.finditer(rx, self.text)):
            if not i % 1024:
                self.em.budget.check_time()
            yield g, m

    def before(self, offset):
        return self.text[offset - 1] if offset > 0 else ""


def _literal(m, first=1):
    """(value, quote, offset of the value within the match) of the _LIT groups that start at group `first`."""
    for i, quote in enumerate(("\"", "'", "`")):
        value = m.group(first + i)
        if value is not None:
            return value, quote, m.start(first + i) - m.start()
    return None, None, 0


def _param_name(expression):
    name = expression.strip().rsplit(".", 1)[-1]
    return name if name.isidentifier() else "param"


def _interpolate(value):
    return _INTERPOLATION.sub(lambda m: "{" + _param_name(m.group(1)) + "}", value) if "${" in value else value


def _plain_path(path, limit=300):
    return len(path) <= limit and not any(c.isspace() or c in "<>\"'`\\" or ord(c) < 32 for c in path)


def _host(url):
    """The host of a URL literal, or None when it has none that can be trusted."""
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises for a port that is not a number
    except ValueError:
        return None
    host = keys.url_host(url)
    return host if host and len(host) <= 255 and all(c.isalnum() or c in ".-_:[]" for c in host) else None


def _call_target(value, quote):
    """(path, host) of the URL literal of a call: a path of this site ('/x'), or an absolute https URL whose path
    starts /api or /v<digit>; else None."""
    if quote == "`":
        value = _interpolate(value)
    if value.startswith("/") and not value.startswith("//"):
        host, path = None, value
    elif value.startswith(("https://", "//")):
        host, path = _host(value), keys.url_path(value)
        if not (path.startswith("/api") or (path.startswith("/v") and path[2:3].isdigit())):
            return None
    else:
        return None
    path = path.split("#", 1)[0].split("?", 1)[0]
    return (path, host) if path and _plain_path(path) else None


def _api_call(t, offset, method, target):
    path, host = target
    key = keys.route_key(method, path_of(path))
    t.emit("web.api-call", key, f"The code calls {key}.", offset, {"host": host})


def _api_calls(t):
    used = set()  # offsets of the literals a call has taken
    for g, m in t.matches(_FETCH):
        if t.before(g) in _WORD:
            continue
        value, quote, at = _literal(m)
        target = _call_target(value, quote)
        used.add(g + at)
        if target is None:
            continue
        end = g + len(m.group(0))
        tail = t.text[end:end + 600]
        close = tail.find(")")
        found = _METHOD.search(tail if close < 0 else tail[:close])
        _api_call(t, g, found.group(1) if found else None, target)
    for g, m in t.matches(_VERB_CALL):
        value, quote, at = _literal(m, 2)
        target = _call_target(value, quote)
        used.add(g + at)
        if target is not None:
            _api_call(t, g, m.group(1), target)
    for g, m in t.matches(_XHR):
        method = (m.group(1) or m.group(2) or m.group(3)).upper()
        value, quote, at = _literal(m, 4)
        target = _call_target(value, quote)
        used.add(g + at)
        if target is not None and method in keys.METHODS:
            _api_call(t, g, method, target)
    for g, m in t.matches(_ABSOLUTE):
        value, quote, at = _literal(m)
        if g + at in used:
            continue
        target = _call_target(value, quote)
        if target is not None:
            _api_call(t, g, None, target)


def _route(t, offset, value, relative):
    """One web.route from a path literal; a path without a leading '/' only when `relative` allows it."""
    if not _plain_path(value, 200) or "://" in value or value.startswith(("//", "./", "../", "#")):
        return
    data = {}
    if not value.startswith("/"):
        if not relative or "${" in value or any(c not in _ROUTE_CHARS for c in value):
            return
        data = {"relative": True}
    key = keys.path_template(path_of(value))
    t.emit("web.route", key, f"The app has the route {key}.", offset, data)


def _routes(t):
    for g, m in t.matches(_PATH_KEY):
        if t.before(g) in _WORD:
            continue
        value, quote, _ = _literal(m)
        _route(t, g, _interpolate(value) if quote == "`" else value, True)
    for g, m in t.matches(_JSX_ROUTE):
        value = _literal(m)[0]
        if value.startswith("/"):
            _route(t, g, value, False)
    manifest = next(t.matches(_MANIFEST), None)
    if manifest is not None:
        for g, m in t.matches(_MANIFEST_KEY):
            if g > manifest[0]:
                _route(t, g, m.group(1) or m.group(2), False)
    for g, m in t.matches(_NEXT_ASSIGN):
        start = g + len(m.group(0))
        found = _NEXT_PAGE.search(t.text, start, start + 4096)
        if found:
            _route(t, found.start(), found.group(1), False)


def _flag(t, offset, name):
    if 0 < len(name) <= 100 and all(c in _NAME_CHARS or c == "$" for c in name):
        t.emit("web.flag", name, f"The code checks the feature flag {name}.", offset, {}, basis="inferred")


def _flags(t):
    for g, m in t.matches(_FLAG_CALL):
        if t.before(g) not in _WORD:
            _flag(t, g, _literal(m)[0])
    library = any(any(name in _literal(m)[0].lower() for name in _FLAG_LIBRARIES) for _, m in t.matches(_FLAG_LIB))
    if not library:
        return
    for g, m in t.matches(_FLAGS_DOT):
        after = t.text[g + len(m.group(0)):g + len(m.group(0)) + 1]
        if t.before(g) not in _WORD and after != "(" and m.group(1) != "length":
            _flag(t, g, m.group(1))


def _i18n_key(t, offset, key):
    parts = key.split(".")
    if len(parts) < 2 or len(key) > 150 or not all(p and all(c in _KEY_PART for c in p) for p in parts):
        return
    t.emit("web.i18n-key", key, f"The code uses the translation key {key}.", offset, {"namespace": parts[0]})


def _i18n(t):
    for g, m in t.matches(_T_CALL):
        before = t.before(g)
        if before in _WORD and before != "$":
            continue
        if before == "." and not (t.text[max(0, g - 5):g] == "i18n." and t.before(g - 5) not in _WORD - {"$"}):
            continue
        _i18n_key(t, g, _literal(m)[0])
    for g, m in t.matches(_FORMAT_MESSAGE):
        _i18n_key(t, g, _literal(m)[0])


def _markers(t, source):
    for marker, name in _MARKERS:
        offset = t.text.find(marker)
        if offset >= 0:
            t.emit("web.framework", name, f"The app uses {_FRAMEWORK_NAMES[name]}.", offset, {"from": source})


# ------------------------------------------------------------------------------------------------ public

def analyze(text, path, digest, em, *, embedded=False, replaced=False, source="bundle"):
    """Emit the web.* facts of one JavaScript text (6.5): routes, API calls, flags, translation keys and framework
    markers. path and digest are those of the file the text is, or is inside of. It registers the masked text with
    em.text(path, ...) itself and emits with line= and col=; with embedded=True (a sourcesContent entry, an inline
    script) line is null. replaced=True (undecodable bytes) marks every record partial. source is the framework
    markers' data.from: "bundle", or "html" for a script inside an .html file."""
    t = _Text(text, path, digest, em, embedded, replaced)
    _markers(t, source)
    _routes(t)
    _api_calls(t)
    _flags(t)
    _i18n(t)


def framework_markers(text, path, digest, em, *, source="html", replaced=False):
    """Only the framework markers of a whole text (an .html file), with their line numbers."""
    _markers(_Text(text, path, digest, em, False, replaced, html=True), source)


def is_hermes(data):
    """True when the bytes are Hermes bytecode (they are reported, never decoded)."""
    return data[:len(HERMES_MAGIC)] == HERMES_MAGIC


def emit_hermes(path, digest, em):
    """The web.framework record of a Hermes bundle."""
    em.emit("web.framework", "hermes", "The app ships Hermes bytecode.", path=path, digest=digest,
            data={"from": "bundle"}, limitations=(HERMES_NOTE,))


def endpoint_literals(text):
    """(offset, literal) of every quoted literal that starts http://, https://, /api/ or /v<digit>/, in text order.
    The user part of a URL, the query and the fragment are removed and an e-mail segment is '{id}'; the offset is
    that of the opening quote. For lanes that record endpoint strings."""
    for g, m in safety.finditer(_ENDPOINT, text):
        value = (m.group(1) or m.group(2) or m.group(3)).split("#", 1)[0].split("?", 1)[0]
        scheme, sep, rest = value.partition("://")
        if sep:
            netloc, slash, tail = rest.partition("/")
            netloc = netloc.rsplit("@", 1)[-1]
            if not netloc:
                continue
            value = scheme + sep + netloc + slash + path_of(tail)
        else:
            value = path_of(value)
        yield g, value
