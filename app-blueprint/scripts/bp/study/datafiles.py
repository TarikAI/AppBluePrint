"""study.datafiles: the data lane (contract 6.8): SQLite schemas, property lists, OpenAPI and Swagger, GraphQL and
proto files.

Every byte is written by someone else, so: nothing is run, fetched or extracted; every regular expression and scanner
is linear; no walk recurses deeper than a stated bound; a file that cannot be read or parsed is skipped, counted and
noted; and no value is stored except the names and types the tables of 6.8 ask for. SQLite is the one format opened by
path, read-only and immutable, and only sqlite_master is ever selected: no row of a table is read. The path is never
stored and never put in a note.
"""
import heapq
import json
import plistlib
import re
import sqlite3
import urllib.parse
import urllib.request
from pathlib import Path

from bp import core
from bp.study import keys, safety

LANE = "data"
KINDS = {
    "data.table": "a SQLite table and its declared columns",
    "data.index": "a SQLite index and the table it is on",
    "data.trigger": "a SQLite trigger and the table it is on",
    "data.view": "a SQLite view",
    "data.plist-key": "a key path of a property list and the type of its value",
    "data.endpoint": "an operation of an OpenAPI or Swagger description, or a GraphQL query, mutation or subscription",
    "data.schema-type": "a named type of an API description, a GraphQL schema or a proto file",
    "data.security": "a security scheme of an OpenAPI or Swagger description",
    "data.rpc": "a method of a proto service",
    "secret.embedded": "a credential-like string in a text file (never its value)",
}
FORMATS = ("SQLite databases, property lists, OpenAPI and Swagger (.json, .yaml, .yml), GraphQL (.graphql, .gql, "
           "introspection .json) and .proto files")

EXTENSIONS = {".json": "json", ".yaml": "yaml", ".yml": "yaml", ".graphql": "graphql", ".gql": "graphql",
              ".proto": "proto"}
HEAD = 1024
SQLITE_MAGIC = b"SQLite format 3\x00"
BPLIST_MAGIC = b"bplist00"

PLIST_DEPTH = 6
PLIST_PATHS = 500
PLIST_WORK = 500_000            # dictionary entries read from one binary plist, repeats included
PLIST_KEY_BYTES = 16 * 1024 * 1024   # key text decoded from one binary plist, repeats included
SEGMENT_MAX = 201               # one over the key cap, so a cut key is still reported as cut
NAME_MAX = 10_000               # bytes of a SQLite object name
SQL_MAX = 1024 * 1024           # bytes of one CREATE statement that is parsed
OBJECTS_MAX = 100_000           # schema objects read from one database
SCHEMA_BYTES = 32 * 1024 * 1024  # characters of schema text kept from one database
PROGRESS_STEP = 1000            # virtual machine instructions between two progress calls
PROGRESS_CALLS = 20_000         # ... and the most calls one database may take
NESTING_MAX = 64                # proto blocks

YAML_NOTE = "YAML read by a line scanner"
UNCLOSED_NOTE = "input ends inside an unclosed block"
WAL_NOTE = "the database is in WAL mode; changes not yet written into the main file are not read"
NOT_TEXT_NOTE = "an entry whose key is empty or not text, or that holds no value, was left out"
VIRTUAL_NOTE = "a virtual table: its columns are defined by its module and are not read"
NO_SQL_NOTE = "the table definition was not read; its columns are not listed"
BAD_NAME_NOTE = "schema objects with a name that is not text, is not valid or is too long were not read"
OBJECTS_NOTE = f"more than {OBJECTS_MAX} schema objects; the rest were not read"
SCHEMA_NOTE = f"more than {SCHEMA_BYTES >> 20} MiB of schema text; the rest was not read"

METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
ROOT_TYPES = {"Query": "query", "Mutation": "mutation", "Subscription": "subscription"}
SDL_KINDS = ("type", "input", "enum", "interface", "union", "scalar")
INTROSPECTION_KINDS = {"OBJECT": "type", "INPUT_OBJECT": "input", "ENUM": "enum", "INTERFACE": "interface",
                       "UNION": "union", "SCALAR": "scalar"}
BUILT_IN = ("String", "Int", "Float", "Boolean", "ID")
TABLE_CONSTRAINTS = ("CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN")
COLUMN_CONSTRAINTS = ("CONSTRAINT", "PRIMARY", "NOT", "NULL", "UNIQUE", "CHECK", "DEFAULT", "COLLATE", "REFERENCES",
                      "GENERATED", "AS")

