"""study.web: the web lane (contract 6.5): HAR files, source maps, JavaScript bundles, HTML, and folders of these.

Everything is read through Target and safety, nothing is run or loaded. From a HAR only names and shapes are stored:
no header value, cookie, query value or body value. sourcesContent of a source map is scanned in memory and never
written. A lane keeps nothing between runs.

Not read: a <script> with a data-type="text/..." attribute is taken as that type and not scanned; a secret in a base64
body that is not JSON is not reported; when the time limit stops a file, its secret.embedded records and whatever was
not yet emitted are lost, and a study note says so.

Imports study.safety, study.keys and study.jsscan only.
"""
import base64
import calendar
import json
import re
import string
from urllib.parse import unquote_plus, urlsplit

from bp.study import jsscan, keys, safety

LANE = "web"
FORMATS = "a .har, .map, .js, .mjs or .html file, or a folder of them"
KINDS = dict(jsscan.KINDS, **{
    "web.endpoint": "a request the app made, from a HAR recording",
    "web.payload-shape": "the key names and types of a JSON request or response body",
    "web.auth-step": "a request of the sign-in or token flow",
    "web.host": "a host other than the page's own that the app called",
    "web.page": "a page the recording loaded",
    "web.source-module": "a folder of the original sources, from a source map",
    "secret.embedded": "a credential-like string embedded in a file",
})

SUFFIXES = (".har", ".map", ".js", ".mjs", ".html")
NOT_JSON = "body not parseable as JSON; not shaped"
TOO_DEEP = "body nested deeper than the parser allows; not shaped"
NOT_BASE64 = "body not valid base64; not shaped"
_SCHEMES = ("http", "https", "ws", "wss")

# matched against one path, one tag or one tag name; the auth words are case-sensitive, as 6.5 writes them
_AUTH_PATH = re.compile(r"login|logout|auth|token|session|oauth|signin|signup|sso|2fa|otp")
_SCRIPT_OPEN = re.compile(r"(?i)<script(?=[\s/>])")
_SCRIPT_CLOSE = re.compile(r"(?i)</script(?=[\s/>])")
_SCRIPT_TYPE = re.compile(r'''(?i)type\s{0,8}=\s{0,8}["']?([A-Za-z0-9.+/-]{0,80})''')

_DATA_SCRIPTS = ("application/json", "application/ld+json", "importmap", "speculationrules", "text/template",
                 "text/x-template", "text/html")


def detect(path):
    """A folder, or a file with one of the extensions the lane reads."""
    return path.is_dir() or path.suffix.lower() in SUFFIXES


STOPPED = "the reading stopped inside a file; not all of its records, secret findings included, are stored"
LEFT_OUT = ("{} path literals that name a file on a computer were not recorded as routes",
            "{} query parameters that are a value written as a name were not recorded")


def run(target, em, opts):
    left = [0, 0]  # LEFT_OUT, over every file
    if target.kind == "folder":
        for rel in target.files():
            suffix = _suffix(rel)
            if suffix in SUFFIXES:
                _file(target, em, rel, suffix, left)
    else:
        _file(target, em, ".", _suffix(target.name), left)
    for note, count in zip(LEFT_OUT, left):
        if count:
            em.note(note.format(count))


def _suffix(name):
    name = name.rsplit("/", 1)[-1].lower()
    dot = name.rfind(".")
    return name[dot:] if dot >= 0 else ""


def _file(target, em, rel, suffix, left):
    em.budget.check_time()
    try:
        data = target.read(rel, em.budget.limits["textBytes"])
        if suffix not in (".har", ".map") and jsscan.is_hermes(data):
            jsscan.emit_hermes(rel, target.digest_of(rel, data), em)
            return
        text, replaced = safety.decode_text(data)
    except safety.Skip as e:
        em.skip(rel, e.reason, e.note)
        return
    f = _File(em, rel, target.digest_of(rel, data), replaced)
    pieces = []  # texts embedded in this one, scanned for secrets too
    done = False
    try:
        try:
            if suffix == ".har":
                _har(f, _parse(text), pieces)
            elif suffix == ".map":
                _source_map(f, _parse(text), pieces)
            elif suffix == ".html":
                _html(f, text)
            else:
                f.files += jsscan.analyze(text, rel, f.digest, em, replaced=replaced)
        except RecursionError:
            em.skip(rel, "depth")
        except safety.PARSE_ERRORS:
            em.skip(rel, "malformed")
        _secrets(f, text, pieces)
        done = True
    finally:  # a Stop goes on to the engine; the note says what it cost
        if not done:
            em.note(STOPPED, force=True)
        left[0] += f.files
        left[1] += f.queries


