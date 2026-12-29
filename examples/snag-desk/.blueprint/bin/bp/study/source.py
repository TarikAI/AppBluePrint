"""study.source: the source lane (contract 6.4). It reads a folder of source code and emits languages, frameworks, entry
files, routes, environment variables, tables, tests and embedded secrets, and hands the engine the import graph
(graph.json) that `study trace` walks.

Static only: nothing of the target is run, imported, installed or resolved outside the folder. The one git call is
core.git_ls_files on the project root. Every file is read through target.read.

How the text is read. Comments are blanked and string literals located by one linear scanner per language family
(_scan), so a commented-out import or a route in a doc string is not reported as a fact; offsets and lines do not move.
Patterns start with a literal and run through safety.finditer; what follows a match (a literal, a list of names, the
closing parenthesis) is read by hand. A route is the path as written at that place: a prefix added where a router is
mounted is not applied.

Order. Manifests that decide how other files are read (package.json, tsconfig.json, go.mod) and schema files come
first, then every other file, both in sorted order. The listing is complete before anything is read, so an import can be
resolved the moment it is seen. run() never catches Stop: the work after a limit sits in `finally`, looks at no budget,
and hands over the graph of the files read, with a study note that says how many were not.
"""
import json
import os
import re
import xml.etree.ElementTree as ET
from array import array
from bisect import bisect_left, bisect_right

from bp import core, data as data_scan, evidence, plan as plan_module
from bp.globs import glob_match, pattern_instance_rx
from bp.status import folder_rule_segments
from bp.study import jsscan, keys, safety

LANE = "source"
KINDS = {
    "source.language": "a programming language of the folder, with its files and bytes",
    "source.framework": "a framework a manifest of the folder names",
    "source.entry": "a file or screen the program starts from",
    "source.route": "a route the code declares",
    "source.env": "an environment variable the code reads",
    "source.table": "a database table a schema file defines or the code uses",
    "source.test": "a test file, with the files it imports",
    "secret.embedded": "a credential-like string in a file (never its value)",
}
FORMATS = "a folder (the project root, or another checkout)"

MANIFEST_EXT = (".json", ".toml", ".yaml", ".yml", ".gradle", ".kts", ".xml", ".html", ".md")   # 6.4, beside SCAN_EXT
MANIFEST_NAMES = ("Gemfile", "go.mod", "pubspec.yaml")
JS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")   # also the order extensions are tried in (6.4)
UNCLOSED = "input ends inside an unclosed block"          # reading rule 2
VCS = frozenset(safety.VCS_FOLDERS)
LITERAL_MAX = 2048                                        # reading rule 7
EXPR_LINES = 64        # lines of an expression an excerpt is made of: 16 methods, one a line, with room for comments
HELD_MAX = 2000        # records of a file held back for a place with an excerpt: stored in about 0.1 s after a stop
LOCAL_MAX = 10_000     # texts whose check for a folder of this machine is remembered
CALL_MAX = 4096        # how far into a call its methods= argument is looked for
ALIAS_MAX = 1000       # tsconfig path aliases read per file
TARGETS_MAX = 20       # and paths of one alias
METHODS_MAX = 16       # methods of one route: each is a key that holds the whole path
METHOD_LEN = 20
FIRST = ("package.json", "tsconfig.json", "go.mod")
GIT_GONE = "git lists files that are not in the folder (deleted, or a name this tool cannot read); they were not read"
GRAPH = "graph.json"
GIT_EMPTY = "git lists no file here (a repository around it may ignore the folder); it was listed instead"


def detect(path):
    return path.is_dir()


# ------------------------------------------------------------------------------------------------ the text of a file

_HOT_JS = re.compile(r"[\"'`/]")
_HOT_JS_TEMPLATE = re.compile(r"[\"'`/{}]")
_HOT_C = re.compile(r"[\"'`/]")
_HOT_HASH = re.compile(r"[\"'#]")
_HOT_BOTH = re.compile(r"[\"'#/]")
_HOT_SQL = re.compile(r"[\"'/-]")
_STRING_STOP = {'"': re.compile(r"[\"\\\n]"), "'": re.compile(r"['\\\n]")}
_TEMPLATE_STOP = re.compile(r"[`\\$]")
_REGEX_STOP = re.compile(r"[/\\\n\[\]]")
_BLOCK_EDGE = re.compile(r"/\*|\*/")
_TESTED = re.compile(r"/[^/\n*][^/\n]{0,200}/[dgimsuvy]{0,8}\s{0,20}\.\s{0,20}(?:test|exec)\s{0,20}\(")
_REGEX_WORDS = ("return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else", "do", "instanceof",
                "yield", "await")

# (what may start a token, line comment marks, block comments: 0 none, 1 plain, 2 nested, triple quotes, back quotes are
# raw strings, single quotes are Rust's, a backslash escapes in a string, a string may hold line breaks)
_FAMILIES = {
    "python": (_HOT_HASH, ("#",), 0, True, False, False, True, False),
    "hash": (_HOT_HASH, ("#",), 0, True, False, False, True, False),
    "c": (_HOT_C, ("//",), 1, True, False, False, True, False),
    "nested": (_HOT_C, ("//",), 2, True, False, False, True, False),
    "go": (_HOT_C, ("//",), 1, False, True, False, True, False),
    "rust": (_HOT_C, ("//",), 2, False, False, True, True, True),
    "php": (_HOT_BOTH, ("//", "#"), 1, False, False, False, True, False),
    "sql": (_HOT_SQL, ("--",), 1, False, False, False, False, False),
}
_FAMILY_OF = {".py": "python", ".rb": "hash", ".ex": "hash", ".exs": "hash", ".toml": "hash", ".java": "c", ".cs": "c",
              ".prisma": "c", ".gradle": "c", ".kts": "nested", ".kt": "nested", ".swift": "nested", ".dart": "nested",
              ".scala": "nested", ".go": "go", ".rs": "rust", ".php": "php", ".sql": "sql"}


class _Code:
    """A text with its comments blanked (same length, same lines) and the places of its string literals."""

    def __init__(self, text, check=None):
        self.text = text
        self.code = text
        self.check = check or (lambda: None)     # Budget.check_time: raises Stop when the time is up
        self.starts, self.ends = array("q"), array("q")
        self.unclosed = False     # it ends inside a block comment or a string that may hold line breaks
        self._parts, self._last = [], 0
        self._lines = self._opens = self._closes = None

    def ticks(self, items):
        """items, with a look at the time limit every 256 of them: one file can hold a million matches."""
        for n, item in enumerate(items):
            if not n & 255:
                self.check()
            yield item

    def matches(self, rx):
        """safety.finditer over the code, inside the time limit."""
        return self.ticks(safety.finditer(rx, self.code))

    def string(self, start, end):
        self.starts.append(start)
        self.ends.append(end)

    def blank(self, start, end):
        gone = self.text[start:end]
        self._parts.append(self.text[self._last:start])
        self._parts.append("\n".join(" " * len(x) for x in gone.split("\n")) if "\n" in gone else " " * len(gone))
        self._last = end

    def done(self):
        if self._parts:
            self._parts.append(self.text[self._last:])
            self.code = "".join(self._parts)
        self._parts = []
        return self

    def in_string(self, offset):
        k = bisect_right(self.starts, offset) - 1
        return k >= 0 and self.ends[k] > offset

    def line_start(self, offset):
        """(line number from 1, offset of its first character)."""
        if self._lines is None:
            self._lines, i = array("q", [0]), self.text.find("\n")
            while i >= 0:
                self._lines.append(i + 1)
                i = self.text.find("\n", i + 1)
        k = bisect_right(self._lines, offset)
        return k, self._lines[k - 1]

    def close_of(self, offset):
        """The offset of the parenthesis that closes the one at offset, or None. All pairs are found once."""
        if self._opens is None:
            self._opens, self._closes, stack, k = array("q"), array("q"), [], 0
            for m in self.ticks(_PAREN.finditer(self.code)):
                at = m.start()
                while k < len(self.ends) and self.ends[k] <= at:
                    k += 1
                if k < len(self.starts) and self.starts[k] <= at:
                    continue  # inside a string
                if m.group() == "(":
                    stack.append(len(self._opens))
                    self._opens.append(at)
                    self._closes.append(-1)
                elif stack:
                    self._closes[stack.pop()] = at
        k = bisect_left(self._opens, offset)
        found = k < len(self._opens) and self._opens[k] == offset and self._closes[k] >= 0
        return self._closes[k] if found else None


_PAREN = re.compile(r"[()]")


def _string_end(text, start, escapes, breaks):
    """(end of the string literal that opens at start, None), or (None, where to give up): the line feed that cuts it,
    or the end of the text."""
    quote, i, stop = text[start], start + 1, _STRING_STOP[text[start]]
    while True:
        m = stop.search(text, i)
        if m is None:
            return None, len(text)
        c, i = m.group(), m.end()
        if c == quote:
            return i, None
        if c == "\\":
            if escapes:
                i += 2 if text.startswith("\r\n", i) else 1
        elif not breaks:
            return None, i - 1


def _block_end(text, start, nested):
    """The end of the block comment that opens at start, or None when it never closes."""
    if not nested:
        end = text.find("*/", start + 2)
        return end + 2 if end >= 0 else None
    depth = 1
    for m in _BLOCK_EDGE.finditer(text, start + 2):
        depth += 1 if m.group() == "/*" else -1
        if not depth:
            return m.end()
    return None