_SPACE = re.compile(r"\s+")
_SQL_WORD = re.compile(r"[\w$]+")
_GQL_WORD = re.compile(r"\w+")
_PROTO_WORD = re.compile(r"[\w.]+")
_SINGLE = re.compile(r"'[^']*(?:''[^']*)*'?")
_DOUBLE = re.compile(r'"[^"]*(?:""[^"]*)*"?')
_BACKTICK = re.compile(r"`[^`]*(?:``[^`]*)*`?")
_BRACKETED = re.compile(r"\[[^\]]*\]?")
_C_DOUBLE = re.compile(r'"[^"\\\n]*(?:\\.[^"\\\n]*)*"?')
_C_SINGLE = re.compile(r"'[^'\\\n]*(?:\\.[^'\\\n]*)*'?")


class _Dialect:
    def __init__(self, word, line_comment, block_comment, quotes, spaces=""):
        self.word, self.line_comment, self.block_comment, self.quotes = word, line_comment, block_comment, quotes
        self.spaces = spaces


_SQL = _Dialect(_SQL_WORD, "--", True, {"'": _SINGLE, '"': _DOUBLE, "`": _BACKTICK, "[": _BRACKETED})
_GRAPHQL = _Dialect(_GQL_WORD, "#", False, {'"': _C_DOUBLE}, ",")
_PROTO = _Dialect(_PROTO_WORD, "//", True, {'"': _C_DOUBLE, "'": _C_SINGLE})