class _File:
    """The file being read: what each of its records shares."""

    def __init__(self, em, rel, digest, replaced):
        self.em, self.rel, self.digest, self.replaced = em, rel, digest, replaced
        self.files = self.queries = 0  # what was left out (LEFT_OUT)

    def emit(self, kind, key, claim, data, limitations=(), excerpt=None):
        self.em.budget.check_time()
        lims = tuple(limitations) + ((safety.UTF8_NOTE,) if self.replaced else ())
        self.em.emit(kind, key, claim, path=self.rel, digest=self.digest, data=data, limitations=lims,
                     excerpt=excerpt, coverage="partial" if self.replaced else "complete")


def _secrets(f, text, pieces):
    """One secret.embedded record per pattern (6.2). The count is that of the file's text, or that of its embedded
    texts when they show more (a key written with JSON escapes is only seen decoded)."""
    found = safety.scrub(text)[1]
    inside = []
    for piece in pieces:
        f.em.budget.check_time()
        inside += safety.scrub(piece)[1]
    for name in sorted(set(found) | set(inside)):
        f.emit("secret.embedded", f"{name}@{f.rel}", f"A credential-like string ({name}) is embedded in {f.rel}.",
               {"count": max(found.count(name), inside.count(name))})


# ------------------------------------------------------------------------------------------------ JSON

def _int(text):
    return int(text) if len(text) <= 30 else 0.0  # a very long integer is slow to convert on Python 3.10


def _float(text):
    return float(text) if len(text) <= 100 else 0.0


def _parse(text):
    """json.loads with bounded number conversion."""
    return json.loads(text, parse_int=_int, parse_float=_float)