def _scan(text, family, check=None):
    """The _Code of a text. family is a key of _FAMILIES, "js", or None (nothing is known: the text as it is). check
    looks at the time limit; it is called about every 64 KiB."""
    out = _Code(text, check)
    if family is None:
        return out
    if family == "js":
        return _scan_js(out)
    hot, marks, block, triple, raw_back, rust, escapes, breaks = _FAMILIES[family]
    pos, n, dead, looked = 0, len(text), {}, 0
    while True:
        m = hot.search(text, pos)
        if m is None:
            return out.done()
        i, c = m.start(), m.group()
        pos = i + 1
        if i >= looked:
            looked = i + safety.WINDOW
            out.check()
        if c in "\"'`":
            if i < dead.get(c, 0):
                continue
            if c == "`":
                end = text.find("`", i + 1) + 1 if raw_back else pos
                if raw_back:
                    out.unclosed = out.unclosed or not end
                    out.string(i, end or n)
                    pos = end or n
                continue
            if rust and c == "'":  # a character, else a lifetime ('a)
                if text.startswith("\\", i + 1):
                    end = text.find("'", i + 3, i + 14)
                    pos = end + 1 if end > 0 else pos
                elif text.startswith("'", i + 2):
                    pos = i + 3
                continue
            if triple and text.startswith(c * 3, i):
                end = i + 3
                while True:
                    end = text.find(c * 3, end)
                    if end < 0 or not _escaped(text, end, i + 3):
                        break
                    end += 1
                out.unclosed = out.unclosed or end < 0
                pos = end + 3 if end >= 0 else n
                out.string(i, pos)
                continue
            if rust:
                k = i
                while k and text[k - 1] == "#":
                    k -= 1
                if k and text[k - 1] == "r" and (k < 2 or text[k - 2] in "bc" or not _word(text[k - 2])):
                    end = text.find('"' + "#" * (i - k), i + 1)
                    out.unclosed = out.unclosed or end < 0
                    pos = end + 1 + i - k if end >= 0 else n
                    out.string(i, pos)
                    continue
            end, stop = _string_end(text, i, escapes, breaks)
            if end is None:
                if breaks:
                    out.unclosed = True
                dead[c] = stop  # a stray quote: the line is read on as code, and other quotes of this kind in it too
                continue
            out.string(i, end)
            pos = end
        elif text.startswith(marks, i) and not (c == "#" and text.startswith("#[", i) and "//" in marks):
            end = text.find("\n", i)
            pos = end if end >= 0 else n
            out.blank(i, pos)
        elif block and text.startswith("/*", i):
            end = _block_end(text, i, block == 2)
            out.unclosed = out.unclosed or end is None
            pos = n if end is None else end
            out.blank(i, pos)


def _escaped(text, at, floor):
    """True when an odd run of backslashes stands before at (not before floor)."""
    k = at
    while k > floor and text[k - 1] == "\\":
        k -= 1
    return (at - k) % 2 == 1


def _word(c):
    return c == "_" or c == "$" or c.isalnum()


def _regex_here(text, i, before, carry):
    """True when a '/' at i would open a regular expression: judged by what stands before it, from offset `before`, the
    end of the last string or comment; carry is the answer there."""
    end = i
    while end > before and text[end - 1].isspace():
        end -= 1
    if end == before:
        return carry
    c = text[end - 1]
    if c in "(,=:[!&|?{};~^+-*%":
        return True
    if c == ">":
        return text.startswith("=>", end - 2) and end - 2 >= before  # an arrow's body; another '>' ends a JSX tag
    if c == ")":  # `if (x) /["']/.test(y)`: no division reads like that. Any other '/' after ')' is taken as one
        return _TESTED.match(text, i) is not None
    if not c.isalpha():
        return False  # a digit, '<' of a closing JSX tag
    k = end
    while k > before and end - k < 12 and _word(text[k - 1]):
        k -= 1
    return text[k:end] in _REGEX_WORDS and text[max(0, k - 1):k] != "."


def _regex_end(text, i):
    """The end of the regular expression literal at i, or None when the line ends first."""
    pos, inside = i + 1, False
    while True:
        m = _REGEX_STOP.search(text, pos)
        if m is None or m.group() == "\n":
            return None
        c, pos = m.group(), m.end()
        if c == "\\":
            pos += 1
        elif c == "[":
            inside = True
        elif c == "]":
            inside = False
        elif not inside:
            return pos


def _scan_js(out):
    """JavaScript and TypeScript: comments, strings, regular expressions, and templates whose ${...} parts are code. A
    template that never closes is read once more as code from after its back quote (a stray one in JSX text)."""
    text, n = out.text, len(out.text)
    pos, last, dead, stack, first, templates, looked = 0, 0, {}, [], None, True, 0
    carry = True  # whether a '/' at `last` opens a regular expression: not right after a string or a template

    def template(start, i):
        """Read a template from i; the offset where code goes on, or None at the end of the text."""
        while True:
            m = _TEMPLATE_STOP.search(text, i)
            if m is None:
                return None
            c, i = m.group(), m.end()
            if c == "\\":
                i += 1
            elif c == "`":
                out.string(start, i)
                return i
            elif text.startswith("{", i):
                stack.append(0)
                out.string(start, i + 1)
                return i + 1

    while True:
        m = (_HOT_JS_TEMPLATE if stack else _HOT_JS).search(text, pos)
        if m is None:
            if not stack:
                return out.done()
            i, c, end = n, "", None
        else:
            i, c = m.start(), m.group()
            end = pos = i + 1
            if i >= looked:
                looked = i + safety.WINDOW
                out.check()
        if c == "{":
            stack[-1] += 1
            continue
        if c == "}" and stack[-1]:
            stack[-1] -= 1
            continue
        if c == "}" or (c == "`" and templates):
            if c == "}":
                stack.pop()
            elif not stack:
                first = (i, len(out._parts), out._last, len(out.starts))
            end = template(i, i + 1)
        if end is None:  # a template is still open at the end of the text
            i, parts, out._last, strings = first
            del out._parts[parts:], out.starts[strings:], out.ends[strings:], stack[:]
            out.unclosed, templates = True, False
            pos = last = i + 1
            carry = False
            continue
        if c in "}`":
            pos = last = end
            carry = text.startswith("${", end - 2)  # it stopped at an expression, which begins here
        elif c in "\"'":
            if i < dead.get(c, 0):
                continue
            end, stop = _string_end(text, i, True, False)
            if end is None:
                dead[c] = stop  # an apostrophe in JSX text
                continue
            out.string(i, end)
            pos = last = end
            carry = False
        elif text.startswith("//", i):
            carry = _regex_here(text, i, last, carry)
            end = text.find("\n", i)
            pos = last = end if end >= 0 else n
            out.blank(i, pos)
        elif text.startswith("/*", i):
            carry = _regex_here(text, i, last, carry)
            end = _block_end(text, i, False)
            out.unclosed = out.unclosed or end is None
            pos = last = n if end is None else end
            out.blank(i, pos)
        elif i >= dead.get("/", 0) and _regex_here(text, i, last, carry):
            end = _regex_end(text, i)
            if end is None:
                stop = text.find("\n", i)
                dead["/"] = stop if stop >= 0 else n
                continue
            out.string(i, end)
            pos = last = end
            carry = False


# ------------------------------------------------------------------------------------------------ small readers

_SPACE = re.compile(r"\s*")
_INLINE = re.compile(r"(?:[ \t\f]|\\\r?\n)*")


def _skip_space(code, pos):
    return _SPACE.match(code, pos).end()


def _literal(code, pos, quotes="\"'`"):
    """(value, end) of the plain string literal at pos, at most 2,048 characters, without escapes, line breaks or
    ${...} (reading rule 7), or None."""
    c = code[pos:pos + 1]
    if not c or c not in quotes or code.startswith(c * 3, pos):
        return None
    end = code.find(c, pos + 1, pos + 2 + LITERAL_MAX)
    if end < 0:
        return None
    value = code[pos + 1:end]
    if "\\" in value or "\n" in value or (c == "`" and "${" in value):
        return None
    return value, end + 1


def _masked(text):
    """(text with every secret written as letters of one kind, a function that writes <secret:NAME> in their place).
    For a text that is changed before it is stored: the patterns of safety no longer know a key once a name is
    lower-cased, or a route parameter in it is put in braces. The length and the lines stay; the letters have no case,
    count as \\w and do not occur in the text. Of a private key only the BEGIN line is a pattern, so everything after it
    goes when the name is written back."""
    if not safety.scrub(text)[1]:
        return text, lambda name: name
    used, marks = set(text), []
    letters = (chr(c) for c in range(0x4E00, 0x9FA6) if chr(c) not in used)
    for name in safety.SECRET_PATTERNS:
        parts, last, letter = [], 0, None
        for start, end in safety.pattern_spans(name, text):
            if set(text[start:end]) <= {mark for mark, _ in marks}:
                continue            # a key used as a password keeps its own name
            letter = letter or next(letters, chr(0x4E00))
            end = safety.PEM_HEAD.match(text, start).end() if name == "private-key" else end
            parts += [text[last:start], "\n".join(letter * len(x) for x in text[start:end].split("\n"))]
            last = end
        if letter:
            text = "".join(parts) + text[last:]
            marks.append((letter, name))

    def back(name):
        for letter, secret in marks:
            head, found, _ = name.partition(letter)
            if found and secret == "private-key":
                name = f"{head}<secret:{secret}>"
            elif found:
                name = re.sub(letter + "+", f"<secret:{secret}>", name)
        return name
    return text, back


_REGISTRIES = ("npm", "jsr", "node")       # what may stand before a ":" in the name of a package
_TAGS = ("latest", "next", "beta", "alpha", "canary", "rc", "dev", "stable", "experimental")
_MEDIA = {                                  # the media types of a data: URL that are stored
    "application": ("ecmascript", "javascript", "json", "ld+json", "manifest+json", "octet-stream", "pdf", "typescript",
                    "wasm", "x-javascript", "xml"),
    "audio": ("mpeg", "ogg", "wav"), "font": ("otf", "ttf", "woff", "woff2"),
    "image": ("avif", "bmp", "gif", "jpeg", "png", "svg+xml", "webp", "x-icon"),
    "text": ("css", "csv", "ecmascript", "html", "javascript", "jsx", "markdown", "plain", "tsx", "typescript", "xml"),
    "video": ("mp4", "ogg", "webm")}