def _tokens(text, dialect):
    """(kind, text, start, end, line) for every token: kind "w" a word, "s" a quoted string or name, "p" one other
    character, "open" a comment or block string that the text ends inside. Comments and white space are left out.
    Linear: each character is consumed once."""
    i, n, line, counted = 0, len(text), 1, 0
    while i < n:
        c = text[i]
        if c.isspace():
            i = _SPACE.match(text, i).end()
            continue
        if c in dialect.spaces:
            i += 1
            continue
        if dialect.line_comment and text.startswith(dialect.line_comment, i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        line += text.count("\n", counted, i)
        counted = i
        if dialect.block_comment and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                yield "open", "", i, n, line
                return
            i = j + 2
            continue
        if dialect is _GRAPHQL and text.startswith('"""', i):
            j = text.find('"""', i + 3)
            while j > 0 and text[j - 1] == "\\":
                j = text.find('"""', j + 3)
            if j < 0:
                yield "open", "", i, n, line
                return
            yield "s", "", i, j + 3, line
            i = j + 3
            continue
        quote = dialect.quotes.get(c)
        if quote is not None:
            end = quote.match(text, i).end()
            yield "s", text[i:end], i, end, line
            i = end
            continue
        m = dialect.word.match(text, i)
        if m:
            yield "w", m.group(0), i, m.end(), line
            i = m.end()
            continue
        yield "p", c, i, i + 1, line
        i += 1


def _short(text):
    """A name as it is joined into a longer one: scrubbed first, then cut, so a cut never leaves part of a secret."""
    return safety.scrub(safety.clean_text(text))[0][:SEGMENT_MAX]


class _File:
    """What the lane knows of the file it is reading, and the one way it emits for it."""

    def __init__(self, em, path, digest):
        self.em, self.path, self.digest = em, path, digest
        self.limitations = []
        self.coverage = "complete"
        self.seen = set()

    def partial(self, limitation):
        self.coverage = "partial"
        if limitation not in self.limitations:
            self.limitations.append(limitation)

    def emit(self, kind, key, claim, data=None, line=None, extra=()):
        """One record; the first of two with one kind and key in this file is the one kept."""
        self.em.budget.check_time()
        if (kind, key) in self.seen:
            return
        self.seen.add((kind, key))
        self.em.emit(kind, key, claim, path=self.path, digest=self.digest, line=line, data=data,
                     limitations=self.limitations + list(extra), coverage=self.coverage)


# ------------------------------------------------------------------------------------------------ SQLite

def _unquote(token):
    if token[0] != "s":
        return token[1]
    t = token[1]
    close = "]" if t[:1] == "[" else t[:1]
    body = t[1:-1] if len(t) > 1 and t.endswith(close) else t[1:]
    return body if close == "]" else body.replace(close * 2, close)


def _definitions(sql):
    """(the comma-separated definitions inside the first parentheses of a CREATE TABLE, complete)."""
    depth, parts, current = 0, [], []
    for tok in _tokens(sql, _SQL):
        kind, text = tok[0], tok[1]
        if kind == "open":
            break
        if kind == "p" and text == "(":
            depth += 1
            if depth == 1:
                continue
        elif kind == "p" and text == ")" and depth:
            depth -= 1
            if not depth:
                parts.append(current)
                return parts, True
        elif kind == "p" and text == "," and depth == 1:
            parts.append(current)
            current = []
            continue
        if depth:
            current.append(tok)
    parts.append(current)
    return parts, False


def _column(part):
    """{"name", "type"} of one column definition, or None for a table constraint."""
    if not part or (part[0][0] == "w" and part[0][1].upper() in TABLE_CONSTRAINTS):
        return None
    words, depth, end = [], 0, None
    for tok in part[1:]:
        kind, text, start = tok[0], tok[1], tok[2]
        if not depth and kind == "w" and text.upper() in COLUMN_CONSTRAINTS:
            break
        if kind == "p":
            depth += 1 if text == "(" else -1 if text == ")" else 0
        if end is not None and start > end:
            words.append(" ")
        words.append(text)
        end = tok[3]
    return {"name": _unquote(part[0]), "type": "".join(words)}


def _columns(sql):
    """(columns, complete)."""
    parts, complete = _definitions(sql)
    return [c for c in map(_column, parts) if c is not None], complete


def _uri(path):
    text = str(path)
    if text.startswith("\\\\?\\") and not text.startswith("\\\\?\\UNC\\"):
        text = text[4:]
    try:
        url = urllib.request.pathname2url(text)
    except UnicodeError:  # a name that is not valid Unicode (Linux): its bytes, percent-encoded
        url = urllib.parse.quote(text.encode("utf-8", "surrogateescape"))
    if url.startswith("//") and not url.startswith("///"):  # a UNC path: keep the server out of the URI's authority
        url = "//" + url
    return "file:" + url + "?mode=ro&immutable=1"


def _authorizer(action, first, second, _database, _source):
    """Only reading sqlite_master with the two functions the query names. Views, triggers and virtual tables are never
    referenced; this refuses them should SQLite ever try."""
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and first in ("sqlite_master", "sqlite_schema"):
        return sqlite3.SQLITE_OK
    if action == getattr(sqlite3, "SQLITE_FUNCTION", 31) and second in ("typeof", "length"):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _bounded(column, most):
    # length() of text stops at a NUL, so the size in bytes is what is measured
    return f"CASE WHEN typeof({column})='text' AND length(CAST({column} AS BLOB))<={most} THEN {column} END"


_SCHEMA_QUERY = ("SELECT " + _bounded("type", 20) + ", " + _bounded("name", NAME_MAX) + ", "
                 + _bounded("tbl_name", NAME_MAX) + ", " + _bounded("sql", SQL_MAX)
                 + " FROM sqlite_master")    # no ORDER BY: a sorter would hold every row before the size is known


def _schema(path, budget):
    """(rows of sqlite_master in sorted order, the limitation that says rows were left or None): Skip('malformed'),
    ('limit') or ('error'); Stop for the time limit. Rows can share pages in a crafted file, so their total size is
    not bounded by the file's and is counted here."""
    calls = [0]

    def progress():
        calls[0] += 1
        return 1 if calls[0] > PROGRESS_CALLS or budget.clock() - budget.started > budget.limits["timeLimit"] else 0

    con = None
    try:
        con = sqlite3.connect(_uri(path), uri=True)
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        con.set_progress_handler(progress, PROGRESS_STEP)
        con.execute("PRAGMA query_only=1")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA cell_size_check=ON")
        con.set_authorizer(_authorizer)
        rows, size, left = [], 0, None
        for row in con.execute(_SCHEMA_QUERY):
            size += sum(len(value) for value in row if isinstance(value, str))
            if len(rows) >= OBJECTS_MAX or size > SCHEMA_BYTES:
                left = OBJECTS_NOTE if len(rows) >= OBJECTS_MAX else SCHEMA_NOTE
                break
            rows.append(row)
        rows.sort(key=lambda row: tuple(value if isinstance(value, str) else "" for value in row))
        return rows, left
    except (sqlite3.Error, sqlite3.Warning, ValueError, OverflowError, UnicodeError, MemoryError, OSError) as e:
        budget.check_time()
        if calls[0] > PROGRESS_CALLS:
            raise safety.Skip("limit") from None
        # the message is not kept: it may name the file
        cannot_open = isinstance(e, OSError) or "unable to open" in str(e)
        raise safety.Skip("error" if cannot_open else "malformed") from None
    finally:
        if con is not None:
            con.close()


def _sqlite(target, em, rel, head):
    size = target.size if rel == "." else target.size_of(rel)
    if size > em.budget.limits["hashBytes"]:
        raise safety.Skip("too-large")
    path = target.path if rel == "." else target.path / rel
    rows, left = _schema(path, em.budget)
    if rel == ".":
        digest = target.digest
    else:
        try:
            digest = core.proof_digest(path)
        except OSError:
            raise safety.Skip("error") from None
    f = _File(em, rel, digest)
    if head[18:19] == b"\x02" or head[19:20] == b"\x02":
        f.partial(WAL_NOTE)
    if any("\ufffd" in value for row in rows for value in row if value):
        f.partial(safety.UTF8_NOTE)
        em.note(safety.UTF8_NOTE)
    if left:
        f.partial(left)
        em.note(left)
    unread = 0
    for kind, name, table, sql in rows:
        em.budget.check_time()
        if kind not in ("table", "index", "trigger", "view") or not name or not name.strip():
            unread += 1
            continue
        if name.lower().startswith("sqlite_"):
            continue
        if kind == "view":
            f.emit("data.view", name, f"The database has the view {name}.", {})
        elif kind != "table":
            if table is None:
                unread += 1
                continue
            f.emit("data." + kind, name, f"The database has the {kind} {name} on the table {table}.",
                   {"table": table})
        else:
            columns, extra = [], []
            if sql is None:
                extra = [NO_SQL_NOTE]
            elif [t[1].upper() for _, t in zip(range(2), _tokens(sql, _SQL))] == ["CREATE", "VIRTUAL"]:
                extra = [VIRTUAL_NOTE]
            else:
                columns, complete = _columns(sql)
                if not complete:
                    extra = [NO_SQL_NOTE]
            f.emit("data.table", name, f"The database has the table {name}.", {"columns": columns}, extra=extra)
    if unread:
        em.note(BAD_NAME_NOTE)
    em.budget.bytes(size)
    em.budget.scanned()


# ------------------------------------------------------------------------------------------------ property lists

_DICT, _ARRAY = "dict", "array"


class _Parsed:
    """A property list plistlib has parsed (XML)."""

    def kind(self, node):
        if isinstance(node, bool):
            return "bool"
        for types, name in ((dict, _DICT), (list, _ARRAY), (str, "string"), (int, "integer"), (float, "real"),
                            ((bytes, bytearray), "data"), (plistlib.UID, "integer")):
            if isinstance(node, types):
                return name
        return "date" if hasattr(node, "isoformat") else None

    def items(self, node):
        return node.items() if isinstance(node, dict) else []

    def first(self, node):
        return node[:1] if isinstance(node, list) else []

    def ident(self, node):
        return id(node)


class _Binary:
    """A binary property list read only where the key walk looks, with every offset checked. Values are never decoded:
    an object's type is in its first byte. (plistlib builds the whole object graph, and a crafted file makes that
    take time and memory out of all proportion to its size.) A node is its offset."""

    def __init__(self, data):
        self.data = data
        self.work, self.key_bytes = 0, 0
        self._items = {}
        if len(data) < 40:
            raise ValueError("too short")
        trailer = data[-32:]
        self.offset_size, self.ref_size = trailer[6], trailer[7]
        self.count = int.from_bytes(trailer[8:16], "big")
        top = int.from_bytes(trailer[16:24], "big")
        self.table = int.from_bytes(trailer[24:32], "big")
        if not (1 <= self.offset_size <= 8 and 1 <= self.ref_size <= 8 and self.count >= 1 and self.table >= 8
                and self.table + self.count * self.offset_size <= len(data) - 32):
            raise ValueError("bad trailer")
        self.top = self.offset(top)

    def offset(self, ref):
        if not 0 <= ref < self.count:
            raise ValueError("reference out of range")
        at = self.table + ref * self.offset_size
        offset = int.from_bytes(self.data[at:at + self.offset_size], "big")
        if not 8 <= offset < self.table:
            raise ValueError("offset out of range")
        return offset

    def take(self, at, n):
        if n < 0 or at + n > self.table:
            raise ValueError("object runs past the end")
        return self.data[at:at + n]

    def sized(self, at):
        """(length, where the content starts) of the object at `at`."""
        low = self.data[at] & 0x0F
        if low != 0x0F:
            return low, at + 1
        marker = self.take(at + 1, 1)[0]
        if marker & 0xF0 != 0x10 or marker & 0x0F > 3:
            raise ValueError("bad length")
        width = 1 << (marker & 0x0F)
        return int.from_bytes(self.take(at + 2, width), "big"), at + 2 + width

    def kind(self, at):
        token = self.data[at]
        if token in (0x08, 0x09):
            return "bool"
        if token == 0x00:
            return None
        if token == 0x33:
            return "date"
        if token == 0x0F:
            return "data"
        name = {0x1: "integer", 0x2: "real", 0x4: "data", 0x5: "string", 0x6: "string", 0x8: "integer", 0xA: _ARRAY,
                0xD: _DICT}.get(token >> 4)
        if name is None:
            raise ValueError("unknown object type")
        return name

    def key(self, at):
        token = self.data[at] >> 4
        if token not in (0x5, 0x6):
            return None
        n, start = self.sized(at)
        n *= 2 if token == 0x6 else 1
        self.key_bytes += n
        if self.key_bytes > PLIST_KEY_BYTES:
            raise safety.Skip("limit")
        return self.take(start, n).decode("ascii" if token == 0x5 else "utf-16-be", "replace")

    def items(self, at):
        if self.data[at] >> 4 != 0xD:
            return []
        out = self._items.get(at)
        if out is None:
            n, start = self.sized(at)
            refs = self.take(start, 2 * n * self.ref_size)   # a length past the end is damage
            self.work += n
            if self.work > PLIST_WORK:
                raise safety.Skip("limit")
            size = self.ref_size
            refs = [int.from_bytes(refs[i:i + size], "big") for i in range(0, len(refs), size)]
            out = self._items[at] = [(self.key(self.offset(refs[i])), self.offset(refs[n + i])) for i in range(n)]
        return out

    def first(self, at):
        if self.data[at] >> 4 != 0xA:
            return []
        n, start = self.sized(at)
        if not n:
            return []
        self.take(start, n * self.ref_size)
        return [self.offset(int.from_bytes(self.take(start, self.ref_size), "big"))]

    def ident(self, at):
        return at


class _KeyPaths:
    """The key paths of a property list (6.8): dictionary keys joined by '.', an array as '[]' with its first element,
    at most PLIST_DEPTH segments. Nothing here follows a reference deeper than that, so a cycle ends too."""

    def __init__(self, source, budget):
        self.source, self.budget = source, budget
        self._children, self._totals, self._segments = {}, {}, {}
        self.left_out = False   # a key that is empty or not text

    def segment(self, key):
        out = self._segments.get(key)
        if out is None:
            out = self._segments[key] = _short(key)
        return out

    def children(self, node):
        """[(segment, is an array element, child)] in segment order."""
        ident = self.source.ident(node)
        out = self._children.get(ident)
        if out is None:
            out = []
            kind = self.source.kind(node)
            if kind == _ARRAY:
                out = [("[]", True, child) for child in self.source.first(node) if self.source.kind(child)]
            elif kind == _DICT:
                for key, child in self.source.items(node):
                    self.budget.check_time()
                    if not isinstance(key, str) or not key or not self.source.kind(child):
                        self.left_out = True
                        continue
                    out.append((self.segment(key), False, child))
                out.sort(key=lambda c: c[0])
            self._children[ident] = out
        return out

    def total(self, node, depth):
        """(paths under node with `depth` segments left, whether anything lies deeper), counted once per node."""
        key = (self.source.ident(node), depth)
        out = self._totals.get(key)
        if out is None:
            n, cut = 0, False
            for _, _, child in self.children(node):
                self.budget.check_time()
                n += 1
                if depth > 1:
                    more, deeper = self.total(child, depth - 1)
                    n, cut = n + more, cut or deeper
                else:
                    cut = cut or bool(self.children(child))
            out = self._totals[key] = (n, cut)
        return out

    def first_paths(self, root, most):
        """[(path, type)]: the first `most` distinct paths in sorted order. A child's path starts with its parent's, so
        taking the smallest pending path, then adding its next sibling and its first child, gives sorted order."""
        heap, out, seen, seq = [], [], set(), 0

        def push(prefix, items, i, depth):
            nonlocal seq
            if i < len(items):
                segment, element, _ = items[i]
                path = prefix + (segment if element or not prefix else "." + segment)
                seq += 1
                heapq.heappush(heap, (path, seq, prefix, items, i, depth))

        push("", self.children(root), 0, 1)
        while heap and len(out) < most:
            self.budget.check_time()
            path, _, prefix, items, i, depth = heapq.heappop(heap)
            child = items[i][2]
            push(prefix, items, i + 1, depth)
            if depth < PLIST_DEPTH:
                push(path, self.children(child), 0, depth + 1)
            if path not in seen:
                seen.add(path)
                out.append((path, self.source.kind(child)))
        return out


def _plist_records(f, source, root):
    paths = _KeyPaths(source, f.em.budget)
    total, deeper = paths.total(root, PLIST_DEPTH)
    found = paths.first_paths(root, PLIST_PATHS)
    if deeper:
        note = safety.deeper_note(PLIST_DEPTH)
        f.partial(note)
        f.em.note("a property list: " + note)
    if len(found) == PLIST_PATHS and total > PLIST_PATHS:
        note = f"more than {PLIST_PATHS} plist key paths; {total - PLIST_PATHS} not recorded"
        f.partial(note)
        f.em.note(note)
    if paths.left_out:
        f.partial(NOT_TEXT_NOTE)
        f.em.note("a property list: " + NOT_TEXT_NOTE)
    for path, kind in found:
        f.emit("data.plist-key", path, f"The property list has the key {path}.", {"type": kind})


def _binary_plist(target, em, rel, data):
    f = _File(em, rel, target.digest_of(rel, data))
    source = _Binary(data)      # its ValueError and IndexError are damage: run() turns them into a skip
    _plist_records(f, source, source.top)


def _xml_plist(f, text):
    if "<!ENTITY" in text:  # plistlib refuses them too; no version of it is trusted to
        raise safety.Skip("malformed")
    try:
        root = plistlib.loads(text.encode("utf-8"), fmt=plistlib.FMT_XML)
    except RecursionError:
        raise safety.Skip("depth") from None
    except Exception:  # expat and plistlib raise many types on damaged input; none of them is a stop or a skip
        raise safety.Skip("malformed") from None
    _plist_records(f, _Parsed(), root)


# ------------------------------------------------------------------------------------------------ JSON

def _operation_path(path):
    """A path of an API description templated as 6.3 says. A segment that the route rule would drop (a Next.js route
    group or slot, which an API path such as /users/@me is not) is kept as written."""
    out = []
    for segment in path.split("#", 1)[0].split("?", 1)[0].split("/"):
        if segment:
            templated = keys.path_template("/" + segment)[1:]
            out.append(templated or segment)
    return "/" + "/".join(out)


def _obj(value):
    return value if isinstance(value, dict) else {}


def _openapi(f, doc):
    unread = 0
    for path, item in _obj(doc.get("paths")).items():
        f.em.budget.check_time()
        if path.startswith("x-"):
            continue
        if not isinstance(item, dict):
            unread += 1
            continue
        templated = None
        for method in METHODS:
            if method not in item:
                continue
            operation = item[method]
            if not isinstance(operation, dict):
                unread += 1
                continue
            templated = templated or _operation_path(path)
            key = f"{method.upper()} {templated}"
            oid, tags = operation.get("operationId"), operation.get("tags")
            f.emit("data.endpoint", key, f"The API description declares {key}.",
                   {"operationId": oid if isinstance(oid, str) else None,
                    "tags": [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []})
    components = _obj(doc.get("components")) if "openapi" in doc else {}
    swagger = doc if "swagger" in doc else {}
    for schemas in (components.get("schemas"), swagger.get("definitions")):
        for name in _obj(schemas):
            f.emit("data.schema-type", name, f"The API description defines the schema {name}.", {"kind": "schema"})
    for schemes in (components.get("securitySchemes"), swagger.get("securityDefinitions")):
        for name, scheme in _obj(schemes).items():
            kind = _obj(scheme).get("type")
            f.emit("data.security", name, f"The API description defines the security scheme {name}.",
                   {"type": kind if isinstance(kind, str) else ""},
                   extra=() if isinstance(kind, str) else ("the scheme has no type",))
    if unread:
        f.em.note("path items or operations that are not objects were not read")


def _introspection(f, schema):
    types = schema.get("types") if isinstance(schema, dict) else None
    if not isinstance(types, list):
        raise safety.Skip("malformed")
    unread = 0
    for entry in types:
        f.em.budget.check_time()
        entry = _obj(entry)
        name, kind = entry.get("name"), entry.get("kind")
        kind = INTROSPECTION_KINDS.get(kind) if isinstance(kind, str) else None
        if not isinstance(name, str) or not name or kind is None:
            unread += 1
            continue
        if name.startswith("__") or (kind == "scalar" and name in BUILT_IN):
            continue
        f.emit("data.schema-type", name, f"The GraphQL schema declares {name}.", {"kind": kind})
        operation = ROOT_TYPES.get(name)
        fields = entry.get("fields")
        if operation is None or not isinstance(fields, list):
            continue
        for field in fields:
            field = _obj(field).get("name")
            if isinstance(field, str) and field:
                f.emit("data.endpoint", f"{operation} {field}", f"The GraphQL schema offers the {operation} {field}.",
                       {})
    if unread:
        f.em.note("GraphQL types without a name and a known kind were not read")


def _json(f, text):
    doc = json.loads(text)      # run() turns RecursionError into a depth skip, any other parse error into malformed
    if isinstance(doc, dict):
        if "openapi" in doc or "swagger" in doc:
            return _openapi(f, doc)
        data = doc.get("data")
        for holder in (doc, _obj(data)):
            if "__schema" in holder:
                return _introspection(f, holder["__schema"])
    raise safety.Skip("unsupported")


# ------------------------------------------------------------------------------------------------ OpenAPI YAML

def _yaml(f, text):
    lines = text.split("\n")
    if not any(line.startswith("openapi:") for line in lines):
        raise safety.Skip("unsupported")
    f.limitations.append(YAML_NOTE)
    path = None
    for number, line in enumerate(lines, 1):
        if not number % 1000:
            f.em.budget.check_time()
        line = line.rstrip("\r")
        body = line.lstrip(" ")
        indent = len(line) - len(body)
        if not body.strip() or body.startswith("#"):
            continue
        if indent <= 2:
            stripped = body.rstrip()
            is_path = indent == 2 and stripped.startswith("/") and stripped.endswith(":") \
                and len(stripped.split()) == 1
            path = stripped[:-1] if is_path else None
        elif indent == 4 and path is not None:
            method, colon, _ = body.partition(":")
            if colon and method in METHODS:
                key = f"{method.upper()} {_operation_path(path)}"
                f.emit("data.endpoint", key, f"The API description declares {key}.",
                       {"operationId": None, "tags": []}, line=number)


# ------------------------------------------------------------------------------------------------ GraphQL SDL

def _graphql(f, text):
    types, fields = [], []      # (kind, name, line), (operation, name, line)
    braces = parens = 0
    keyword = owner = pending = None
    previous = ("", "")             # the token before this one, as (kind, text)
    open_end = False
    for n, (kind, word, _, _, line) in enumerate(_tokens(text, _GRAPHQL)):
        if not n % 4096:
            f.em.budget.check_time()
        if kind == "open":
            open_end = True
            break
        if pending is not None:     # a name in a root type's block is a field when '(' or ':' follows it
            if kind == "p" and word in "(:":
                fields.append(pending)
            pending = None
        if kind == "p" and word == "{":
            braces += 1
        elif kind == "p" and word == "}":
            braces = max(0, braces - 1)
            if not braces:
                owner = None
        elif kind == "p" and word in "()":
            parens = parens + 1 if word == "(" else max(0, parens - 1)
        elif kind == "w" and not braces and not parens:
            if keyword is not None:
                owner = ROOT_TYPES.get(word) if keyword[0] == "type" else None
                if not keyword[1]:
                    types.append((keyword[0], word, keyword[2]))
                keyword = None
            elif word in SDL_KINDS and previous[1] != "@":
                keyword = (word, previous == ("w", "extend"), line)
            elif word in ("schema", "directive") and previous[1] != "@":
                owner = None    # a root type declared without a block owns no later block
        elif kind == "w" and braces == 1 and not parens and owner is not None and previous[1] != "@":
            pending = (owner, word, line)
        previous = (kind, word)
    if open_end or braces or parens:
        f.partial(UNCLOSED_NOTE)
        f.em.note("a GraphQL file: " + UNCLOSED_NOTE)
    for kind, name, line in types:
        if not name.startswith("__"):
            f.emit("data.schema-type", name, f"The GraphQL schema declares {name}.", {"kind": kind}, line=line)
    for operation, name, line in fields:
        f.emit("data.endpoint", f"{operation} {name}", f"The GraphQL schema offers the {operation} {name}.", {},
               line=line)


# ------------------------------------------------------------------------------------------------ proto

def _rpc(window):
    """(name, request, response) of the tokens of `rpc M ( [stream] A ) returns ( [stream] B )`, or None."""
    words = [t[1] for t in window]
    try:
        name, i = words[1], 2
        types = []
        for opener in ("(", "("):
            if words[i] != opener:
                return None
            i += 1
            if words[i] == "stream" and words[i + 1] != ")":
                i += 1
            if window[i][0] != "w" or words[i + 1] != ")":
                return None
            types.append(words[i])
            i += 2
            if len(types) == 1:
                if words[i] != "returns":
                    return None
                i += 1
    except IndexError:
        return None
    return (name, types[0], types[1]) if window[1][0] == "w" else None


def _proto(f, text):
    stack = []          # (block kind, the dotted name) per open brace
    window = []         # the first tokens since the last '{', '}' or ';' (what an rpc is read from)
    tail = []           # ... and the last two (what declares a block)
    found = []          # (kind, key, claim, data, line), emitted once the whole text is known to be closed or not
    open_end = too_deep = False
    for n, token in enumerate(_tokens(text, _PROTO)):
        if not n % 4096:
            f.em.budget.check_time()
        kind, word = token[0], token[1]
        if kind == "open":
            open_end = True
            break
        if kind != "p" or word not in "{};":
            if len(window) < 16:
                window.append(token)
            tail = tail[-1:] + [token]
            continue
        inside = stack[-1] if stack else ("file", "")
        if inside[0] == "service" and window and window[0][1] == "rpc":
            rpc = _rpc(window)
            if rpc:
                name, request, response = rpc
                key = f"{inside[1]}.{_short(name)}"
                found.append(("data.rpc", key, f"The proto file declares the rpc {key}.",
                              {"request": request, "response": response}, window[0][4]))
        if word == "{":
            block = ("other", "")
            if len(tail) == 2 and tail[0][1] in ("message", "enum", "service") and tail[1][0] == "w" \
                    and inside[0] in ("file", "message"):
                what = tail[0][1]
                name = _short(tail[1][1])
                if inside[1] and what != "service":
                    name = f"{inside[1]}.{name}"[:SEGMENT_MAX]
                block = (what, name)
                if what != "service" and len(stack) < NESTING_MAX:
                    found.append(("data.schema-type", name, f"The proto file declares the {what} {name}.",
                                  {"kind": what}, tail[0][4]))
            if len(stack) >= NESTING_MAX:
                too_deep, block = True, ("other", "")
            stack.append(block)
        elif word == "}" and stack:
            stack.pop()
        window, tail = [], []
    if too_deep:
        note = safety.deeper_note(NESTING_MAX)
        f.partial(note)
        f.em.note("a proto file: " + note)
    if open_end or stack:
        f.partial(UNCLOSED_NOTE)
        f.em.note("a proto file: " + UNCLOSED_NOTE)
    for kind, key, claim, data, line in found:
        f.emit(kind, key, claim, data, line=line)


# ------------------------------------------------------------------------------------------------ the lane

def _sniff(head):
    """The format the first bytes show, or None."""
    if head.startswith(SQLITE_MAGIC):
        return "sqlite"
    if head.startswith(BPLIST_MAGIC):
        return "bplist"
    body = head[3:] if head.startswith(b"\xef\xbb\xbf") else head
    if b"<plist" in head and body.lstrip().startswith(b"<"):
        return "plist"
    return None


def _by_extension(name):
    lower = name.lower()
    return next((kind for ext, kind in EXTENSIONS.items() if lower.endswith(ext)), None)


def detect(path):
    """A folder; a file with one of the extensions; or one whose first bytes are SQLite's or a property list's."""
    path = Path(path)
    if path.is_dir() or _by_extension(path.name):
        return True
    try:
        return _sniff(safety.read_head(path, HEAD, safety.Budget())) is not None
    except safety.Skip:
        return False


_TEXT = {"json": _json, "yaml": _yaml, "graphql": _graphql, "proto": _proto, "plist": _xml_plist}


def _read(target, em, rel):
    head = target.head(rel, HEAD)
    kind = _sniff(head) or _by_extension(target.name if rel == "." else rel)
    if kind is None:
        raise safety.Skip("unsupported")
    if kind == "sqlite":
        return _sqlite(target, em, rel, head)
    data = target.read(rel, em.budget.limits["textBytes"])
    if kind == "bplist":
        return _binary_plist(target, em, rel, data)
    text, replaced = safety.decode_text(data)
    em.text(rel, text)
    digest = target.digest_of(rel, data)
    f = _File(em, rel, digest)
    if replaced:
        f.partial(safety.UTF8_NOTE)
        em.note(safety.UTF8_NOTE)
    _, names = safety.scrub(text)
    for name in sorted(set(names)):      # the engine scrubs the key and the claim, path included
        f.emit("secret.embedded", f"{name}@{rel}", f"A credential-like string ({name}) is embedded in {rel}.",
               {"count": names.count(name)})
    _TEXT[kind](f, text)


def run(target, em, opts):
    """Read every selected file of the target in sorted order. A file that cannot be read or parsed is a skip; one
    note per reason says how many (never which: a note holds no name)."""
    skipped = {}
    rels = target.files() if target.kind == "folder" else ["."]
    try:
        for rel in rels:
            em.budget.check_time()
            try:
                _read(target, em, rel)
                continue
            except safety.Skip as e:
                reason, note = e.reason, e.note
            except safety.PARSE_ERRORS as e:    # a parser error nothing above expected costs this file, not the rest
                reason, note = "depth" if isinstance(e, RecursionError) else "malformed", None
            em.skip(rel, reason, note)
            counted = "error" if reason == safety.MISSING else reason  # em.skip writes the note of a gone file
            skipped[counted] = skipped.get(counted, 0) + 1
    finally:
        for reason, count in sorted(skipped.items()):
            em.note(f"the data lane did not read {count} file(s): {reason}")