def _obj(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


# ------------------------------------------------------------------------------------------------ HAR

def _url(url):
    """(host, path template, path before templating) of an http(s) or ws(s) URL, or None."""
    if not isinstance(url, str) or jsscan._split_url(url) is None:
        return None
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - a port that is not a number: the URL is not what it looks like
    except ValueError:
        return None
    if parts.scheme.lower() not in _SCHEMES:
        return None
    host = keys.url_host(url)
    if not host or len(host) > 255 or not all(c.isalnum() or c in ".-_:[]" for c in host):
        return None
    path = jsscan.path_of(parts.path or "/")
    return host, keys.path_template(path, concrete=True), path


def _mime(value):
    """A mime type without its parameters, lower-cased; None for anything that is not one (a header value that is not
    of the form type/subtype is never stored)."""
    if not isinstance(value, str):
        return None
    mime = value.split(";", 1)[0].strip().lower()
    main, slash, sub = mime.partition("/")
    if not (slash and main and sub) or len(mime) > 100 or not mime.isascii() \
            or not all(c.isalnum() or c in "+-._" for c in main + sub):
        return None
    return mime


def _is_json(mime):
    return mime is not None and (mime == "application/json" or mime.endswith("+json"))


def _when(value):
    """A sortable form of startedDateTime (ISO 8601); entries without a usable one sort last, in file order."""
    if not isinstance(value, str) or not 19 <= len(value) <= 40:
        return (1, 0, "")
    digits = value[0:4] + value[5:7] + value[8:10] + value[11:13] + value[14:16] + value[17:19]
    if not (digits.isascii() and digits.isdigit() and value[4] == value[7] == "-" and value[13] == value[16] == ":"):
        return (1, 0, "")
    rest, fraction = value[19:], ""
    if rest.startswith("."):
        end = 1
        while end < len(rest) and rest[end] in "0123456789":
            end += 1
        fraction, rest = rest[1:end], rest[end:]
    offset = 0
    zone = rest.replace(":", "")
    if len(zone) == 5 and zone[0] in "+-" and zone[1:].isascii() and zone[1:].isdigit():
        offset = (int(zone[1:3]) * 60 + int(zone[3:])) * 60 * (1 if zone[0] == "+" else -1)
    parts = [int(digits[0:4])] + [int(digits[i:i + 2]) for i in range(4, 14, 2)]
    if not 1 <= parts[1] <= 12 or parts[0] < 1:
        return (1, 0, "")
    return (0, calendar.timegm(parts + [0, 0, 0]) - offset, fraction.ljust(12, "0")[:12])


def _headers(message):
    for h in _list(message.get("headers")):
        h = _obj(h)
        name, value = h.get("name"), h.get("value")
        if isinstance(name, str):
            yield name.lower(), value if isinstance(value, str) else ""


def _auth_scheme(request):
    for name, value in _headers(request):
        if name == "authorization":
            word = value[:16].split(" ", 1)[0].lower()
            return {"bearer": "Bearer", "basic": "Basic"}.get(word)
    return None


def _sets_cookie(response):
    return bool(_list(response.get("cookies"))) or any(n == "set-cookie" for n, _ in _headers(response))


def _is_id_key(key):
    """True for a JSON key that is an identifier or holds an e-mail address: all digits, a UUID, 16 or more hex
    characters, or 20 or more base64url characters with at least one digit. A long key of letters, '_' and '-' is a
    field name (keys.path_template, which is for path segments, would write it {id})."""
    if jsscan.hide_emails(key) != key:
        return True
    if not key or not key.isascii():
        return False
    hexadecimal = all(c in string.hexdigits for c in key)
    uuid = len(key) == 36 and all(c == "-" if i in (8, 13, 18, 23) else c in string.hexdigits
                                  for i, c in enumerate(key))
    token = len(key) >= 20 and all(c.isalnum() or c in "_-" for c in key) and any(c.isdigit() for c in key)
    return key.isdigit() or uuid or (hexadecimal and len(key) >= 16) or token


def _is_value(name):
    """A query "name" that is really a value: the whole holds an e-mail address, or a part of it between dots or
    slashes is id-like (_is_id_key). In a dotted name a number of up to four digits is an index ('page.1')."""
    plain = name.replace("%3D", "=").replace("%3d", "=").rstrip("=")
    parts = plain.replace("/", ".").split(".")
    if jsscan.hide_emails(plain) != plain:
        return True
    return any(_is_id_key(p.rstrip("=")) and not (len(parts) > 1 and p.isdigit() and len(p) <= 4) for p in parts)


def _query_names(f, request, url):
    """The names of the query parameters that were sent with '='. A token written without '=' (no value field, or so
    in the URL) is not a name, and a name that looks like a value (_is_value) is not kept: both are counted."""
    bare = {unquote_plus(p) for p in urlsplit(url).query.split("&") if p and "=" not in p}
    for q in _list(request.get("queryString")):
        q = _obj(q)
        name = q.get("name")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(q.get("value"), str) or name in bare or len(name) > 100 or _is_value(name):
            f.queries += 1
            continue
        yield name


def _merge(a, b):
    """Two shapes that now share the key {id}: the keys of both objects; else the first."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            out[k] = _merge(out[k], v) if k in out else v
        return out
    if isinstance(a, list) and isinstance(b, list):
        return [_merge(a[0], b[0])] if a and b else a or b
    return a


def _clean_shape(shape):
    """The shape with every key name that _is_id_key accepts written {id}; such siblings become one entry."""
    if isinstance(shape, dict):
        out = {}
        for k, v in shape.items():
            k = "{id}" if _is_id_key(k) else k
            v = _clean_shape(v)
            out[k] = _merge(out[k], v) if k in out else v
        return out
    if isinstance(shape, list):
        return [_clean_shape(v) for v in shape]
    return shape


def _body(container, encoded, pieces):
    """(shape, cut, limitation) of a JSON body (reading rule 4); shape None when there is none."""
    text = container.get("text")
    if not isinstance(text, str) or not text:
        return None, False, None
    if encoded:
        try:
            text = base64.b64decode(text, validate=True).decode("utf-8", errors="replace")
        except ValueError:  # binascii.Error included
            return None, False, NOT_BASE64
    pieces.append(text)  # a secret written with JSON escapes inside the body is only seen decoded
    try:
        value = _parse(text.lstrip("\ufeff"))
    except RecursionError:
        return None, False, TOO_DEEP
    except ValueError:
        return None, False, NOT_JSON
    shape, cut = keys.json_shape_info(value)
    return _clean_shape(shape), cut, None


def _har(f, doc, pieces):
    log = doc.get("log") if isinstance(doc, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    if not isinstance(entries, list):
        f.em.skip(f.rel, "malformed", "a .har file without a log.entries list")
        return
    endpoints, shapes, auth, hosts, pages, page_hosts = {}, {}, {}, {}, {}, {}
    ignored = unsafe = 0
    for index, entry in enumerate(entries):
        f.em.budget.check_time()
        entry = _obj(entry)
        request, response = entry.get("request"), entry.get("response")
        if not isinstance(request, dict) or not isinstance(response, dict):
            f.em.skip(f"log.entries[{index}]", "malformed")
            continue
        method, url = request.get("method"), request.get("url")
        if not (isinstance(method, str) and 0 < len(method) <= 20 and method.isascii() and method.isalpha()
                and isinstance(url, str)):
            f.em.skip(f"log.entries[{index}]", "malformed")
            continue
        target = _url(url)
        if target is None:
            scheme, sep, _ = url.partition("://")
            if sep and scheme.lower() in _SCHEMES:
                unsafe += 1
            else:
                ignored += 1
            continue
        host, path, untemplated = target
        verb = keys.route_key(method, "/").split(" ", 1)[0]
        key = f"{verb} {host}{path}"
        e = endpoints.setdefault(key, {"statuses": set(), "request": set(), "response": set(), "count": 0,
                                       "query": set(), "limitations": {}})
        e["count"] += 1
        status = response.get("status")
        if type(status) is int and 0 <= status <= 999:
            e["statuses"].add(status)
        e["query"].update(_query_names(f, request, url))
        post, content = _obj(request.get("postData")), _obj(response.get("content"))
        request_mime, response_mime = _mime(post.get("mimeType")), _mime(content.get("mimeType"))
        for side, mime, container, encoded in (
                ("request", request_mime, post, False),
                ("response", response_mime, content, content.get("encoding") == "base64")):
            if mime is None:
                continue
            e[side].add(mime)
            if not _is_json(mime):
                continue
            shape, cut, problem = _body(container, encoded, pieces)
            if problem:
                e["limitations"][problem] = None
            if shape is None:
                continue
            ok = type(status) is int and 200 <= status < 300
            old = shapes.get((key, side))
            if old is None or (ok and not old[2]):  # the first successful entry's body, else the first body
                shapes[(key, side)] = (shape, cut, ok)
        hosts[host] = hosts.get(host, 0) + 1
        if response_mime == "text/html":
            pages[host + path] = None
            page_hosts[host] = page_hosts.get(host, 0) + 1
        if _AUTH_PATH.search(untemplated):  # before templating: a long segment is {id} after it
            step = auth.setdefault(key, {"first": None, "cookie": False, "scheme": None})
            order = (_when(entry.get("startedDateTime")), index)
            scheme = _auth_scheme(request)
            if step["first"] is None or order < step["first"]:
                step["first"] = order
            if scheme and (step["scheme"] is None or order < step["scheme"][0]):
                step["scheme"] = (order, scheme)
            step["cookie"] = step["cookie"] or _sets_cookie(response)
    if ignored:
        f.em.note(f"{ignored} HAR entries without an http or websocket URL were not recorded")
    if unsafe:
        f.em.note(f"{unsafe} URLs could not be read safely and were left out")
    for key in sorted(endpoints):
        e = endpoints[key]
        f.emit("web.endpoint", key, f"The app requests {key}.",
               {"statuses": sorted(e["statuses"]), "requestTypes": sorted(e["request"]),
                "responseTypes": sorted(e["response"]), "count": e["count"], "queryParams": sorted(e["query"])},
               e["limitations"])
    for key, side in sorted(shapes):
        shape, cut, _ = shapes[(key, side)]
        f.emit("web.payload-shape", f"{key} {side}", f"The {side} body of {key} has this shape.", {"shape": shape},
               (safety.deeper_note(4),) if cut else ())
    for order, key in enumerate(sorted(auth, key=lambda k: auth[k]["first"]), 1):
        step = auth[key]
        f.emit("web.auth-step", key, f"{key} is a step of signing in or of token handling.",
               {"order": order, "sets-cookie": step["cookie"],
                "auth-scheme": step["scheme"][1] if step["scheme"] else None})
    main = min(page_hosts, key=lambda h: (-page_hosts[h], h)) if page_hosts else None
    for host in sorted(hosts):  # with no page host there is nothing to differ from: no web.host
        if main is not None and host != main:
            f.emit("web.host", host, f"The recording also calls the host {host}.", {"count": hosts[host]})
    for page in sorted(pages):
        f.emit("web.page", page, f"The recording loads the page {page}.", {})


# ------------------------------------------------------------------------------------------------ source maps

def _segments(source):
    """The folder and file segments of one `sources` entry, or None when it points outside the project: absolute, a
    drive letter, '..', a file: URL, or a home folder (which would name a user)."""
    s = source.replace("\\", "/")
    if s.startswith("/") or (s[1:2] in (":", "|") and s[:1].isalpha()):
        return None
    head, sep, rest = s.partition("://")
    if sep and head and head[0].isalpha() and all(c.isalnum() or c in "+.-" for c in head):
        if head.lower() == "file":
            return None
        if head.lower() in _SCHEMES:  # a real URL: its user part, query and fragment are not part of a folder name
            url = jsscan._split_url(s)
            if url is None:
                return None
            rest = url[1] + url[2].split("?", 1)[0].split("#", 1)[0]
        s = rest[1:] if rest.startswith("/") else rest
        if s.startswith("/"):
            return None
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if ".." in parts or any(len(p) == 2 and p[1] in (":", "|") and p[0].isalpha() for p in parts):
        return None
    if len(parts) > 2 and parts[0].lower() in ("users", "home"):
        return None
    return parts


def _frameworks_of(parts):
    for i, part in enumerate(parts):
        after = parts[i + 1] if i + 1 < len(parts) else ""
        if part == "node_modules" and after in ("react", "vue", "svelte"):
            yield after
        elif part == "next" and after == "dist":
            yield "next"
        elif part == "@angular":
            yield "angular"


def _source_map(f, doc, pieces):
    if isinstance(doc, dict) and isinstance(doc.get("sections"), list) and "sources" not in doc:
        f.em.skip(f.rel, "unsupported", "an index source map (sections) is not read")
        return
    sources = doc.get("sources") if isinstance(doc, dict) else None
    if not isinstance(sources, list):
        f.em.skip(f.rel, "malformed", "a .map file without a sources list")
        return
    modules, frameworks = {}, set()
    for i, source in enumerate(sources):
        if not i % 256:
            f.em.budget.check_time()
        if not isinstance(source, str) or not source:
            continue
        # a framework shows in any path, also one that points outside the project ('../../node_modules/react')
        frameworks.update(_frameworks_of(source.replace("\\", "/").split("/")))
        parts = _segments(source)
        if parts is None:
            module = "(outside)"
        elif not parts:
            continue
        else:
            module = jsscan.hide_emails("/".join(parts[:-1][:2])) or "(root)"
        modules[module] = modules.get(module, 0) + 1
    for module in sorted(modules):
        f.emit("web.source-module", module, f"The source map lists original sources under {module}.",
               {"sources": modules[module]})
    for name in sorted(frameworks):
        f.emit("web.framework", name, f"The app uses {name}.", {"from": "source-map"})
    contents = _list(doc.get("sourcesContent"))
    for i, content in enumerate(contents):
        f.em.budget.check_time()
        if content is None:
            continue
        if not isinstance(content, str):
            f.em.note(f"sourcesContent[{i}] is not a string; not scanned")
            continue
        if "\x00" in content[:8192]:
            f.em.note(f"sourcesContent[{i}] is binary; not scanned")
            continue
        content = safety.clean_text(content.lstrip("\ufeff"))
        pieces.append(content)
        f.files += jsscan.analyze(content, f.rel, f.digest, f.em, embedded=True, replaced=f.replaced)


# ------------------------------------------------------------------------------------------------ HTML

def _scripts(f, text):
    """(open tag, body) of every script element; an unclosed one runs to the end of the text (reading rule 2)."""
    end = 0
    for i, (g, _) in enumerate(safety.finditer(_SCRIPT_OPEN, text)):
        if not i % 256:
            f.em.budget.check_time()
        if g < end:
            continue
        close = text.find(">", g)
        if close < 0:
            return
        found = _SCRIPT_CLOSE.search(text, close + 1)
        end = found.start() if found else len(text)
        yield text[g:min(close + 1, g + 1024)], text[close + 1:end]


def _html(f, text):
    jsscan.framework_markers(text, f.rel, f.digest, f.em, source="html", replaced=f.replaced)
    for tag, body in _scripts(f, text):
        f.em.budget.check_time()
        if not body.strip():
            continue
        if "__NEXT_DATA__" in tag:
            _next_data(f, body)
            continue
        kind = _SCRIPT_TYPE.search(tag)
        if kind and kind.group(1).lower() in _DATA_SCRIPTS:
            continue
        f.files += jsscan.analyze(body, f.rel, f.digest, f.em, embedded=True, replaced=f.replaced, source="html",
                                  markers=False)


def _next_data(f, body):
    """The page of a Next.js __NEXT_DATA__ block (embedded JSON: a failure affects only this block)."""
    try:
        doc = _parse(body)
    except (ValueError, RecursionError):
        return
    page = _obj(doc).get("page")
    if not isinstance(page, str) or not page.startswith("/") or len(page) > 200 or any(c.isspace() for c in page):
        return
    if jsscan._is_file_path(page):
        f.files += 1
        return
    page = jsscan.path_of(page.split("?", 1)[0].split("#", 1)[0])
    key = keys.path_template(page)
    # the excerpt is the value itself, never the line: the block around it holds the page's data
    f.emit("web.route", key, f"The app has the route {key}.", {}, excerpt=page)