_DENSE_EXT = (".avif", ".bmp", ".css", ".gif", ".ico", ".jpeg", ".jpg", ".json", ".png", ".svg", ".webp") + JS_EXT


def _data_url(name):
    """The offset of a data: URL in name, or -1: at its start or behind a loader's "!" or a ":". Anywhere else the
    word is one only when a comma follows it."""
    low, pos, comma = name.lower(), 0, name.rfind(",")
    while True:
        pos = low.find("data:", pos)
        if pos < 0 or not pos or low[pos - 1] in "!:" or not low[pos - 1].isalnum() and comma > pos:
            return pos
        pos += 5


def _media_type(rest):
    """The media type at the start of what follows "data:": "type/subtype" when it is a known one, "type" when only that
    is known, else "". A word in the place of the subtype can be anything."""
    kind = rest.partition(",")[0].partition(";")[0]
    top, slash, sub = kind.partition("/")
    if "," not in rest or not slash or top.lower() not in _MEDIA:
        return ""
    return kind if sub.lower() in _MEDIA[top.lower()] else top


def _is_dense(segment):
    """True for the file name of a picture for a denser screen: a name, then @2x.png or @1.5x.png. It reads as an
    e-mail address and is none."""
    name, _, rest = segment.partition("@")
    size, _, ext = rest.rpartition(".")
    whole, dot, part = size[:-1].partition(".")
    if size[-1:] != "x" or "." + ext.lower() not in _DENSE_EXT or not all(c.isalnum() or c in "-_." for c in name):
        return False
    return all(n.isdigit() and len(n) < 3 for n in ([whole, part] if dot else [whole]))


def _certain_host(host):
    """True for what can be nothing but a host: localhost, host:port, or an IPv4 address."""
    url = jsscan._split_url("x://" + host)
    numbers = host.split(".")
    return url is not None and (host.lower() == "localhost" or ":" in host or len(numbers) == 4 and all(
        n.isascii() and n.isdigit() and int(n) < 256 for n in numbers))


def _is_version(text):
    """True for what follows the "@" of a package: a version, a range or one of the usual tags."""
    return text.lstrip("^~<>=vV")[:1].isdigit() or text.lower() in _TAGS


def _holds_user(segment):
    """True when a segment of a path can hold a user part with a password: x:y@z, where x is no registry of packages."""
    user, colon, password = segment.replace("%40", "@").rpartition("@")[0].partition(":")
    return bool(user and colon and password) and user not in _REGISTRIES


def _without_user(name):
    """A name without "://", without the user part before its host. None when it cannot be told whether it has one, or
    where that ends: next.js behind an at sign is a tag or a host."""
    first, slash, rest = name.partition("/")
    user, at, host = first.rpartition("@")
    if at and user and _certain_host(host):
        return None if "@" in rest else host + slash + rest
    prefix, colon, _ = first.partition(":")
    if colon and prefix not in _REGISTRIES and "@" in rest:       # the "/" can be one of the password
        return None
    return None if at and user and not user.endswith(":") and not _is_version(host) else name


def _clean(name):
    """An import specifier or a route path as it may be stored: no user part before a host, no query, no fragment, no
    ';name=value' or '&name=value', and a segment that holds an e-mail address as {id} (jsscan.path_of). Of a data:
    URL only the media type stays. None, for a text to be left out, when it cannot be told where a user part ends, when
    a name=value stays in it, and when a package would get another name."""
    pos = _data_url(name.partition("?")[0])
    if pos >= 0:
        head = _clean(name[:pos]) if pos else ""
        return None if head is None or pos and name[pos - 1] not in "!:" \
            else head + name[pos:pos + 5] + _media_type(name[pos + 5:])
    k = 0
    while name.find("!", k) >= 0 and not any(c in ":?#=" for c in name[k:name.find("!", k)]):    # a loader before it
        k = name.find("!", k) + 1
    first, *rest = ("x:" + name[k:] if name.startswith("//", k) else name[k:]).split("://")
    bare = not rest
    if bare:
        first = _without_user(first)
        if first is None:
            return None
    parts = [first]
    for part in rest:
        authority = part[:min(i for i in (*(part.find(c) for c in "/?#"), len(part)) if i >= 0)]
        drive = parts[-1].lower() == "file" and len(authority) == 2 and authority[0].isalpha()       # file://C:/x
        if "@" in authority or ":" in authority and not drive:
            url = jsscan._split_url("x://" + part)
            if url is None:
                return None
            part = url[1] + url[2]
        parts.append(part)
    out = "://".join(parts).partition("?")[0]
    out = out[2:] if name.startswith("//", k) else out
    out = out[:1] + out[1:].partition("#")[0]               # "#name" is a package's own import
    head, _, more = out.partition("&")
    out = name[:k] + (head if "=" in more else out)
    out = "/".join(x if _is_dense(x) else jsscan.path_of(x) for x in out.split("/"))
    if "=" in out or any(_holds_user(x) for x in out.split("/")):
        return None
    return None if bare and "{id}" in out and "{id}" not in name and name[k:k + 1] not in ("/", ".") else out


def _py_literal(code, pos):
    if code[pos:pos + 1] in ("r", "R", "u", "U") and code[pos + 1:pos + 2] in ("'", '"'):
        pos += 1
    return _literal(code, pos, "\"'")


def _before(code, pos, blanks=" \t"):
    """The character before pos on its line, white space left out ("" at the start of the text)."""
    k = pos
    while k and code[k - 1] in blanks:
        k -= 1
    return code[k - 1:k]


def _join(folder, rel):
    """rel taken from folder (both relative, forward slashes), or None when it leaves the target."""
    parts = [p for p in folder.split("/") if p]
    for part in rel.split("/"):
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part and part != ".":
            parts.append(part)
    return "/".join(parts)


def _folder(rel):
    return rel.rpartition("/")[0]


def _suffix(rel):
    name = rel.rpartition("/")[2]
    dot = name.rfind(".")
    return name[dot:].lower() if dot > 0 else ""


def _ancestors(folder):
    """folder and every folder above it, "" (the target itself) last."""
    while folder:
        yield folder
        folder = _folder(folder)
    yield ""


def _wanted(rel):
    """A file the lane reads as text (6.4)."""
    name = rel.rpartition("/")[2]
    return (_suffix(rel) in data_scan.SCAN_EXT or _suffix(rel) in MANIFEST_EXT or name in MANIFEST_NAMES
            or (name.startswith("requirements") and name.endswith(".txt")) or name.startswith("build.gradle"))


def _names_frameworks(name):
    """True for a file whose framework names the lane reads."""
    return (name in ("package.json", "pyproject.toml", "Cargo.toml") or name in MANIFEST_NAMES
            or (name.startswith("requirements") and name.endswith(".txt")) or name.startswith("build.gradle"))


_TEST_FOLDER = re.compile(r"(^|/)(tests?|__tests__|spec)/")
_TEST_NAME = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?\Z|\Atest_.*\.py\Z|_test\.(go|py)\Z")


def is_test(rel):
    """A test file by its path (6.4): a source file in a test folder or with a test file's name."""
    return _suffix(rel) in data_scan.SCAN_EXT and bool(_TEST_FOLDER.search(rel)
                                                       or _TEST_NAME.search(rel.rpartition("/")[2]))


def _json(text, comments=False):
    """Parsed JSON; with comments, as tsconfig.json is written (comments and trailing commas allowed)."""
    try:
        return json.loads(text)
    except ValueError:
        if not comments:
            raise
    src = _scan(text, "c")
    parts, last = [], 0
    for m in _TRAILING_COMMA.finditer(src.code):
        if not src.in_string(m.start()):
            parts.append(src.code[last:m.start()])
            last = m.end()
    return json.loads("".join(parts) + src.code[last:])


_TRAILING_COMMA = re.compile(r",(?=\s*[}\]])")

# ------------------------------------------------------------------------------------------------ imports

_JS_IMPORT = re.compile(r"\b(import|export|require)\b")
_JS_CLAUSE = re.compile(r"[\w$\s,{}*]*")
_PY_IMPORT = re.compile(r"\b(import|from)\b")
_PY_FROM = re.compile(r"from[ \t]+(?:([\w.]+)[ \t]+|(\.+))import\b")
_NAMES = re.compile(r"[\w.]+")
_RUST_MOD = re.compile(r"\bmod\s+([A-Za-z_]\w*)\s*;")
_GO_IMPORT = re.compile(r"\bimport\b")


def js_imports(src):
    """[(offset, specifier, offset and end of its literal)] of a JavaScript or TypeScript text."""
    code, out = src.code, []
    clause_end = clause_text = 0  # one run of clause characters is measured once, however many words it holds
    for at, m in src.matches(_JS_IMPORT):
        word, end = m.group(1), at + len(m.group(1))
        before = code[max(0, at - 3):at]
        if src.in_string(at) or before.endswith("$") or (before.endswith(".") and before != "..."):
            continue
        if word != "export":
            pos = _skip_space(code, end)
            if code.startswith("(", pos):
                pos = _skip_space(code, pos + 1)
                got = _literal(code, pos)
                if got and got[0] and code.startswith((")", ","), _skip_space(code, got[1])):
                    out.append((at, got[0], pos, got[1]))
                continue
            if word == "require":
                continue
        if end > clause_end:
            clause_end = clause_text = _JS_CLAUSE.match(code, end).end()
            while clause_text > end and code[clause_text - 1].isspace():
                clause_text -= 1
        got = _literal(code, clause_end, "\"'")
        if not got or not got[0]:
            continue
        side_effect = word == "import" and clause_text <= end
        named = clause_text - 4 >= end and code.startswith("from", clause_text - 4) \
            and not _word(code[clause_text - 5])
        if side_effect or named:
            out.append((at, got[0], clause_end, got[1]))
    return out


