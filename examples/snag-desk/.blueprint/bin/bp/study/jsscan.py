"""study.jsscan: the JavaScript scanner of the web, desktop and mobile lanes (contract 6.5).

It reads text only: nothing is parsed as a program, run or loaded. Every regular expression starts with a literal or an
alternation of literals, captures quoted literals with the bounded classes of 6.2 rule 7 and runs through
safety.finditer, so a scan is linear on every input.

Public: KINDS, HERMES_MAGIC, HERMES_NOTE, analyze(), framework_markers(), is_hermes(), emit_hermes(),
endpoint_literals(), excerpt_copy(), mask(), hide_emails(), path_of().

Excerpts. A text is scanned first; then a copy of it, the same length with the same lines, is registered in which every
character outside the matched expressions of the records is a space, and mask() and every secret pattern are applied to
what is left. An excerpt therefore holds matched expressions only, never the text around them: when two matches share
a line it shows both, one space between them. The matched expression of each kind:

  web.framework  the marker token (__NEXT_DATA__, data-reactroot, ...), nothing after it
  web.route      the path literal with its name (path:"/x", "/x": in a build manifest, "page":"/x"; <Route path="/x")
  web.api-call   the callee and the URL or path literal (fetch("/x", .get("/x", .open("GET","/x", or the literal alone),
                 and the method literal (method:"PUT") when one is read
  web.flag       the call and the name literal (isEnabled("x", or flags.x)
  web.i18n-key   the call name and the key literal (t("a.b", i18n.t("a.b", formatMessage({id:"a.b"), never a default
                 text or a later argument

In a URL or path literal the query, the fragment, ';name=value' parameters and an interpolation that is more than a
dotted name are '*'.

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
_PATH_BACKSLASH = re.compile(r'''path\s{0,16}:\s{0,16}["'`][^"'`\\\n]{0,2048}\\''')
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
# masking
_AT = re.compile(r"@|%(?:25){0,3}40|\\u0040|\\x40|&#0{0,4}64;|&#[xX]0{0,4}40;|&commat;")  # an at sign, however written
_QUERY_HEAD = re.compile(r"[?&][A-Za-z0-9_.\-\[\]%]{1,64}=(?!=)")
_SECRET_NAME = re.compile(r'''(?i)(?:passw|pwd|secret|token|api_?key|api-key|authorization|cookie|credential|session'''
                          r'''|private_?key|client_?id)[\w-]{0,40}(?:\\{0,7}["'`])?\s{0,8}([:=,])\s{0,8}''')
_SCHEME = re.compile(r'''(?:Basic|Bearer|basic|bearer|BASIC|BEARER)\s{1,8}(?=["'`])''')  # "Basic " + credential
_HTML_VALUE = re.compile(r'''(?i)(?:value|content)\s{0,8}(=)\s{0,8}''')

_FLAG_LIBRARIES = ("launchdarkly", "unleash", "growthbook")
_MARKERS = (("__NEXT_DATA__", "next"), ("__NUXT__", "nuxt"), ("ng-version", "angular"), ("data-reactroot", "react"),
            ("__SVELTEKIT", "sveltekit"))
_FRAMEWORK_NAMES = {"next": "Next.js", "nuxt": "Nuxt", "angular": "Angular", "react": "React",
                    "sveltekit": "SvelteKit"}

_WORD = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.:/")
_KEY_PART = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_ROUTE_CHARS = _KEY_PART | frozenset(":*./?()[]{}@~$+%")  # a path without a leading '/' (Angular)
_PASSWORD_MAX = 1024
_VALUE_MAX = 4096


# ------------------------------------------------------------------------------------------------ e-mail addresses

def _email_spans(text):
    """(start, end) of every e-mail address: a local part, an at sign (also %40, %2540, \\u0040, \\x40, &#64;,
    &#x40;, &commat;), and a domain with a dot (also %2E) followed by two letters (xn-- included). The whole run of
    domain characters is taken, so "a@b.com-2024" is covered. No run reaches back over an earlier at sign: the scan
    is linear."""
    n, previous = len(text), 0
    for at, m in safety.finditer(_AT, text):
        if at < previous:
            continue
        start = at
        while start > previous and (text[start - 1].isalnum() or text[start - 1] in "._%+-"):
            start -= 1
        previous = end = at + len(m.group(0))
        domain = end
        while end < n:
            if text[end].isalnum() or text[end] in ".-":
                end += 1
            elif text[end:end + 3] in ("%2e", "%2E"):
                end += 3
            else:
                break
        labels = text[domain:end].replace("%2e", ".").replace("%2E", ".").rstrip(".-").split(".")
        if start < at and any(len(x) > 1 and x[:2].isalpha() for x in labels[1:]):
            yield start, end


def hide_emails(text, mark="<email>"):
    """text with every e-mail address (its at sign however it is written) replaced by mark."""
    parts, pos = [], 0
    for start, end in _email_spans(text):
        if end > pos:
            parts += [text[pos:max(pos, start)], mark]
            pos = end
    return "".join(parts) + text[pos:] if parts else text


def path_of(path):
    """A URL path as a lane may key it: every ';name=value' parameter is dropped (a session id carried in the path;
    ';' may be written %3B) and a segment that holds an e-mail address becomes '{id}'."""
    out = []
    for seg in str(path).split("/"):
        plain = seg.replace("%3B", ";").replace("%3b", ";")
        if ";" in plain:
            head, *params = plain.split(";")
            kept = [p for p in params if "=" not in p and "%3d" not in p.lower()]
            if len(kept) != len(params):
                seg = ";".join([head] + kept)
        out.append("{id}" if hide_emails(seg) != seg else seg)
    return "/".join(out)


def _split_url(url):
    """(scheme, host with its port, rest) of an absolute URL, or None when it cannot be read safely. The authority is
    what stands between '://' and the first '/', '?' or '#'. A user part (up to its last '@') is dropped and never
    returned. What is left must be a host, or host:port with a port from 1 to 65535 (in a JavaScript literal also a
    ${...} or {...} placeholder). What follows may hold an '@', except when that could be the end of a user part: after
    an authority that already had one, or after a port with a '?' or '#' and no path."""
    scheme, sep, rest = url.partition("://")
    end = min([i for i in (rest.find(c) for c in "/?#") if i >= 0], default=len(rest))
    authority, tail = rest[:end], rest[end:]
    host = authority.rsplit("@", 1)[-1]
    name, colon, port = host.rpartition(":")
    if not colon or "]" in port:
        name, colon, port = host, "", ""
    if not sep or not name or not all(c.isalnum() or c in ".-_[]:{}$" for c in name):
        return None
    if ":" in name and not name.startswith(("[", "{", "$")):
        return None
    if colon and not (port.startswith(("{", "${")) and port.endswith("}")):
        if not (0 < len(port) <= 5 and port.isascii() and port.isdigit() and 0 < int(port) <= 65535):
            return None
    if "@" in tail and ("@" in authority or (colon and tail.startswith(("?", "#")))):
        return None
    return scheme, host, tail


# ------------------------------------------------------------------------------------------------ masking

def _userinfo_spans(text):
    pos, n = 0, len(text)
    while True:
        i = text.find("://", pos)
        if i < 0:
            return
        start = pos = i + 3
        inside = last = -1  # the last '@' of the authority, and of the whole literal
        authority = True
        j = start
        while j < min(n, start + _PASSWORD_MAX):
            c = text[j]
            if c == "@":
                last = j
                if authority:
                    inside = j
            elif c in "/?#":
                authority = False
            elif c in "\"'`<>\\" or c.isspace() or (c == ":" and text.startswith("//", j + 1)):
                break
            j += 1
        end = inside
        if last > inside and (inside >= 0 or _split_url("x://" + text[start:j]) is None):
            end = last  # where the user part ends cannot be told: cover up to the last '@'
        if end > start:
            yield start, end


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


def _quoted_end(text, start, stop, quote, escapes):
    """Where the literal that begins at start ends: the closing quote, written after as many backslashes as the opening
    one (escaped JSON inside a string) or bare; a line end; else stop."""
    j = start
    while j < stop:
        c = text[j]
        if c == "\\":
            k = j
            while k < stop and text[k] == "\\":
                k += 1
            if k < stop and text[k] == quote:
                if escapes and k - j == escapes:
                    return j
                if not escapes and not (k - j) % 2:
                    return k
                k += 1
            j = k
        elif c == quote or c == "\n":
            return j
        else:
            j += 1
    return stop


def _operand_end(text, start, stop):
    """The end of one expression: the first ',', ';', '+', line end or unmatched closing bracket outside its own
    brackets and literals."""
    depth, j = 0, start
    while j < stop:
        c = text[j]
        if c in "\"'`":
            j = _quoted_end(text, j + 1, stop, c, 0) + 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if not depth:
                break
            depth -= 1
        elif c == "\n" or (not depth and c in ",;+"):
            break
        j += 1
    return min(j, stop)


def _concatenated(text, pos, stop):
    """The operands of '+ x + y' that start at pos."""
    while True:
        while pos < stop and text[pos].isspace():
            pos += 1
        if pos >= stop or text[pos] != "+":
            return
        pos += 1
        while pos < stop and text[pos].isspace():
            pos += 1
        end = _operand_end(text, pos, stop)
        yield pos, end
        pos = end


def _named_spans(rx, text):
    """The value after a credential-like name: a quoted literal (to its closing quote on the same line, escaped quotes
    skipped, and what is concatenated to it), a whole list, or after '=' an unquoted run."""
    done, n = 0, len(text)
    for g, m in safety.finditer(rx, text):
        start = g + len(m.group(0))
        if start < done or start >= n:
            continue
        stop = min(n, start + _VALUE_MAX)
        first = start
        while first < stop and text[first] == "\\":
            first += 1
        if first < stop and text[first] in "\"'`":
            end = _quoted_end(text, first + 1, stop, text[first], first - start)
            done = max(end, first + 1)
            if end > first + 1:
                yield first + 1, end
            for s, e in _concatenated(text, end + (first - start) + 1, stop):
                done = e
                yield s, e
        elif text[start] == "[":
            end = _operand_end(text, start, stop)
            done = end
            yield start, end
        elif m.group(1) == "=":
            end = start
            while end < stop and text[end] not in "&\"'`;,<>" and not text[end].isspace():
                end += 1
            done = end
            if end > start:
                yield start, end


def _scheme_spans(text):
    """The credential concatenated to a "Basic " or "Bearer " literal."""
    done, n = 0, len(text)
    for g, m in safety.finditer(_SCHEME, text):
        start = g + len(m.group(0)) + 1
        if start < done:
            continue
        for s, e in _concatenated(text, start, min(n, start + _VALUE_MAX)):
            done = e
            yield s, e


def _stars(text, spans):
    """text with the spans as '*', the same length with the same line feeds."""
    parts, pos = [], 0
    for start, end in sorted(spans):
        start = max(start, pos)
        if end <= start:
            continue
        parts.append(text[pos:start])
        parts.append("\n".join("*" * len(piece) for piece in text[start:end].split("\n")))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def mask(text, *, html=False):
    """A copy of text for excerpts, the same length with the same line feeds: e-mail addresses, the user part of a
    URL, query values, the values named like a credential and what is concatenated to "Basic " or "Bearer " (in HTML
    also value= and content= attributes) are '*'. A secret of safety.SECRET_PATTERNS that such a span touches is
    covered whole, so no part of it is left that the patterns would no longer recognise. It is a second layer: a value
    under a name it does not know stays, which is why analyze() keeps matched expressions only."""
    spans = list(_email_spans(text))
    spans += _userinfo_spans(text)
    spans += _query_spans(text)
    spans += _named_spans(_SECRET_NAME, text)
    spans += _scheme_spans(text)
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
    return _stars(text, spans)


def excerpt_copy(text, spans, *, hide=(), html=False):
    """The copy of text to register with em.text so that excerpts hold matched expressions only: the same length with
    the same line feeds, a space everywhere outside the spans ((start, end) offsets). Inside them mask() and every
    secret pattern apply first and the hide spans are '*'. "" when there is no span. A span or hide span passed twice
    counts once.

    The query, the fragment, ';name=value' parameters and computed interpolations of a URL or path literal are hidden
    only when a span is exactly that quoted literal, quotes included. A span over a whole call keeps them (all but what
    mask() covers). Callers must pass literal spans, such as those of endpoint_literals().

    A lane that emits its own records from a text registers this copy and emits with line= and col=. Registering
    mask(text) alone is not enough for an excerpt: mask() hides only what it recognizes and keeps the text around a
    match."""
    if not spans:
        return ""
    text = safety.clean_text(text)
    keep = sorted({(max(0, start), min(len(text), end)) for start, end in spans})
    hide = sorted(set(hide))
    for start, end in keep:
        if end - start > 1 and text[start] in "\"'`" and text[end - 1] == text[start]:
            value = text[start + 1:end - 1]
            if value.startswith("/") or "://" in value:
                hide += _hidden_in_url(value, start + 1)
    secrets = [(s, e) for s, e, _ in safety.Prepared(text)._secret_spans()]
    covered = _stars(mask(text, html=html), secrets + hide)
    parts, pos = [], 0
    for start, end in keep + [(len(text), len(text))]:
        if start > pos:
            parts.append("\n".join(" " * len(piece) for piece in text[pos:start].split("\n")))
            pos = start
        if end > pos:
            parts.append(covered[pos:end])
            pos = end
    return "".join(parts)


# ------------------------------------------------------------------------------------------------ one text

class _Text:
    """One text being scanned: the records found, the spans their excerpts may show, and how they are emitted."""

    def __init__(self, text, path, digest, em, embedded, replaced, html=False):
        self.text = safety.clean_text(text)
        self.path, self.digest, self.em, self.embedded, self.html = path, digest, em, embedded, html
        self.coverage = "partial" if replaced else "complete"
        self.limitations = (safety.UTF8_NOTE,) if replaced else ()
        self.breaks = None
        self.found, self.keep, self.hide = {}, [], []
        self.left_out = 0  # path literals that name a file on a computer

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

    def add(self, kind, key, claim, offset, data, spans, hide=(), basis="observed"):
        if (kind, key) in self.found:  # one record per key and text: the first occurrence
            return
        self.em.budget.check_time()
        self.found[kind, key] = (claim, offset, data, basis)
        self.keep += spans
        self.hide += hide

    def flush(self):
        """Register the copy that holds the matched expressions, then emit the records."""
        self.em.text(self.path, excerpt_copy(self.text, self.keep, hide=self.hide, html=self.html))
        for (kind, key), (claim, offset, data, basis) in self.found.items():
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
    """The host of an absolute or protocol-relative URL literal, or None when it has none that can be trusted."""
    parts = _split_url("https:" + url if url.startswith("//") else url)
    if parts is None:
        return None
    url = parts[0] + "://" + parts[1]
    try:
        urlsplit(url).port  # noqa: B018 - raises for a port that is not a number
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
        if _split_url("https:" + value if value.startswith("//") else value) is None:
            return None  # no host, or a user part that may reach into the path
        host, path = _host(value), keys.url_path(value)
        if not (path.startswith("/api") or (path.startswith("/v") and path[2:3].isdigit())):
            return None
    else:
        return None
    path = path.split("#", 1)[0].split("?", 1)[0]
    return (path, host) if path and _plain_path(path) else None


def _hidden_in_url(value, offset):
    """The spans of a URL or path literal (which starts at offset) that an excerpt covers: the query, the fragment,
    ';name=value' parameters, and everything from the first interpolation that is more than a dotted name."""
    spans, pieces, pos = [], [], 0
    while True:
        i = value.find("${", pos)
        if i < 0:
            break
        j = value.find("}", i + 2)
        name = value[i + 2:j].replace("?.", ".") if j >= 0 else ""
        if not name or not all(c.isalnum() or c in "_$." for c in name):
            spans.append((i + 2, len(value)))
            break
        pieces += [value[pos:i], "x" * (j + 1 - i)]  # a plain name: nothing in it separates anything
        pos = j + 1
    plain = "".join(pieces) + value[pos:]
    cut = min([i for i in (plain.find("?"), plain.find("#")) if i >= 0], default=-1)
    if cut >= 0:
        spans.append((cut + 1, len(value)))
    pos = 0
    for seg in plain.split("/"):  # ';' may be written %3B and '=' %3D: what path_of drops
        low = seg.replace("%3B", "%3b")
        marks = [(k, n) for k, n in ((low.find(";"), 1), (low.find("%3b"), 3)) if k >= 0]
        if marks:
            k = sum(min(marks))
            if "=" in seg[k:] or "%3d" in seg[k:].lower():
                spans.append((pos + k, pos + len(seg)))
        pos += len(seg) + 1
    return [(offset + s, offset + e) for s, e in spans if e > s]


def _api_call(t, offset, method, target, spans, hide):
    path, host = target
    key = keys.route_key(method, path_of(path))
    t.add("web.api-call", key, f"The code calls {key}.", offset, {"host": host}, spans, hide)


def _api_calls(t):
    used = set()  # offsets of the literals a call has taken

    def call(g, m, method, first=1, check=True):
        value, quote, at = _literal(m, first)
        target = _call_target(value, quote)
        used.add(g + at)
        if target is None or not check:
            return
        _api_call(t, g, method, target, [(g, g + len(m.group(0)))], _hidden_in_url(value, g + at))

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
        spans = [(g, end)] + ([(end + found.start(), end + found.end())] if found else [])
        _api_call(t, g, found.group(1) if found else None, target, spans, _hidden_in_url(value, g + at))
    for g, m in t.matches(_VERB_CALL):
        call(g, m, m.group(1), 2)
    for g, m in t.matches(_XHR):
        method = (m.group(1) or m.group(2) or m.group(3)).upper()
        call(g, m, method, 4, method in keys.METHODS)
    for g, m in t.matches(_ABSOLUTE):
        if g + _literal(m)[2] not in used:
            call(g, m, None)


def _is_file_path(value):
    """A literal that names a file on a computer: a drive prefix, a backslash, a file: URL, or /Users/<name>/ with
    more below it (a route parameter in the name's place keeps it a route)."""
    s = value.lstrip("/")
    if "\\" in value or s[:5].lower() == "file:" or (s[:1].isalpha() and s[1:2] in (":", "|") and s[2:3] == "/"):
        return True
    parts = [p for p in value.split("/") if p]
    return value.startswith("/Users/") and len(parts) > 2 and parts[1][0] not in ":{[*$<("


def _route(t, offset, value, relative, spans, raw, at):
    """One web.route from a path literal; a path without a leading '/' only when `relative` allows it. value is the
    path as it is keyed; raw is the literal as written, which starts at `at` and is what the excerpt hides parts of."""
    if _is_file_path(value):
        t.left_out += 1
        return
    if not _plain_path(value, 200) or "://" in value or value.startswith(("//", "./", "../", "#")):
        return
    data = {}
    if not value.startswith("/"):
        if not relative or "${" in value or any(c not in _ROUTE_CHARS for c in value):
            return
        data = {"relative": True}
    key = keys.path_template(path_of(value))
    t.add("web.route", key, f"The app has the route {key}.", offset, data, spans, _hidden_in_url(raw, at))


def _routes(t):
    for g, m in t.matches(_PATH_KEY):
        if t.before(g) in _WORD:
            continue
        value, quote, at = _literal(m)
        _route(t, g, _interpolate(value) if quote == "`" else value, True, [(g, g + len(m.group(0)))], value, g + at)
    for g, m in t.matches(_PATH_BACKSLASH):
        if t.before(g) not in _WORD:
            t.left_out += 1
    for g, m in t.matches(_JSX_ROUTE):
        value, _, at = _literal(m)
        if value.startswith("/"):
            name = g + m.group(0).rfind("path", 0, at)
            _route(t, g, value, False, [(g, g + len("<Route")), (name, g + len(m.group(0)))], value, g + at)
    manifest = next(t.matches(_MANIFEST), None)
    if manifest is not None:
        for g, m in t.matches(_MANIFEST_KEY):
            if g > manifest[0]:
                value = m.group(1) or m.group(2)
                _route(t, g, value, False, [(g, g + len(m.group(0)))], value, g + 1)
    for g, m in t.matches(_NEXT_ASSIGN):
        start = g + len(m.group(0))
        found = _NEXT_PAGE.search(t.text, start, start + 4096)
        if found:
            _route(t, found.start(), found.group(1), False, [found.span()], found.group(1), found.start(1))


def _flag(t, offset, name, end):
    if 0 < len(name) <= 100 and all(c in _NAME_CHARS or c == "$" for c in name):
        t.add("web.flag", name, f"The code checks the feature flag {name}.", offset, {}, [(offset, end)],
              basis="inferred")


def _flags(t):
    for g, m in t.matches(_FLAG_CALL):
        if t.before(g) not in _WORD:
            _flag(t, g, _literal(m)[0], g + len(m.group(0)))
    library = any(any(name in _literal(m)[0].lower() for name in _FLAG_LIBRARIES) for _, m in t.matches(_FLAG_LIB))
    if not library:
        return
    for g, m in t.matches(_FLAGS_DOT):
        after = t.text[g + len(m.group(0)):g + len(m.group(0)) + 1]
        if t.before(g) not in _WORD and after != "(" and m.group(1) != "length":
            _flag(t, g, m.group(1), g + len(m.group(0)))


def _i18n_key(t, offset, key, end):
    parts = key.split(".")
    if len(parts) < 2 or len(key) > 150 or not all(p and all(c in _KEY_PART for c in p) for p in parts):
        return
    t.add("web.i18n-key", key, f"The code uses the translation key {key}.", offset, {"namespace": parts[0]},
          [(offset, end)])


def _i18n(t):
    for g, m in t.matches(_T_CALL):
        before = t.before(g)
        if before in _WORD and before != "$":
            continue
        if before == "." and not (t.text[max(0, g - 5):g] == "i18n." and t.before(g - 5) not in _WORD - {"$"}):
            continue
        start = g - 1 if before == "$" else g
        if before == ".":
            start = g - 5 - (t.before(g - 5) == "$")
        _i18n_key(t, start, _literal(m)[0], g + len(m.group(0)))
    for g, m in t.matches(_FORMAT_MESSAGE):
        _i18n_key(t, g, _literal(m)[0], g + len(m.group(0)))


def _markers(t, source):
    for marker, name in _MARKERS:
        offset = t.text.find(marker)
        if offset >= 0:
            t.add("web.framework", name, f"The app uses {_FRAMEWORK_NAMES[name]}.", offset, {"from": source},
                  [(offset, offset + len(marker))])


# ------------------------------------------------------------------------------------------------ public

def analyze(text, path, digest, em, *, embedded=False, replaced=False, source="bundle", markers=True):
    """Emit the web.* facts of one JavaScript text (6.5): routes, API calls, flags, translation keys and framework
    markers. path and digest are those of the file the text is, or is inside of. It scans, registers with
    em.text(path, ...) a copy that holds the matched expressions only (see the module docstring) and emits with line=
    and col=; with embedded=True (a sourcesContent entry, an inline script) line is null. replaced=True (undecodable
    bytes) marks every record partial. source is the framework markers' data.from: "bundle", or "html" for a script
    inside an .html file. markers=False leaves the framework markers out (the caller has read them from the whole file).

    Returns the number of path literals that name a file on a computer and were not recorded as routes; the caller
    notes it. Not seen: a method: more than 600 characters after the URL of a fetch (the call is then ANY). When the
    time limit stops the scan of a text, none of its records is emitted."""
    t = _Text(text, path, digest, em, embedded, replaced)
    if markers:
        _markers(t, source)
    _routes(t)
    _api_calls(t)
    _flags(t)
    _i18n(t)
    t.flush()
    return t.left_out


def framework_markers(text, path, digest, em, *, source="html", replaced=False):
    """Only the framework markers of a whole text (an .html file), with their line numbers; the excerpt of each is the
    marker token alone."""
    t = _Text(text, path, digest, em, False, replaced, html=True)
    _markers(t, source)
    t.flush()


def is_hermes(data):
    """True when the bytes are Hermes bytecode (they are reported, never decoded)."""
    return data[:len(HERMES_MAGIC)] == HERMES_MAGIC


def emit_hermes(path, digest, em):
    """The web.framework record of a Hermes bundle."""
    em.emit("web.framework", "hermes", "The app ships Hermes bytecode.", path=path, digest=digest,
            data={"from": "bundle"}, limitations=(HERMES_NOTE,))


def endpoint_literals(text):
    """(offset, end, literal) of every quoted literal that starts http://, https://, /api/ or /v<digit>/, in text
    order. offset to end is the span of the quoted literal in text, quotes included; literal is its value without the
    user part of a URL, the query, the fragment and ';name=value' parameters, an e-mail segment written '{id}'. A URL
    whose user part cannot be told from its host or path is left out.

    For excerpts, a caller registers excerpt_copy(text, [(offset, end), ...]) over the spans it records and emits with
    col=offset (or uses analyze()). Registering mask(text) alone is not enough for an excerpt: it keeps the text around
    a literal."""
    for g, m in safety.finditer(_ENDPOINT, text):
        value = m.group(1) or m.group(2) or m.group(3)
        if "://" in value:
            parts = _split_url(value)
            if parts is None:
                continue
            scheme, host, tail = parts
            value = f"{scheme}://{host}" + path_of(tail.split("#", 1)[0].split("?", 1)[0])
        else:
            value = path_of(value.split("#", 1)[0].split("?", 1)[0])
        yield g, g + len(m.group(0)), value