def py_imports(src):
    """[(offset, module as written, start and end of the statement's module part)] of a Python text."""
    code, out = src.code, []
    for at, m in src.matches(_PY_IMPORT):
        if src.in_string(at) or _before(code, at) not in ("", "\n", ";", ":"):
            continue
        if m.group(1) == "from":
            f = _PY_FROM.match(code, at)
            name = (f.group(1) or f.group(2)) if f else None
            if name and len(name) <= LITERAL_MAX:
                out.append((at, name, at, f.end()))
            continue
        pos = at + 6
        while True:
            pos = _INLINE.match(code, pos).end()
            n = _NAMES.match(code, pos)
            if n is None or n.group().startswith("."):
                break
            if len(n.group()) <= LITERAL_MAX:
                out.append((at, n.group(), pos, n.end()))
            if not len(out) & 255:
                src.check()
            pos = _INLINE.match(code, n.end()).end()
            if code.startswith("as", pos) and not _word(code[pos + 2:pos + 3] or " "):
                alias = _NAMES.match(code, _INLINE.match(code, pos + 2).end())
                pos = _INLINE.match(code, alias.end()).end() if alias else pos
            if not code.startswith(",", pos):
                break
            pos += 1
    return out


def rust_imports(src):
    return [(at, "mod " + m.group(1), at, at + len(m.group())) for at, m in src.matches(_RUST_MOD)
            if not src.in_string(at)]


def go_imports(src):
    """Every import path of a Go text: `import "x"`, `import alias "x"` and the lines of an import (...) block."""
    code, out = src.code, []

    def one(pos):
        pos = _skip_space(code, pos)
        name = _NAMES.match(code, pos)
        pos = _skip_space(code, name.end()) if name else pos
        got = _literal(code, pos, "\"`")
        if got and got[0]:
            out.append((pos, got[0], pos, got[1]))
            if not len(out) & 255:
                src.check()
        return got[1] if got else None

    for at, m in src.matches(_GO_IMPORT):
        if src.in_string(at) or _before(code, at) not in ("", "\n", ";"):
            continue
        pos = _skip_space(code, at + 6)
        if not code.startswith("(", pos):
            one(at + 6)
            continue
        pos += 1
        while pos is not None:
            pos = _skip_space(code, pos)
            pos = pos + 1 if code.startswith(";", pos) else one(pos)
    return out


IMPORTS = dict({ext: js_imports for ext in JS_EXT}, **{".py": py_imports, ".rs": rust_imports, ".go": go_imports})

# ------------------------------------------------------------------------------------------------ routes

_JS_ROUTE = re.compile(r"\.(get|post|put|patch|delete|head|options|all|use)\s*[(<]")
_PY_ROUTE = re.compile(r"@[\w.]{1,200}\.(route|get|post|put|patch|delete|head|options|trace)\s*\(")
_DJANGO_PATH = re.compile(r"\bpath\s*\(")
_PY_PATH_NAME = re.compile(r"(?:path|rule|route)\s*=\s*")
_METHODS = re.compile(r"methods\s*=\s*")
_AXUM_ROUTE = re.compile(r"\.route\s*\(")
_AXUM_METHOD = re.compile(r"[\w:]*\b(get|post|put|patch|delete|head|options|trace|any)\s*\(")
_AXUM_CHAIN = re.compile(r"\s*\.\s*(get|post|put|patch|delete|head|options|trace)\s*\(")
_RAILS_ROUTE = re.compile(r"\b(get|post|put|patch|delete)\b")
_NEXT_EXPORT = re.compile(r"\bexport\s+(?:async\s+function|function|const)\s+"
                          r"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b")
_RECEIVERS = ("app", "server", "fastify")


def _receiver(code, dot):
    """(the name before the '.' at dot, over white space: a chain written on several lines; its offset)."""
    k = dot
    while k and dot - k < 256 and code[k - 1].isspace():
        k -= 1
    end = k
    while k and end - k < 64 and _word(code[k - 1]):
        k -= 1
    return code[k:end], k


# A route reader gives (offset, method, path, start, head's end, end of the path's literal, tail). What the excerpt
# shows is the text from start to the head's end, the path, and the tail: () or the span of what names the method.

def js_routes(src):
    """Express and Fastify: app.get("/x", ...), router.post(...). The receiver is app, server, fastify or a name that
    ends in "router", and a second argument follows (app.get("name") alone reads a setting)."""
    code, out = src.code, []
    for at, m in src.matches(_JS_ROUTE):
        pos = at + len(m.group())
        if m.group().endswith("<"):  # fastify's app.get<{ Params: P }>("/x", ...)
            close = code.find(">(", pos, pos + 512)
            if close < 0:
                continue
            pos = close + 2
        pos = _skip_space(code, pos)
        got = _literal(code, pos)
        if got is None or not (got[0] in ("", "*") or got[0].startswith("/")) \
                or not code.startswith(",", _skip_space(code, got[1])):
            continue
        name, start = _receiver(code, at)
        if (name in _RECEIVERS or name.lower().endswith("router")) and not src.in_string(at):
            head = at + len(m.group()) - 1 if m.group().endswith("<") else got[1] - len(got[0]) - 2
            out.append((at, m.group(1), got[0], start, head, got[1], ()))
    return out


def _flask_methods(src, start, close):
    """The methods= argument of a call as (names, its span): [] when there is none, None when it is not a short list of
    literals or the call is too long to say."""
    code, pos = src.code, start
    limit = min(close, start + CALL_MAX)
    while True:
        pos = code.find("methods", pos, limit)
        if pos < 0:
            return [] if limit == close else None, ()
        m = None if src.in_string(pos) or _word(code[pos - 1]) else _METHODS.match(code, pos)
        if m is None:
            pos += 7
            continue
        first, pos, names = pos, m.end(), []
        if code[pos:pos + 1] not in ("[", "(", "{"):
            return None, ()
        pos += 1
        while True:
            pos = _skip_space(code, pos)
            if code[pos:pos + 1] in ("]", ")", "}"):
                return names or None, (first, pos + 1)
            got = _py_literal(code, pos)
            if got is None or not got[0].isalpha() or len(got[0]) > METHOD_LEN or len(names) >= METHODS_MAX:
                return None, ()
            names.append(got[0])
            pos = _skip_space(code, got[1])
            pos += code.startswith(",", pos)


def py_routes(src, rel):
    """Flask and FastAPI decorators, and Django's path(...) in a file that names django or is a urls.py."""
    code, out = src.code, []

    def path_at(pos):
        pos = _skip_space(code, pos)
        named = _PY_PATH_NAME.match(code, pos)
        got = _py_literal(code, named.end() if named else pos)
        return got if got and code.startswith((",", ")"), _skip_space(code, got[1])) else None

    for at, m in src.matches(_PY_ROUTE):
        got = path_at(at + len(m.group()))
        if got is None or not (got[0] == "" or got[0].startswith("/")) or _before(code, at) not in ("", "\n") \
                or src.in_string(at):
            continue
        shown = (got[0], at, got[1] - len(got[0]) - 2, got[1])
        if m.group(1) != "route":
            out.append((at, m.group(1), *shown, ()))
            continue
        close = src.close_of(at + len(m.group()) - 1)
        names, tail = _flask_methods(src, got[1], close) if close is not None else (None, ())
        out += [(at, name, *shown, tail) for name in (["GET"] if names == [] else names or ["ANY"])]
    if "django" in code or rel.rpartition("/")[2] == "urls.py":
        for at, m in src.matches(_DJANGO_PATH):
            got = path_at(at + len(m.group()))
            if got and code.startswith(",", _skip_space(code, got[1])) and code[at - 1:at] != "." \
                    and not src.in_string(at):
                out.append((at, "ANY", got[0], at, got[1] - len(got[0]) - 2, got[1], ()))
    return out


def rust_routes(src):
    """Axum: .route("/x", get(a).post(b)); ANY when the second argument names no method."""
    code, out = src.code, []
    for at, m in src.matches(_AXUM_ROUTE):
        got = _literal(code, _skip_space(code, at + len(m.group())), '"')
        if got is None or not (got[0] == "" or got[0].startswith("/")) or src.in_string(at):
            continue
        pos = _skip_space(code, got[1])
        if not code.startswith(",", pos):
            continue
        call = _AXUM_METHOD.match(code, _skip_space(code, pos + 1))
        shown = (got[0], at, got[1] - len(got[0]) - 2, got[1])
        if call is None:
            out.append((at, "ANY", *shown, ()))
        while call is not None:
            out.append((at, call.group(1), *shown, call.span()))
            close = src.close_of(call.end() - 1)
            call = _AXUM_CHAIN.match(code, close + 1) if close is not None else None
    return out


def ruby_routes(src, rel):
    """Rails: get "/x" at the start of a line, in config/routes.rb, config/routes/ or a file that calls routes.draw."""
    code, out = src.code, []
    if not (rel.endswith("config/routes.rb") or "config/routes/" in rel or "routes.draw" in code):
        return out
    for at, m in src.matches(_RAILS_ROUTE):
        pos = _skip_space(code, at + len(m.group()))
        pos = _skip_space(code, pos + 1) if code.startswith("(", pos) else pos
        got = _literal(code, pos, "\"'")
        if got and "#{" not in got[0] and _before(code, at) in ("", "\n", ";") and not src.in_string(at):
            out.append((at, m.group(1), got[0], at, got[1] - len(got[0]) - 2, got[1], ()))
    return out


def next_exports(src):
    """(offset, method, end) of each exported handler."""
    return [(at, m.group(1), at + len(m.group())) for at, m in src.matches(_NEXT_EXPORT) if not src.in_string(at)]


# ------------------------------------------------------------------------------------------------ manifests

NPM_FRAMEWORKS = {"react": "react", "next": "next", "vue": "vue", "nuxt": "nuxt", "svelte": "svelte",
                  "@sveltejs/kit": "sveltekit", "@angular/core": "angular", "express": "express", "fastify": "fastify",
                  "@nestjs/core": "nestjs", "electron": "electron", "react-native": "react-native", "expo": "expo"}
PY_FRAMEWORKS = ("django", "flask", "fastapi")
RUST_FRAMEWORKS = ("axum", "actix-web", "tauri")
GO_FRAMEWORKS = {"github.com/gin-gonic/gin": "gin", "github.com/labstack/echo": "echo", "github.com/go-chi/chi": "chi"}
_REQUIREMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_TOML_KEY = re.compile(r"[\"']?([\w.-]+)[\"']?\s*=(?!=)")
_GO_REQUIRE = re.compile(r"(?:require\s+)?(github\.com/[\w.-]+/[\w.-]+)(?:/v[0-9]+)?\s+v")
_GO_MODULE = re.compile(r"module\s+[\"`]?([^\s\"`]+)")
_GEM_RAILS = re.compile(r"gem\s*(?:\(\s*)?[\"']rails[\"']")
_FLUTTER = re.compile(r"flutter\s*:|sdk\s*:\s*[\"']?flutter\b")
_PY_NOT_DEPENDENCIES = ("name", "description", "keywords", "classifiers", "readme", "authors", "packages", "include",
                        "exclude", "module", "modules")


def _requirement(text):
    """The normalised name a Python requirement starts with, or None."""
    m = _REQUIREMENT.match(text)
    return m.group().replace("_", "-").replace(".", "-").lower() if m and len(m.group()) <= 100 else None


def python_frameworks(name, src):
    """The framework ids a requirements file or a pyproject.toml names, line by line."""
    found = set()
    if name.endswith(".txt"):
        found = {_requirement(line.strip()) for line in src.ticks(src.text.split("\n"))}
        return [f for f in PY_FRAMEWORKS if f in found]
    section, key, at, k = "", "", 0, 0
    for line in src.ticks(src.code.split("\n")):
        stripped = line.strip()
        m = _TOML_KEY.match(stripped)
        if stripped.startswith("["):
            if stripped.endswith("]") and "=" not in stripped and "," not in stripped and '"' not in stripped:
                section, key = stripped.strip("[] "), ""
        elif m:
            key = m.group(1)
            if "dependencies" in section:
                found.add(_requirement(key))
        while k < len(src.starts) and src.starts[k] < at + len(line):
            if key not in _PY_NOT_DEPENDENCIES and "scripts" not in section and "entry-points" not in section:
                quoted = src.text[src.starts[k]:src.ends[k]].strip("\"'").strip()
                found.add(_requirement(quoted))
            k += 1
        at += len(line) + 1
    return [f for f in PY_FRAMEWORKS if f in found]


def cargo_frameworks(src):
    found, section = set(), ""
    for line in src.ticks(src.code.split("\n")):
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped.strip("[] ")
            head, _, last = section.rpartition(".")
            if head.endswith("dependencies"):
                found.add(last.strip("\"'"))
            continue
        m = _TOML_KEY.match(stripped)
        if m and section.endswith("dependencies"):
            found.add(m.group(1).split(".")[0])
    return [f for f in RUST_FRAMEWORKS if f in found]


def line_frameworks(name, src):
    """Frameworks of go.mod, Gemfile, pubspec.yaml and build.gradle*."""
    if name.startswith("build.gradle"):
        return ["android"] if "com.android.application" in src.code else []
    found = set()
    for line in src.ticks(src.text.split("\n")):
        line = line.strip()
        if name == "go.mod":
            m = _GO_REQUIRE.match(line)
            found.add(GO_FRAMEWORKS.get(m.group(1)) if m else None)
        elif name == "Gemfile" and _GEM_RAILS.match(line):
            found.add("rails")
        elif name == "pubspec.yaml" and _FLUTTER.match(line):
            found.add("flutter")
    return sorted(f for f in found if f)


ANDROID_NS = "{http://schemas.android.com/apk/res/android}"


_CLASS_NAME = re.compile(r"[\w.$]{1,500}")


def launchers(text, check=lambda: None):
    """(the class names of the activities with action MAIN and category LAUNCHER of a text Android manifest, how many of
    them have a name that is no class name). A name is looked at once, however many filters the activity has."""
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise safety.Skip("malformed", "DOCTYPE or ENTITY refused")
    root = ET.fromstring(text)
    package = root.get("package") or ""
    out, odd = {}, 0

    def has(element, tag, name):
        return any(x.get(ANDROID_NS + "name") == name for x in element.findall(tag))

    for activity in (a for app in root.findall("application") for a in app if a.tag in ("activity", "activity-alias")):
        check()
        if not any(has(f, "action", "android.intent.action.MAIN")
                   and has(f, "category", "android.intent.category.LAUNCHER")
                   for f in activity.findall("intent-filter")):
            continue
        name = activity.get(ANDROID_NS + "name") or ""
        whole = _CLASS_NAME.fullmatch(name) is not None
        if whole and package and (name.startswith(".") or "." not in name):
            whole = _CLASS_NAME.fullmatch(package) is not None
            name = package + ("" if name.startswith(".") else ".") + name if whole else name
        if whole:
            out[name] = True
        else:
            odd += 1
    return list(out), odd


# ------------------------------------------------------------------------------------------------ tables

_WORDS = re.compile(r"\w+")
_PRISMA_HEAD = re.compile(r"(?:model|view)\s+\w+\s*\{")


def prisma_tables(src):
    """data.parse_prisma_tables, one model at a time and without blank lines, so it stays linear:
    ({table: (info, what an excerpt shows: its head and its @@map)}, True when the last model never closes).
    info["written"] is the name before it was lower-cased."""
    found, block, first, head = {}, [], 0, 0
    code, back = _masked(src.code)
    pos = 0
    for raw in src.ticks(code.split("\n")):
        line, start, pos = raw.strip(), pos, pos + len(raw) + 1
        if not block:
            m = _PRISMA_HEAD.match(line)
            if m:
                block, first = [line], start + len(raw) - len(raw.lstrip())
                head = first + m.end()
        elif line:
            block.append(line)
        if block and line.startswith("}"):
            for name, info in data_scan.parse_prisma_tables("\n".join(block), "").items():
                named = data_scan._PRISMA_MAP.search(code, first, start)
                model = back(info["model"])
                found[back(name)] = (dict(info, model=model, written=back(named.group(1)) if named else model),
                                     [(first, head)] + ([named.span()] if named else []))
            block = []
    return found, bool(block)


def sql_tables(src):
    """data.parse_sql_tables with the place of each table's last CREATE: {table: (info, what an excerpt shows)}."""
    code, back = _masked(src.code)
    at = {data_scan.bare_name(m.group(2)): [m.span()] for m in src.ticks(data_scan._SQL_CREATE.finditer(code))}
    return {back(name): (info, at.get(name)) for name, info in data_scan.parse_sql_tables(code, "").items() if name}


# ------------------------------------------------------------------------------------------------ the lane

def _ignore_filter(root):
    """kept(path) by the plan's ignore rules, as status.repo_files keeps a path (6.4); and the folder names no path
    below which is ever kept, so a listing need not enter them (node_modules): rules that are one plain name, unless a
    planned path or a pattern names such a folder."""
    plan = plan_module.load_plan(root)
    rules = plan_module.DEFAULT_IGNORE + list(plan.get("ignore", []))
    planned = {core.norm(f.get("path", "")) for f in plan["files"]}
    patterns = [(pattern_instance_rx(p["glob"]), core.norm(p["glob"]).lstrip("/").split("/"))
                for p in plan["patterns"] if p.get("glob")]

    def kept(path):
        if path.startswith(".blueprint/"):
            return False
        hits = [g for g in rules if glob_match(g, path)]
        if not hits or path in planned:
            return True
        folders = [folder_rule_segments(g) for g in hits]
        return any(rx.match(path) and all(f is not None and all(x in segments for x in f) for f in folders)
                   for rx, segments in patterns)
    names = {n for n in (g.strip().replace("\\", "/").removesuffix("/") for g in rules)
             if n and not any(c in n for c in "/*?[")}
    named = {x for p in planned for x in p.split("/")}.union(*(segments for _, segments in patterns))
    return kept, frozenset(names - named - {".blueprint"} - VCS)


class _Study:
    """One run of the lane."""

    def __init__(self, target, em, opts):
        self.target, self.em = target, em
        self.root = opts["projectRoot"]
        self.kept, self.prune = _ignore_filter(self.root) if opts.get("isProjectRoot") else (None, frozenset())
        self.files, self.known = [], set()
        self.languages = {}
        self.listed = False
        self.unlisted = 0                   # entries the listing skipped (links, names no path can have)
        self.pending = 0                    # files that should be read and were not looked at yet
        self.read_count = 0
        self.go_files = {}                  # folder -> its .go files that are no tests
        self.unread_manifests = 0           # files that can name a framework and were not read, or not to the end
        self.package_json = {}              # folder -> names next (True, False), None when it could not be read
        self.aliases = {}                   # folder -> [(prefix, suffix, [target patterns])] of its tsconfig.json
        self.cut_aliases = set()            # folders whose tsconfig.json was not read, or not all of its aliases
        self.go_modules = {}                # folder -> module path
        self.entries = {}                   # path -> via, from package.json
        self.frameworks = {}                # id -> [manifest paths]
        self.tables = {}                    # table -> its Prisma models
        self.imports, self.unresolved, self.routes, self.tests = {}, {}, {}, []
        self.secret_specs = 0               # import specifiers left out because they touch a secret
        self.bare = {"secret": set(), "long": set()}    # why -> ids of the records that have no excerpt for it
        self.unclean = {}                   # what -> how many texts held an address that cannot be taken out
        self.room = em.budget.limits["laneFileBytes"]   # what is left of the cap of graph.json
        self.left_out = {}                  # what -> how many texts named a path on this machine
        self._local = {}
        self.ending = False                 # finish() runs: a second Stop there would lose the graph
        self.forms = evidence.known_folders(self.root, target.folders)  # evidence.machine_path, built once

    # ---- listing

    def list(self):
        """Every file of the target, sorted, with the languages counted (6.4)."""
        target, em, names, gone = self.target, self.em, None, 0
        if self.kept is not None:
            names = core.git_ls_files(self.root)
            if names == []:
                em.note(GIT_EMPTY)
        for rel in names or target.files(prune=self.prune):
            em.budget.check_time()
            if set(rel.split("/")) & VCS:       # target.files leaves them out already, git may list them (6.1)
                em.note(safety.VCS_NOTE)
                continue
            if self.kept is not None and not self.kept(rel):
                continue
            language = keys.language_of(rel)
            if names:
                em.budget.file()
                target.listed.add(rel)      # so graph.json names a path that holds a secret as the records do
            if names or language:
                try:
                    size = target.size_of(rel)
                except safety.Skip as e:
                    if names and e.reason == safety.MISSING:
                        em.skip(rel, "error", GIT_GONE)
                        gone += 1
                    else:
                        em.skip(rel, e.reason, e.note)
                    continue
            if language:
                count = self.languages.setdefault(language, [0, 0])
                count[0] += 1
                count[1] += size
            self.known.add(rel)
            self.files.append(rel)
            if rel.endswith(".go") and not rel.endswith("_test.go"):
                self.go_files.setdefault(_folder(rel), []).append(rel)
        self.unlisted = em.coverage["filesSkipped"] - gone
        self.listed = True

    # ---- reading

    def read(self):
        """Read every wanted file: first the ones that decide how others are read, then the rest."""
        wanted = [rel for rel in self.files if _wanted(rel)]
        self.pending = len(wanted)
        first = [rel for rel in wanted if rel.rpartition("/")[2] in FIRST or _suffix(rel) in (".sql", ".prisma")]
        early = set(first)
        for rel in first + [rel for rel in wanted if rel not in early]:
            name = rel.rpartition("/")[2]
            if name == "package.json":
                self.package_json[_folder(rel)] = None
            try:
                raw = self.target.read(rel, self.em.budget.limits["textBytes"])
                text, replaced = safety.decode_text(raw)
            except safety.Skip as e:
                self.em.skip(rel, e.reason, e.note or f"{rel} was not read: {e.reason}")
                self.unread_manifests += _names_frameworks(name)
                if name == "tsconfig.json":
                    self.aliases[_folder(rel)] = []
                    self.cut_aliases.add(_folder(rel))
            else:
                _File(self, rel, name, text, replaced, self.target.digest_of(rel, raw)).facts()
                self.read_count += 1
            self.pending -= 1

    # ---- what files share

    def local(self, text, what):
        """True for a text that names a folder of this machine: it is not stored, and counted under what. Only for a
        text that would cost more than its own record: the engine refuses a graph, or a list in a record, as a whole."""
        if text not in self._local:
            if not self.ending:
                self.em.budget.check_time()
            if len(self._local) >= LOCAL_MAX:
                self._local.clear()
            self._local[text] = evidence.names_folder(text, self.forms)
        if self._local[text]:
            self.left_out[what] = self.left_out.get(what, 0) + 1
        return self._local[text]

    def paths(self, files, what):
        """(files as the records name them, limitations): one that names a folder of this machine is left out."""
        shown = [self.em.shown_path(f) for f in sorted(files)]
        kept = [f for f in shown if not self.local(f, what)]
        less = len(shown) - len(kept)
        return kept, [f"{less} paths that name a folder of this machine were left out"] if less else []

    def clean(self, name, what):
        """_clean(name); None is counted under what."""
        out = _clean(name)
        if out is None:
            self.unclean[what] = self.unclean.get(what, 0) + 1
        return out

    def keep(self, part, rel, items):
        """Add items under rel to a part of the graph. When they alone are more than graph.json may hold, nothing of the
        graph is kept any longer: an import of a Go package stands for all its files, so the graph can be far larger
        than the folder."""
        have = part.setdefault(rel, set())
        self.room -= sum(len(x) + 2 for x in items if x not in have)
        have.update(items)
        if self.room < 0:
            for each in (self.imports, self.unresolved, self.routes):
                each.clear()

    def resolve_js(self, folder, spec):
        """A path taken from folder: as written, with each extension, then its index file (6.4)."""
        path = _join(folder, spec)
        if path is None:
            return []
        as_folder = spec.endswith("/") or spec.rpartition("/")[2] in (".", "..")
        tries = [] if as_folder or not path else [path] + [path + e for e in JS_EXT]
        tries += [(path + "/" if path else "") + "index" + e for e in JS_EXT]
        return next(([t] for t in tries if t in self.known), [])

    def resolve(self, rel, spec):
        """The files of the target an import names, [] when there are none."""
        folder, suffix = _folder(rel), _suffix(rel)
        if suffix in JS_EXT:
            if spec in (".", "..") or spec.startswith(("./", "../")):
                return self.resolve_js(folder, spec)
            nearest = next((f for f in _ancestors(folder) if f in self.aliases), None)
            for prefix, tail, patterns in self.aliases[nearest] if nearest is not None else ():
                if spec.startswith(prefix) and spec.endswith(tail) and len(spec) >= len(prefix) + len(tail):
                    middle = spec[len(prefix):len(spec) - len(tail)]
                    return next((f for f in (self.resolve_js("", p.replace("*", middle)) for p in patterns) if f), [])
            return []
        if suffix == ".py":
            name = spec.lstrip(".")
            base = _join(folder, "/".join([".."] * (len(spec) - len(name) - 1))) if spec != name else ""
            if base is None:
                return []
            path = "/".join(x for x in (base, name.replace(".", "/")) if x)
            tries = ([path + ".py"] if name else []) + [(path + "/" if path else "") + "__init__.py"]
            return next(([t] for t in tries if t in self.known), [])
        if suffix == ".rs":
            base = (folder + "/" if folder else "") + spec[4:]
            return next(([t] for t in (base + ".rs", base + "/mod.rs") if t in self.known), [])
        nearest = next((f for f in _ancestors(folder) if f in self.go_modules), None)
        module = self.go_modules.get(nearest)
        if not module or not (spec == module or spec.startswith(module + "/")):
            return []
        path = _join(nearest, spec[len(module):])
        return self.go_files.get(path, []) if path is not None else []

    def next_segments(self, rel):
        """The path of a file below its Next.js app/ or pages/ folder as ("app" or "pages", [parts]), or None. When
        package.json files stand above the file, one of them must name next (one that could not be read counts)."""
        above = [f for f in _ancestors(_folder(rel)) if f in self.package_json]
        if above and all(self.package_json[f] is False for f in above):
            return None
        parts = (rel[len(above[0]) + 1:] if above and above[0] else rel).split("/")
        for i, part in enumerate(parts[:-1]):
            if part in ("app", "pages"):
                return part, parts[i + 1:]
        return None

    # ---- the end: nothing here looks at the budget, so it also runs after a Stop

    def kept_ids(self):
        """The ids of the records the engine will keep: the lowest of each kind, and of these the lowest of all (6.3).
        It cuts them when the lane is done."""
        limits, kinds = self.em.budget.limits, {}
        for rid, rec in self.em.records.items():
            kinds.setdefault(rec["kind"], []).append(rid)
        kept = [rid for ids in kinds.values() for rid in sorted(ids)[:limits["evidencePerKind"]]]
        return set(sorted(kept)[:limits["evidence"]])

    def finish(self):
        em, self.ending = self.em, True
        gaps = [] if self.listed else ["the listing of the folder was stopped by a limit"]
        if self.unlisted:
            gaps.append(f"{self.unlisted} entries of the folder were skipped when it was listed")
        for language in sorted(self.languages):
            files, size = self.languages[language]
            em.emit("source.language", language, f"The folder holds {language} files.", path=None, digest=None,
                    data={"files": files, "bytes": size}, coverage="partial" if gaps else "complete", limitations=gaps)
        if self.pending:
            gaps.append("not every file of the folder was read")
        if self.unread_manifests:
            gaps.append(f"{self.unread_manifests} manifests were not read, or not to the end")
        for framework in sorted(self.frameworks):
            named, less = self.paths(set(self.frameworks[framework]), "manifest paths")
            em.emit("source.framework", framework, f"A manifest of the folder names the framework {framework}.",
                    path=None, digest=None, data={"from": named}, limitations=gaps + less,
                    coverage="partial" if gaps or less else "complete")
        for what in sorted(self.left_out):
            em.note(f"{self.left_out[what]} {what} name a path on this machine and were left out", force=True)
        for what in sorted(self.unclean):
            em.note(f"{self.unclean[what]} {what} hold an address that could not be taken out and were left out",
                    force=True)
        kept = self.kept_ids()
        for why, text in (("secret", "the line holds a credential-like string"),
                          ("long", f"the expression spans more than {EXPR_LINES} lines")):
            n = len(self.bare[why] & kept)
            if n:
                em.note(f"{n} excerpt{'s were' if n != 1 else ' was'} left out: {text}", force=True)
        if self.target.pruned:
            em.note(f"{self.target.pruned} folders that the plan's ignore rules drop (node_modules and the like) were "
                    "not listed", force=True)
        if self.secret_specs:
            em.note(f"{self.secret_specs} import specifiers hold a credential-like string or a part of one and were "
                    "left out", force=True)
        if self.entries:
            em.note(f"{len(self.entries)} entry file(s) named by a package.json were not read or are not in the folder",
                    force=True)
        blind = sorted(set(self.languages) - {"TypeScript", "JavaScript", "Python", "Rust", "Go", "SQL", "Prisma"})
        if blind:
            em.note("the import graph holds no imports of these languages: " + ", ".join(blind), force=True)
        if self.pending or not self.listed:
            em.note(f"the import graph covers the {self.read_count} files that were read to the end; {self.pending} "
                    "more were listed and not read" + ("" if self.listed else "; the listing of the folder was not "
                                                       "finished"), force=True)
        if self.room < 0:                   # as the engine says it
            em.note(f"{GRAPH} is larger than {em.budget.limits['laneFileBytes'] // safety.MIB} MiB and was not stored",
                    force=True)
            return
        em.file(GRAPH, {
            "files": sorted(self.files), "imports": {k: sorted(v) for k, v in sorted(self.imports.items()) if v},
            "unresolved": {k: sorted(v) for k, v in sorted(self.unresolved.items()) if v},
            "routes": {k: sorted(v) for k, v in sorted(self.routes.items()) if v}, "tests": sorted(self.tests)})


class _Secrets(safety.Prepared):
    """The secret spans of a text without its table of lines: for five million lines that takes 190 MB."""

    def __init__(self, text):
        self.text, self._secrets = text, None


def _touches(spans, start, end):
    """True when text[start:end] touches one of spans (sorted, not overlapping)."""
    k = bisect_left(spans, (end,)) - 1
    return k >= 0 and spans[k][1] > start


class _File:
    """The facts of one file."""

    def __init__(self, study, rel, name, text, replaced, digest):
        self.study, self.em, self.rel, self.name = study, study.em, rel, name
        self.text, self.digest, self.suffix = text, digest, _suffix(rel)
        self.shown = self.em.shown_path(rel)   # as the records name it: a key that holds a path uses source.path (6.3)
        self.limits = [safety.UTF8_NOTE] if replaced else []
        self.family = family = "js" if self.suffix in JS_EXT else "c" if name.startswith("build.gradle") \
            else _FAMILY_OF.get(self.suffix)
        self.src = _scan(text, family, study.em.budget.check_time)
        if self.src.unclosed:
            self.cut_short()
        self.is_code = self.suffix in data_scan.SCAN_EXT
        self.seen = set()
        self.held = {}                      # (kind, key) -> (why, arguments) of a record whose place gives no excerpt
        self.secrets = self.keys = None     # secret_spans() of the whole text, and those that are more than a password
        self.verdicts = {}                  # offset of a line -> (offset of the next, why its records get no excerpt)

    def cut_short(self):
        self.limits.append(UNCLOSED)
        self.em.note(f"{self.rel}: {UNCLOSED}; what stands in that block was not read")

    def emit(self, kind, key, claim, data=None, at=None, shows=(), limits=()):
        """One record of this file, once per kind and key. at is an offset, for the line of the record; shows is what
        its excerpt is made of (see excerpt). The first place that gives an excerpt counts. A record whose place gives
        none is held back until the file is read: a later place may give one, and line and excerpt stay together. Past
        HELD_MAX of them it is stored at once. Nothing looks at the clock once a record is stored or held."""
        one = (kind, key)
        if one in self.seen and one not in self.held:
            return
        self.seen.add(one)
        self.em.budget.check_time()
        text, why = self.excerpt(shows) if shows else (None, None)
        if why and (one in self.held or len(self.held) < HELD_MAX):
            self.held.setdefault(one, (why, (kind, key, claim, data, at, limits)))
        elif why:
            self.store_bare(why, (kind, key, claim, data, at, limits))
        elif text is not None or one not in self.held:
            self.held.pop(one, None)
            self.store(kind, key, claim, data, at, limits, text)

    def store(self, kind, key, claim, data, at, limits, excerpt=None):
        extra = {} if at is None else {"line": self.src.line_start(at)[0], "excerpt": excerpt}
        limits = [*self.limits, *limits]
        return self.em.emit(kind, key, claim, path=self.rel, digest=self.digest, data=data, limitations=limits,
                            coverage="partial" if limits else "complete", **extra)

    def store_bare(self, why, args):
        """Store a record without an excerpt, and count why. A folder is counted and said by the engine, as an excerpt
        it left out itself."""
        (self.em._bare if why == "folder" else self.study.bare[why]).add(self.store(*args))

    def flush(self):
        """Store the records no place gave an excerpt for. It also runs after a Stop: it never looks at the clock."""
        for why, args in self.held.values():
            self.store_bare(why, args)

    def spans(self):
        if self.secrets is None:
            self.secrets = _Secrets(self.text).secret_spans()
            self.keys = [s for s in self.secrets if s[2] != "url-password"]
        return self.secrets

    def in_secret(self, start, end):
        """True when text[start:end] touches a secret of the whole text. The password of a URL is none here: _clean
        takes the user part off."""
        self.spans()
        return _touches(self.keys, start, end)

    def verdict(self, start, end):
        """Why the lines that hold text[start:end] give no excerpt: "folder" (one names a folder of this machine),
        "secret" (one holds a credential-like string or a part of one), "long" (more than EXPR_LINES lines: they are
        not judged), or None. Each whole line is judged as it stands in the file, comments and literals with it, once
        however many records it gives."""
        number, pos = self.src.line_start(start)
        if self.src.line_start(end)[0] - number >= EXPR_LINES:
            return "long"
        found = set()
        while pos <= end:
            self.em.budget.check_time()
            if pos not in self.verdicts:
                stop = self.text.find("\n", pos)
                stop = stop if stop >= 0 else len(self.text)
                named = evidence.names_folder(self.text[pos:stop], self.study.forms)
                why = "folder" if named else "secret" if _touches(self.spans(), pos, stop) else None
                self.verdicts[pos] = stop + 1, why
            pos, why = self.verdicts[pos]
            found.add(why)
        return "folder" if "folder" in found else "secret" if "secret" in found else None

    def excerpt(self, shows):
        """(the excerpt of a record, None), or (None, why there is none): only the expression the record is about, and
        nothing that stands beside it. shows is a list of (start, end), or (start, end, text) for a part that is stored
        in another form (a route path is cleaned). " ... " stands for what is left out between two parts. A file
        whose language has no scanner here gives none: its comments and literals are not known."""
        if self.family is None:
            return None, None
        why = next((w for w in ("folder", "secret", "long") if any(self.verdict(p[0], p[1]) == w for p in shows)), None)
        if why:
            return None, why
        code, parts, last = self.src.code, [], None
        for start, end, *text in shows:
            gap = "" if last is None else code[last:start]
            parts += [gap and {"": " ", ",": ", "}.get(gap.strip(), " ... "), text[0] if text else code[start:end]]
            last = end
        return "".join(parts), None

    def facts(self):
        try:
            self.read()
        finally:
            self.flush()

    def read(self):
        rel, study = self.rel, self.study
        names = safety.scrub(self.text)[1]
        for name in sorted(set(names)):
            self.emit("secret.embedded", f"{name}@{self.shown}",
                      f"A credential-like string ({name}) is embedded in {self.shown}.", {"count": names.count(name)})
        self.manifest()
        if rel in study.entries:
            via = study.entries.pop(rel)
            self.emit("source.entry", self.shown, f"A package.json names {self.shown} as its {via}.", {"via": via})
        if not self.is_code:
            return
        if self.suffix in (".sql", ".prisma"):
            self.schema()
            return
        spans = self.imports()
        self.route_facts()
        self.start_points()
        self.env()
        self.table_use(spans)

    # ---- manifests

    def manifest(self):
        study, name, folder, src = self.study, self.name, _folder(self.rel), self.src
        found, whole = [], False
        try:
            if name == "package.json":
                found = self.package_json(_json(self.text), folder)
            elif name == "tsconfig.json":
                study.aliases[folder] = []
                study.cut_aliases.add(folder)
                study.aliases[folder] = self.tsconfig(_json(self.text, comments=True), folder)
            elif name == "AndroidManifest.xml":
                names, odd = launchers(self.text, src.check)
                for activity in names:
                    self.emit("source.entry", f"{self.shown}#{activity}",
                              f"The Android app starts with the activity {activity}.", {"via": "android-launcher"})
                if odd:
                    self.em.note(f"{self.rel}: {odd} launcher activities without a class name were left out")
            whole = not self.limits
        except safety.Skip as e:
            self.em.skip(self.rel, e.reason, f"{self.rel}: {e.note}")
        except RecursionError:
            self.em.skip(self.rel, "depth", f"{self.rel} is nested too deeply to parse")
        except safety.PARSE_ERRORS:
            self.em.skip(self.rel, "malformed", f"{self.rel} could not be parsed")
        if name == "go.mod":
            m = next(filter(None, (_GO_MODULE.match(x.strip()) for x in self.text.split("\n"))), None)
            study.go_modules[folder] = m.group(1).rstrip("/") if m else None
        if name == "pyproject.toml" or (name.startswith("requirements") and name.endswith(".txt")):
            found = python_frameworks(name, src)
        elif name == "Cargo.toml":
            found = cargo_frameworks(src)
        elif name in MANIFEST_NAMES or name.startswith("build.gradle"):
            found = line_frameworks(name, src)
        study.unread_manifests += _names_frameworks(name) and not whole
        for framework in found:
            study.frameworks.setdefault(framework, []).append(self.rel)

    def package_json(self, obj, folder):
        """The frameworks of a package.json; its entry files go to study.entries (main before bin before start)."""
        study = self.study
        obj = obj if isinstance(obj, dict) else {}
        names = set()
        for part in (obj.get("dependencies"), obj.get("devDependencies")):
            names.update(part if isinstance(part, dict) else ())
        study.package_json[folder] = "next" in names
        named = []
        main, bins, scripts = obj.get("main"), obj.get("bin"), obj.get("scripts")
        if isinstance(main, str) and main:
            named.append(("main", main))
        for path in bins.values() if isinstance(bins, dict) else [bins]:
            if isinstance(path, str) and path:
                named.append(("bin", path))
        start = scripts.get("start") if isinstance(scripts, dict) else None
        for token in self.src.ticks(start.split() if isinstance(start, str) else ()):
            path = _join(folder, token.strip("\"'"))
            if path in study.known and not token.strip("\"'").startswith("/"):
                named.append(("scripts.start", token.strip("\"'")))
                break
        for via, path in named:
            study.em.budget.check_time()
            for found in study.resolve_js(folder, path) or [_join(folder, path) or path]:
                study.entries.setdefault(found, via)
        return [NPM_FRAMEWORKS[n] for n in NPM_FRAMEWORKS if n in names]

    def tsconfig(self, obj, folder):
        """[(prefix, suffix, [paths from the target's root])] of the single-star aliases, longest prefix first."""
        options = obj.get("compilerOptions") if isinstance(obj, dict) else None
        options = options if isinstance(options, dict) else {}
        base, paths, out = options.get("baseUrl"), options.get("paths"), []
        base, short = base if isinstance(base, str) else ".", True
        if len(base) > LITERAL_MAX:         # it stands in every path of every alias
            self.em.note(f"{self.rel}: its baseUrl is too long, so its path aliases were not read")
            return []
        base = _join(folder, base)
        for alias, to in self.src.ticks(paths.items() if isinstance(paths, dict) and base is not None else ()):
            if alias.count("*") != 1 or not isinstance(to, list):
                continue
            if len(out) >= ALIAS_MAX:
                self.em.note(f"{self.rel}: only the first {ALIAS_MAX} path aliases were read")
                short = False
                break
            if len(alias) > LITERAL_MAX or len(to) > TARGETS_MAX \
                    or any(isinstance(p, str) and len(p) > LITERAL_MAX for p in to):
                self.em.note(f"{self.rel}: a path alias is too long, or has more than {TARGETS_MAX} paths, and was not "
                             "read to the end")
                short = False
            if len(alias) > LITERAL_MAX:
                continue
            prefix, _, tail = alias.partition("*")
            joined = [_join(base, p) for p in to[:TARGETS_MAX]
                      if isinstance(p, str) and p.count("*") <= 1 and len(p) <= LITERAL_MAX]
            out.append((prefix, tail, [p for p in joined if p]))
        if short:
            self.study.cut_aliases.discard(folder)
        return sorted(out, key=lambda a: (-len(a[0]), a[0], -len(a[1]), a[1]))

    # ---- code

    def schema(self):
        tables, unclosed = prisma_tables(self.src) if self.suffix == ".prisma" else (sql_tables(self.src), False)
        if unclosed and not self.limits:
            self.cut_short()
        for name in sorted(tables):
            info, shows = tables[name]
            self.em.budget.check_time()
            if max(len(name), len(info.get("model") or "")) > LITERAL_MAX:  # reading rule 7; every use is a regex
                self.em.note(f"{self.rel}: table names longer than {LITERAL_MAX} characters were left out")
                continue
            if self.study.local(name, "table names") or self.study.local(info.get("written") or "", "table names"):
                continue
            if jsscan.hide_emails(name) != name:
                self.study.unclean["table names"] = self.study.unclean.get("table names", 0) + 1
                continue
            models = self.study.tables.setdefault(name, [])
            if info.get("model") and info["model"] not in models:
                models.append(info["model"])
            self.emit("source.table", name, f"{self.shown} defines the {info['kind']} {name}.", {"access": None},
                      at=shows[0][0] if shows else None, shows=shows or ())

    def imports(self):
        """Resolve this file's imports into the graph; the source.test record. Returns the spans of the module names."""
        study, rel = self.study, self.rel
        read = IMPORTS.get(self.suffix)
        found = read(self.src) if read else []
        resolved, missing, done, judged = set(), set(), {}, set()
        for _, spec, start, end in self.src.ticks(found):
            if spec not in done:
                done[spec] = study.resolve(rel, spec) or ("?" in spec and study.resolve(rel, spec.partition("?")[0]))
                resolved.update(done[spec] or ())
                study.em.budget.check_time()
            if done[spec] or spec in judged:
                continue
            if self.in_secret(start, end):      # a name can end inside a key: no pattern would know the part
                study.secret_specs += 1
                continue
            judged.add(spec)
            name = study.clean(spec, "import specifiers")
            if name and not study.local(name, "import specifiers"):
                missing.add(name)
        study.keep(study.imports, rel, resolved)
        study.keep(study.unresolved, rel, missing)
        if is_test(rel):
            shown, less = study.paths(resolved, "imported paths")
            nearest = next((f for f in _ancestors(_folder(rel)) if f in study.aliases), None)
            if self.suffix in JS_EXT and nearest in study.cut_aliases:
                less.append("the path aliases of its tsconfig.json were not all read")
            self.emit("source.test", self.shown, f"{self.shown} is a test file.", {"imports": shown}, limits=less)
            study.tests.append(rel)             # after its record: a Stop between the two leaves neither
        return [(start, end) for _, _, start, end in found]

    def route(self, method, path, at=None, shows=(), literal=None):
        """literal is the span of the path in the text: shown there as it is stored."""
        masked, back = _masked(path)
        masked = self.study.clean(masked, "route paths")
        if masked is None:
            return
        key = back(keys.route_key(method, masked))
        # the key too: a route group or a double slash inside a path is gone in it
        if self.study.local(path, "route paths") or self.study.local(key.partition(" ")[2], "route paths"):
            return
        self.emit("source.route", key, f"{self.shown} declares the route {key}.", {}, at=at, shows=[
            (*part, self.src.code[part[0]] + back(masked) + self.src.code[part[0]]) if part == literal else part
            for part in shows])
        self.study.keep(self.study.routes, self.rel, (key,))    # after its record, as a test file

    def route_facts(self):
        src, rel = self.src, self.rel
        found = js_routes(src) if self.suffix in JS_EXT else py_routes(src, rel) if self.suffix == ".py" \
            else rust_routes(src) if self.suffix == ".rs" else ruby_routes(src, rel) if self.suffix == ".rb" else []
        for at, method, path, start, head, end, tail in sorted(found):
            literal = (end - len(path) - 2, end)
            self.route(method, path, at, [(start, head), literal, *([tail] if tail else [])], literal)
        if self.suffix in JS_EXT:
            self.file_route()

    def file_route(self):
        """Next.js: app/**/page.*, app/**/route.*, pages/** and app/layout.*."""
        place = self.study.next_segments(self.rel)
        if place is None or self.name.endswith(".d.ts"):
            return
        kind, parts = place
        stem, folders = parts[-1].partition(".")[0], parts[:-1]
        whole = self.name[:-len(self.suffix)]
        if kind == "app":
            if whole == "layout" and not folders:
                self.emit("source.entry", self.shown, f"{self.shown} is the root layout of a Next.js app.",
                          {"via": "next-layout"})
            if whole not in ("page", "route") or any(f.startswith("_") for f in folders):
                return
            if any(f.startswith(("(.)", "(..)", "(...)")) for f in folders):
                self.em.note("Next.js intercepting routes ((.)name) were left out: they show another route's path")
                return
            path = "/" + "/".join(folders)
            if whole == "page":
                self.route("GET", path)
            for at, method, end in next_exports(self.src) if whole == "route" else ():
                self.route(method, path, at, [(at, end)])
        elif not is_test(self.rel) and not (not folders and stem in ("_app", "_document", "_error")):
            path = "/" + "/".join(folders + ([] if whole == "index" else [whole]))
            self.route("ANY" if parts[0] in ("api", "api" + self.suffix) else "GET", path)

    def start_points(self):
        rx, via, text = {".py": (_PY_MAIN, "python-main", "runs as a program"),
                         ".rs": (_RUST_MAIN, "rust-main", "has the Rust function main"),
                         ".go": (_GO_MAIN, "go-main", "has the Go function main")}.get(self.suffix, (None, None, None))
        if rx is None:
            return
        for at, m in self.src.matches(rx):
            if not self.src.in_string(at):
                self.emit("source.entry", self.shown, f"{self.shown} {text}.", {"via": via}, at=at,
                          shows=[(at, at + len(m.group()))])
                if ("source.entry", self.shown) not in self.held:
                    return

    def env(self):
        code = self.src.code
        if "env" not in code and "ENV" not in code:
            return
        found = sorted((at, m.group(1), at + len(m.group())) for rx in data_scan._ENV_USE
                       for at, m in self.src.matches(rx))
        for at, name, end in found:
            self.emit("source.env", name, f"{self.shown} reads the environment variable {name}.", {}, at=at,
                      shows=[(at, end)])

    def table_use(self, spans):
        """data.code_refs for every table a schema file defines. The module names of imports are blanked first: `from
        items import x` is no query. Only tables whose name (or model) is a word of the file are looked for."""
        if not self.study.tables:
            return
        code, parts, last = self.src.code, [], 0
        for start, end in spans:
            if start >= last:
                parts += [code[last:start], " " * (end - start)]
                last = end
        code = "".join(parts) + code[last:]
        words = {m.group() for _, m in self.src.ticks(safety.finditer(_WORDS, code))}
        lower = {w.lower() for w in words}
        folded = None
        for table in sorted(self.study.tables):
            self.em.budget.check_time()
            models = [m for m in self.study.tables[table] if m[:1].lower() + m[1:] in words]
            named = table in lower
            if not named and not _WORDS.fullmatch(table):  # @@map("odd name")
                folded = folded if folded is not None else code.lower()
                named = table in folded
            if named or models:
                access = data_scan.code_refs(code, [table] if named else [], models)
                if access:
                    self.emit("source.table", table, f"{self.shown} {access}s the table {table}." if access == "read"
                              else f"{self.shown} writes the table {table}.", {"access": access})


_PY_MAIN = re.compile(r"\bif\s*(?:\(\s*)?__name__\s*==\s*[\"']__main__[\"']")
_RUST_MAIN = re.compile(r"\bfn\s+main\s*\(")
_GO_MAIN = re.compile(r"\bfunc\s+main\s*\(")


def run(target, em, opts):
    study = _Study(target, em, opts)
    try:
        study.list()
    finally:            # the file limit stops the listing: the files it gave are still read
        try:
            study.read()
        finally:        # any limit: the graph of what was read is still handed over
            study.finish()
