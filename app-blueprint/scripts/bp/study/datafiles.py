"""study.datafiles: the data lane (contract 6.8): SQLite schemas, property lists, OpenAPI and Swagger, GraphQL and
proto files.

Every byte is written by someone else, so: nothing is run, fetched or extracted; every regular expression and scanner
is linear; no walk recurses deeper than a stated bound; a file that cannot be read or parsed is skipped, counted and
noted; and no value is stored except the names and types the tables of 6.8 ask for. SQLite is the one format opened by
path, read-only and immutable, and only sqlite_master is ever selected: no row of a table is read. The path is never
stored and never put in a note.

SQLite reads and parses a whole schema before the first row, and does not call the progress handler inside one
statement. So the schema is always read by a child process, which is killed at the time limit. In it, memory is bounded
by the heap limit, and a statement's length where Connection.setlimit exists. That child is the one program this module
starts, it starts none itself, and nothing of the target is run. Its whole program is the text _HELPER below: it loads
Python's own library and no file of the tool, because a project's copy of the tool lies in the project.

A name that overlaps a credential-like string of the text it stands in is not stored: a tokenizer splits names at '-',
'.' and spaces, and a piece of a secret matches no pattern on its own. A file that was not read in full (a cap, a
damaged part, a dropped name) has partial records, which is what `study compare` reads.
"""
import bisect
import contextlib
import heapq
import json
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from bp import core, evidence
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
PLIST_COUNT = 100_000           # distinct key paths counted for the note on the ones that were not recorded
PLIST_STEPS = 1_000_000          # steps of the walk over the key paths: equal keys give one path many times
PLIST_WORK = 500_000            # dictionary entries read from one binary plist, repeats included
PLIST_KEY_BYTES = 16 * 1024 * 1024   # key text decoded from one binary plist, repeats included
SEGMENT_MAX = 201               # one over the key cap, so a cut key is still reported as cut
NAME_MAX = 10_000               # bytes of a SQLite object name
SQL_MAX = 1024 * 1024           # bytes of one CREATE statement that is parsed
OBJECTS_MAX = 100_000           # schema objects read from one database
SCHEMA_BYTES = 32 * 1024 * 1024  # characters of schema text kept from one database
# bytes of the child's answer that are read: it is UTF-8, so at most 4 for a character of schema text, and the rows
OUTPUT_MAX = 4 * SCHEMA_BYTES + 64 * OBJECTS_MAX
PROGRESS_STEP = 10              # virtual machine instructions between two progress calls (one can take long)
PROGRESS_CALLS = 2_000_000      # ... and the most calls one database may take
# SQLite reads and parses the whole schema before the first row, so only its own allocator can bound that. The pragma is
# process-wide and can only be lowered: every connection of this process stays under it after the first database.
HEAP_LIMIT = 256 * 1024 * 1024
STOPPED_KEPT = 2000             # records of an unfinished file still stored once the study has stopped
COLUMN_TOKENS = 100             # tokens kept of one column definition
CHILD_LATE = 75                 # exit status of a child that ended itself at its deadline
CHILD_GRACE = 2.0               # seconds after the time given: the study's process normally kills it first
CHILD_ENVIRONMENT = ("SYSTEMROOT", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH")  # what starting Python itself may need
NESTING_MAX = 64                # proto blocks

YAML_NOTE = "YAML read by a line scanner"
SECRET_NAME_NOTE = "a name that overlaps a credential-like string was not stored"
NO_HEAP_NOTE = "a SQLite database was not read: this SQLite cannot limit its memory use"
MEMORY_NOTE = f"a SQLite database needs more than {HEAP_LIMIT >> 20} MiB of memory to read its schema"
LONG_SQL_NOTE = f"a SQLite database was not read: it has a statement over {SQL_MAX >> 20} MiB"
NO_CHILD_NOTE = "a SQLite database was not read: no helper process could be started to bound the time"
SLOW_NOTE = "a SQLite database was not read within the time limit"
OUTPUT_NOTE = "a SQLite database was not read: the helper process gave more than an answer can hold"
STEPS_NOTE = "a property list was not read in full: the walk over its key paths stopped at the step limit"
UNREAD_OBJECT_NOTE = "trigger or index entries without a table, and objects of an unknown type, were not read"
BAD_SECTION_NOTE = "a part of an API description that does not have the expected shape was not read"
BAD_RPC_NOTE = "an rpc statement that could not be read was left out"
STOPPED_NOTE = "the study stopped inside this file"
UNCLOSED_NOTE = "input ends inside an unclosed block"
WAL_NOTE = "the database is in WAL mode; changes not yet written into the main file are not read"
NOT_TEXT_NOTE = "an entry whose key is empty or not text, or that holds no value, was left out"
VIRTUAL_NOTE = "a virtual table: its columns are defined by its module and are not read"
NO_SQL_NOTE = "the table definition was not read; its columns are not listed"
BAD_NAME_NOTE = "schema objects with a name that is not text, is blank or is too long were not read"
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
    """A name as it is joined into a longer one. Every name is checked for secrets before it comes here."""
    return safety.clean_text(text)[:SEGMENT_MAX]


class _Secrets:
    """The secret spans of one whole text, found once."""

    def __init__(self, text):
        self.spans = [(start, end) for start, end, _ in safety.Prepared(text).secret_spans()]
        self.starts = [start for start, _ in self.spans]

    def overlaps(self, start, end):
        i = bisect.bisect_left(self.starts, end) - 1
        return i >= 0 and self.spans[i][1] > start


class _File:
    """What the lane knows of the file it is reading. Records are kept until the file has been read, so that all of them
    can say what was not read."""

    def __init__(self, em, path, digest, text=None):
        self.em, self.path, self.digest = em, path, digest
        self.secrets = _Secrets(text) if text is not None else None
        self.limitations = []
        self.coverage = "complete"
        self.capped = False         # one of the tool's limits, not damage
        self.records = []
        self.seen = set()
        self.skipped_as = None      # the reason of a file that is a skip and still has records
        self.secret_records = 0     # the first of the records: stored however the file ends

    def partial(self, limitation, cap=False):
        self.coverage = "partial"
        self.capped = self.capped or cap
        if limitation not in self.limitations:
            self.limitations.append(limitation)
            self.em.note(limitation)

    def holds_secret(self, name, start=None, end=None):
        """True, and counted, when the name must not be stored: it holds a credential-like string, or it stands at
        (start, end) of the text and overlaps one of the whole text."""
        if safety.scrub(safety.clean_text(name))[1] \
                or (start is not None and self.secrets is not None and self.secrets.overlaps(start, end)):
            self.partial(SECRET_NAME_NOTE, cap=True)
            return True
        return False

    def emit(self, kind, key, claim, data=None, line=None, extra=()):
        """One record; the first of two with one kind and key in this file is the one kept. extra: what was not read
        of this one record."""
        self.em.budget.check_time()
        if (kind, key) in self.seen:
            return
        self.seen.add((kind, key))
        for limitation in extra:
            self.em.note(limitation)
        trimmed = False
        if data:    # only what will be stored is kept: a table can have thousands of columns, and there are many tables
            data, trimmed = evidence._trim_data(evidence._clean_data(data)[0])
        self.records.append((kind, key, claim, data, line, list(extra), trimmed))

    def flush(self, stopped=False):
        """Hand the records to the engine. Returns the skip reason when the file has none but was not read in full,
        else None: a file that is partly unread must leave a mark."""
        records, self.records = self.records[:STOPPED_KEPT] if stopped else self.records, []
        handed = []
        try:
            for kind, key, claim, data, line, extra, trimmed in records:
                if not stopped:
                    self.em.budget.check_time()
                lost = [evidence.DATA_TRIMMED] if trimmed else []
                handed.append(self.em.emit(
                    kind, key, claim, path=self.path, digest=self.digest, line=line, data=data,
                    limitations=self.limitations + extra + lost, coverage="partial" if extra else self.coverage))
        except safety.Stop:
            if not stopped:     # the rest is for run(); what the engine already has may not say complete
                self.records = records[len(handed):]
                for rid in handed:
                    self._cut_short(rid)
            raise
        if self.skipped_as:
            return self.skipped_as
        if records or self.coverage == "complete":
            return None
        return "limit" if self.capped else "malformed"

    def flush_secrets(self):
        """For a file that ends as a skip: its text was scanned whole, so what the scan found is stored."""
        self.records = self.records[:self.secret_records]
        self.flush(stopped=True)

    def _cut_short(self, rid):
        record = self.em.records.get(rid)
        if record is not None:
            record["coverage"] = "partial"
            if STOPPED_NOTE not in record["limitations"]:
                record["limitations"] = [*record["limitations"], STOPPED_NOTE]


# ------------------------------------------------------------------------------------------------ SQLite

def _unquote(token):
    if token[0] != "s":
        return token[1]
    t = token[1]
    close = "]" if t[:1] == "[" else t[:1]
    body = t[1:-1] if len(t) > 1 and t.endswith(close) else t[1:]
    return body if close == "]" else body.replace(close * 2, close)


def _position(sql, name):
    """(start, end) of the first word or quoted name of a statement that spells `name`, or None."""
    wanted = name.lower()       # SQL names do not differ by case
    return next(((t[2], t[3]) for t in _tokens(sql, _SQL) if t[0] in ("w", "s") and _unquote(t).lower() == wanted),
                None)


NAME_PIECE = 8      # a name the statement does not spell is a piece of a secret only from this length


def _definitions(sql, done):
    """Call done(tokens) with each comma-separated definition inside the first parentheses of a CREATE TABLE, one at a
    time and only its first COLUMN_TOKENS tokens, so memory does not grow with the statement. True when the
    parentheses closed."""
    depth, current = 0, []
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
                done(current)
                return True
        elif kind == "p" and text == "," and depth == 1:
            done(current)
            current = []
            continue
        if depth and len(current) < COLUMN_TOKENS:
            current.append(tok)
    done(current)
    return False


def _column(part, hidden):
    """{"name", "type"} of one column definition, or None for a table constraint and for a column whose name may not
    be stored (hidden(name, start, end) says so; a type that may not be is left empty)."""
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
    name = _unquote(part[0])
    if hidden(name, part[0][2], part[0][3]):
        return None
    spelled = "".join(words)
    if words and hidden(spelled, part[1][2], end):
        spelled = ""
    return {"name": name, "type": spelled}


def _columns(sql, hidden):
    """(columns, complete)."""
    out = []

    def done(part):
        column = _column(part, hidden)
        if column is not None:
            out.append(column)

    return out, _definitions(sql, done)


# The program that reads one schema, as text: Python gets it with -c. It must stay on its own. It is told nothing of
# where the tool is, and it may import nothing but Python's own library: the tool's folder is, in a project, a folder
# anybody who writes to the project can put a json.py or a .pyc into. The tests load this text as a module.
_HELPER = "".join(f"{name} = {value!r}\n" for name, value in (
    ("NAME_MAX", NAME_MAX), ("SQL_MAX", SQL_MAX), ("OBJECTS_MAX", OBJECTS_MAX), ("SCHEMA_BYTES", SCHEMA_BYTES),
    ("PROGRESS_STEP", PROGRESS_STEP), ("PROGRESS_CALLS", PROGRESS_CALLS), ("HEAP_LIMIT", HEAP_LIMIT),
    ("CHILD_LATE", CHILD_LATE), ("CHILD_GRACE", CHILD_GRACE), ("NO_HEAP_NOTE", NO_HEAP_NOTE),
    ("MEMORY_NOTE", MEMORY_NOTE), ("LONG_SQL_NOTE", LONG_SQL_NOTE), ("SLOW_NOTE", SLOW_NOTE),
    ("OBJECTS_NOTE", OBJECTS_NOTE), ("SCHEMA_NOTE", SCHEMA_NOTE))) + r'''
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.parse


class Unread(Exception):
    """The schema is not read: the reason of a skip, and a note or None."""

    def __init__(self, reason, note=None):
        super().__init__(reason)
        self.reason, self.note = reason, note


def uri(path):
    """The address SQLite opens the file by. Built here: urllib.request is a large part of the start."""
    text = str(path)
    if text.startswith("\\\\?\\") and not text.startswith("\\\\?\\UNC\\"):
        text = text[4:]
    if os.name == "nt":
        text = text.replace("\\", "/")
    url = urllib.parse.quote(os.fsencode(text), safe="/:")
    if url.startswith("/"):
        url = "//" + url        # an empty authority: "file:///x", and "file:////server/share" for a UNC path
    elif os.name == "nt" and url[1:2] == ":":
        url = "///" + url
    return "file:" + url + "?mode=ro&immutable=1"


def authorizer(action, first, second, _database, _source):
    """Only reading sqlite_master with the two functions the query names. Views, triggers and virtual tables are never
    referenced; this refuses them should SQLite ever try."""
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and first in ("sqlite_master", "sqlite_schema"):
        return sqlite3.SQLITE_OK
    if action == getattr(sqlite3, "SQLITE_FUNCTION", 31) and second in ("typeof", "length"):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def bounded(column, most):
    # length() of text stops at a NUL, so the size in bytes is what is measured
    return f"CASE WHEN typeof({column})='text' AND length(CAST({column} AS BLOB))<={most} THEN {column} END"


SCHEMA_QUERY = ("SELECT " + bounded("type", 20) + ", " + bounded("name", NAME_MAX) + ", "
                + bounded("tbl_name", NAME_MAX) + ", "
                # a statement over the cap is 0, which no text is: the database is then not used
                "CASE WHEN typeof(sql)='text' THEN CASE WHEN length(CAST(sql AS BLOB))<="
                + str(SQL_MAX) + " THEN sql ELSE 0 END END"
                + " FROM sqlite_master")    # no ORDER BY: a sorter would hold every row before the size is known


def limit_memory(con):
    """Put SQLite's own allocator under HEAP_LIMIT, or Unread: a schema is never read without it. An older SQLite does
    not know the pragma; a build without memory statistics reports it and does not enforce it."""
    con.execute(f"PRAGMA hard_heap_limit={HEAP_LIMIT}")
    row = con.execute("PRAGMA hard_heap_limit").fetchone()
    options = {str(option[0]) for option in con.execute("PRAGMA compile_options")}
    if not row or not 0 < row[0] <= HEAP_LIMIT or "DEFAULT_MEMSTATUS=0" in options:
        raise Unread("limit", NO_HEAP_NOTE)


def read(path, seconds, clock):
    """(rows of sqlite_master in sorted order, the limitation that says rows were left or None), or Unread. Rows can
    share pages in a crafted file, so their total size is not bounded by the file's and is counted here."""
    calls, started = [0], clock()

    def late():
        return clock() - started > seconds

    def progress():
        calls[0] += 1
        return 1 if calls[0] > PROGRESS_CALLS or late() else 0

    con = None
    try:
        con = sqlite3.connect(uri(path), uri=True)
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        if hasattr(con, "setlimit"):    # Python 3.11; before any query: the schema is parsed by the first one
            con.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, SQL_MAX)
        limit_memory(con)
        con.set_progress_handler(progress, PROGRESS_STEP)
        con.execute("PRAGMA query_only=1")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA cell_size_check=ON")
        con.set_authorizer(authorizer)
        rows, size, left = [], 0, None
        for row in con.execute(SCHEMA_QUERY):
            size += sum(len(value) for value in row if isinstance(value, str))
            if len(rows) >= OBJECTS_MAX or size > SCHEMA_BYTES:
                left = OBJECTS_NOTE if len(rows) >= OBJECTS_MAX else SCHEMA_NOTE
                break
            if row[3] == 0:
                raise Unread("limit", LONG_SQL_NOTE)
            rows.append(row)
        rows.sort(key=lambda row: tuple(value if isinstance(value, str) else "" for value in row))
        return rows, left
    except (sqlite3.Error, sqlite3.Warning, ValueError, OverflowError, UnicodeError, MemoryError, OSError) as e:
        if late():
            raise Unread("limit", SLOW_NOTE) from None
        if calls[0] > PROGRESS_CALLS:
            raise Unread("limit") from None
        if isinstance(e, MemoryError) or "out of memory" in str(e):
            raise Unread("limit", MEMORY_NOTE) from None
        if "too big" in str(e):
            raise Unread("limit", LONG_SQL_NOTE) from None
        # the message is not kept: it may name the file
        cannot_open = isinstance(e, OSError) or "unable to open" in str(e)
        raise Unread("error" if cannot_open else "malformed") from None
    finally:
        if con is not None:
            con.close()


def serve(path, seconds, clock=time.monotonic):
    """The answer for one database, as JSON bytes."""
    try:
        rows, left = read(path, seconds, clock)
        answer = {"rows": rows, "left": left}
    except Unread as e:
        answer = {"skip": e.reason, "note": e.note}
    except MemoryError:
        answer = {"skip": "limit", "note": MEMORY_NOTE}
    return json.dumps(answer, ensure_ascii=False).encode("utf-8")


def orphaned():
    """End this process when its standard input closes: the study's process closes it only after this one is gone, so
    that process has ended."""
    try:
        while os.read(0, 1 << 16):
            pass
    except OSError:
        pass
    os._exit(2)


def main(seconds):
    """The database's path on standard input, up to a NUL; the answer on standard output. This process also ends by
    itself, when the study's process is gone or a little after the time it was given, also while SQLite is inside one
    statement."""
    given = bytearray()
    while b"\0" not in given:
        chunk = os.read(0, 1 << 16)
        if not chunk:
            os._exit(2)
        given += chunk
    late = threading.Timer(seconds + CHILD_GRACE, os._exit, (CHILD_LATE,))
    late.daemon = True
    late.start()
    threading.Thread(target=orphaned, daemon=True).start()
    try:
        sys.stdout.buffer.write(serve(os.fsdecode(bytes(given[:given.index(0)])), seconds))
        sys.stdout.buffer.flush()
    except BaseException:
        os._exit(1)
    os._exit(0)     # not the normal way out: a thread is still reading standard input


'''
_CHILD = _HELPER + "main(float(sys.argv[1]))\n"


def _exchange(child, payload, out):
    """Give the child its path and collect what it writes, at most one byte over OUTPUT_MAX. In a thread of its own:
    that is how the read has a time limit on every system."""
    with contextlib.suppress(OSError):      # the child may be gone already
        child.stdin.write(payload)
        child.stdin.flush()     # and left open: the child ends when it closes
    with contextlib.suppress(OSError, ValueError, MemoryError):
        while len(out) <= OUTPUT_MAX:
            chunk = child.stdout.read1(min(1 << 16, OUTPUT_MAX + 1 - len(out)))
            if not chunk:
                break
            out += chunk


def _answer(data):
    """("rows", rows, left) or ("skip", reason, note) from what the child wrote; ValueError for any other shape."""
    answer = json.loads(data)
    if type(answer) is dict and answer.keys() == {"skip", "note"}:
        reason, note = answer["skip"], answer["note"]
        if reason in ("limit", "malformed", "error") and (note is None or type(note) is str):
            return "skip", reason, note
    elif type(answer) is dict and answer.keys() == {"rows", "left"}:
        rows, left = answer["rows"], answer["left"]
        if type(rows) is list and len(rows) <= OBJECTS_MAX and left in (None, OBJECTS_NOTE, SCHEMA_NOTE) \
                and all(type(row) is list and len(row) == 4 and all(v is None or type(v) is str for v in row)
                        for row in rows):
            return "rows", [tuple(row) for row in rows], left
    raise ValueError("not an answer of the child")


def _result(data):
    """What _schema returns or raises for the bytes the child wrote."""
    try:
        kind, first, second = _answer(data)
    except (ValueError, RecursionError, MemoryError):
        raise safety.Skip("error") from None
    if kind == "rows":
        return first, second
    if second == SLOW_NOTE:     # the child saw the time run out first
        raise safety.Stop("time-limit")
    raise safety.Skip(first, second)


def _schema(path, budget):
    """(rows of sqlite_master in sorted order, the limitation that says rows were left or None): Skip('malformed'),
    ('limit') or ('error'); Stop for the time limit. Always from another process: SQLite calls no progress handler while
    it parses one statement, so only a process that can be killed holds the time limit. That process is killed when the
    study's time runs out. It starts nothing itself, so killing it is enough: no other program is run, and none by a
    bare name, which Windows would look for in the current folder first. The interpreter by its full path, no shell,
    next to no environment, the folder of Python's own library as its working folder, and nothing of the target on the
    command line: the path goes on standard input. -I: no folder of the script, the user or the environment to import
    from. -S: no .pth file and no sitecustomize, which a virtual environment inside the project would bring."""
    budget.check_time()
    left = min(max(budget.limits["timeLimit"] - (budget.clock() - budget.started), 0.001), 86_400)
    environment = {name: os.environ[name] for name in CHILD_ENVIRONMENT if name in os.environ}
    try:
        if not sys.executable or not os.path.isabs(sys.executable):
            raise OSError("no interpreter")
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", "-c", _CHILD, repr(left)],
            cwd=os.path.dirname(os.path.abspath(os.__file__)), env=environment, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, ValueError):
        raise safety.Skip("limit", NO_CHILD_NOTE) from None
    out, began = bytearray(), time.monotonic()
    payload = os.fsencode(os.path.abspath(path)) + b"\0"
    reader = threading.Thread(target=_exchange, args=(child, payload, out), daemon=True)
    try:
        reader.start()
        reader.join(left)
        if not reader.is_alive():
            if len(out) > OUTPUT_MAX:
                raise safety.Skip("limit", OUTPUT_NOTE)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(max(left - (time.monotonic() - began), 0.001))
        if reader.is_alive() or child.poll() is None:
            # what was left of the study's time is gone. The study clock is not asked: on Windows before Python 3.13
            # it moves in steps of 16 ms and can still say no
            raise safety.Stop("time-limit")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        if reader.ident is not None:
            reader.join(5)      # the pipe ends with the child
        if not reader.is_alive():
            for pipe in (child.stdin, child.stdout):
                with contextlib.suppress(OSError):
                    pipe.close()
    if child.returncode == CHILD_LATE:
        raise safety.Stop("time-limit")
    if child.returncode:
        raise safety.Skip("error")
    return _result(out)


def _sqlite(target, em, rel, head, reading):
    size = target.size if rel == "." else target.size_of(rel)
    if size > em.budget.limits["hashBytes"]:
        raise safety.Skip("too-large")
    path = target.path if rel == "." else target.path / rel
    rows, left = _schema(path, em.budget)
    if rel == ".":
        digest = target.digest
    else:
        try:    # SQLite opens the file by path, not through the engine's reader, which counts hard links
            em.budget.hardlinks += os.stat(path).st_nlink > 1
            digest = core.proof_digest(path)
        except OSError:
            raise safety.Skip("error") from None
    f = _File(em, rel, digest)
    reading.append(f)       # so that run() keeps what was read when the study stops
    if head[18:19] == b"\x02" or head[19:20] == b"\x02":
        f.partial(WAL_NOTE, cap=True)
    if any("\ufffd" in value for row in rows for value in row if value):
        f.partial(safety.UTF8_NOTE)
    if left:
        f.partial(left, cap=True)
    for kind, name, table, sql in rows:
        em.budget.check_time()
        if kind not in ("table", "index", "trigger", "view"):
            f.partial(UNREAD_OBJECT_NOTE)
            continue
        if not name or not name.strip():
            f.partial(BAD_NAME_NOTE, cap=True)
            continue
        if name.lower().startswith("sqlite_"):
            continue
        secrets = _Secrets(sql) if sql else None

        def hidden(text, start=None, end=None):
            # a name of sqlite_master has no offset: it is looked for in its statement, when that holds a secret
            inside = False
            if start is None and secrets is not None and secrets.spans:
                start, end = _position(sql, text) or (None, None)
                inside = start is None and len(text) >= NAME_PIECE \
                    and any(text.lower() in sql[a:b].lower() for a, b in secrets.spans)
            if inside or (start is not None and secrets.overlaps(start, end)):
                f.partial(SECRET_NAME_NOTE, cap=True)
                return True
            return f.holds_secret(text)

        if hidden(name):
            continue
        if kind == "view":
            f.emit("data.view", name, f"The database has the view {name}.", {})
        elif kind != "table":
            if table is None:
                f.partial(UNREAD_OBJECT_NOTE)
            elif not hidden(table):
                f.emit("data." + kind, name, f"The database has the {kind} {name} on the table {table}.",
                       {"table": table})
        else:
            columns, extra = [], []
            if sql is None:
                extra = [NO_SQL_NOTE]
            elif [t[1].upper() for _, t in zip(range(2), _tokens(sql, _SQL))] == ["CREATE", "VIRTUAL"]:
                extra = [VIRTUAL_NOTE]
            else:
                columns, complete = _columns(sql, hidden)
                if not complete:
                    extra = [NO_SQL_NOTE]
            f.emit("data.table", name, f"The database has the table {name}.", {"columns": columns}, extra=extra)
    reason = f.flush()      # the records first, then the size (6.8)
    reading.clear()
    em.budget.bytes(size)
    em.budget.scanned()
    if reason:
        raise safety.Skip(reason)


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

    def __init__(self, source, budget, hidden):
        self.source, self.budget, self.hidden = source, budget, hidden
        self._children, self._deeper, self._segments = {}, {}, {}
        self.left_out = False   # a key that is empty or not text

    def segment(self, key):
        """The path segment of a key, or None for a key that may not be stored."""
        if key not in self._segments:
            self._segments[key] = None if self.hidden(key) else _short(key)
        return self._segments[key]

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
                seen = set()    # equal keys with one value give the same paths: once is enough
                for key, child in self.source.items(node):
                    self.budget.check_time()
                    if not isinstance(key, str) or not key or not self.source.kind(child):
                        self.left_out = True
                        continue
                    segment = self.segment(key)
                    if segment is not None and (segment, self.source.ident(child)) not in seen:
                        seen.add((segment, self.source.ident(child)))
                        out.append((segment, False, child))
                out.sort(key=lambda c: c[0])
            self._children[ident] = out
        return out

    def deeper(self, node, depth):
        """Whether anything under node lies deeper than `depth` segments, looked at once per node."""
        key = (self.source.ident(node), depth)
        out = self._deeper.get(key)
        if out is None:
            out = False
            for _, _, child in self.children(node):
                self.budget.check_time()
                below = self.deeper(child, depth - 1) if depth > 1 else bool(self.children(child))
                out = out or below
            self._deeper[key] = out
        return out

    def first_paths(self, root, most):
        """([(path, type)], whether the walk was cut): the first `most` distinct paths in sorted order, or those found
        in PLIST_STEPS steps. A child's path starts with its parent's, so
        taking the smallest pending path, then adding its next sibling and its first child, gives sorted order."""
        heap, out, seen, seq, steps = [], [], set(), 0, 0
        expanded = set()    # (path, node): equal keys give one path many times, and its node is opened once

        def push(prefix, items, i, depth):
            nonlocal seq
            if i < len(items):
                segment, element, _ = items[i]
                path = prefix + (segment if element or not prefix else "." + segment)
                seq += 1
                heapq.heappush(heap, (path, seq, prefix, items, i, depth))

        push("", self.children(root), 0, 1)
        while heap and len(out) < most and steps < PLIST_STEPS:
            steps += 1
            self.budget.check_time()
            path, _, prefix, items, i, depth = heapq.heappop(heap)
            child = items[i][2]
            push(prefix, items, i + 1, depth)
            if depth < PLIST_DEPTH:
                opened = (path, self.source.ident(child))
                if opened not in expanded:
                    expanded.add(opened)
                    push(path, self.children(child), 0, depth + 1)
            if path not in seen:
                seen.add(path)
                out.append((path, self.source.kind(child)))
        return out, bool(heap) and len(out) < most


def _plist_records(f, source, root):
    paths = _KeyPaths(source, f.em.budget, f.holds_secret)
    deeper = paths.deeper(root, PLIST_DEPTH)
    found, cut = paths.first_paths(root, PLIST_COUNT)   # distinct paths: equal keys name one path once
    if cut and len(found) <= PLIST_PATHS:   # how many are not recorded cannot be said
        f.partial(STEPS_NOTE, cap=True)
        if len(found) < PLIST_PATHS:
            f.skipped_as = "limit"
    if deeper:
        f.partial(safety.deeper_note(PLIST_DEPTH), cap=True)
    if len(found) > PLIST_PATHS:
        least = "at least " if cut or len(found) == PLIST_COUNT else ""
        f.partial(f"more than {PLIST_PATHS} plist key paths; {least}{len(found) - PLIST_PATHS} not recorded", cap=True)
    if paths.left_out:
        f.partial(NOT_TEXT_NOTE)
    for path, kind in found[:PLIST_PATHS]:
        f.emit("data.plist-key", path, f"The property list has the key {path}.", {"type": kind})


def _binary_plist(target, em, rel, data):
    f = _File(em, rel, target.digest_of(rel, data))
    source = _Binary(data)      # its ValueError and IndexError are damage: run() turns them into a skip
    _plist_records(f, source, source.top)
    return f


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


def _section(f, holder, name):
    """A mapping of an API description: {} when absent; said when it is something else."""
    value = holder.get(name)
    if value is not None and not isinstance(value, dict):
        f.partial(BAD_SECTION_NOTE)
    return _obj(value)


def _openapi(f, doc):
    for path, item in _section(f, doc, "paths").items():
        f.em.budget.check_time()
        if path.startswith("x-"):
            continue
        if not isinstance(item, dict):
            f.partial(BAD_SECTION_NOTE)
            continue
        templated = None
        for method in METHODS:
            if method not in item:
                continue
            operation = item[method]
            if not isinstance(operation, dict):
                f.partial(BAD_SECTION_NOTE)
                continue
            if templated is None:
                if f.holds_secret(path):
                    break
                templated = _operation_path(path)
            key = f"{method.upper()} {templated}"
            oid, tags = operation.get("operationId"), operation.get("tags")
            oid = oid if isinstance(oid, str) and not f.holds_secret(oid) else None
            tags = [t for t in tags if isinstance(t, str) and not f.holds_secret(t)] if isinstance(tags, list) else []
            f.emit("data.endpoint", key, f"The API description declares {key}.", {"operationId": oid, "tags": tags})
    components = _section(f, doc, "components") if "openapi" in doc else {}
    swagger = doc if "swagger" in doc else {}
    for holder, key in ((components, "schemas"), (swagger, "definitions")):
        for name in _section(f, holder, key):
            if not f.holds_secret(name):
                f.emit("data.schema-type", name, f"The API description defines the schema {name}.",
                       {"kind": "schema"})
    for holder, key in ((components, "securitySchemes"), (swagger, "securityDefinitions")):
        for name, scheme in _section(f, holder, key).items():
            if f.holds_secret(name):
                continue
            kind = _obj(scheme).get("type")
            f.emit("data.security", name, f"The API description defines the security scheme {name}.",
                   {"type": kind if isinstance(kind, str) and not f.holds_secret(kind) else ""},
                   extra=() if isinstance(kind, str) else ("the scheme has no type",))


def _introspection(f, schema):
    types = schema.get("types") if isinstance(schema, dict) else None
    if not isinstance(types, list):
        raise safety.Skip("malformed")
    for entry in types:
        f.em.budget.check_time()
        entry = _obj(entry)
        name, kind = entry.get("name"), entry.get("kind")
        kind = INTROSPECTION_KINDS.get(kind) if isinstance(kind, str) else None
        if not isinstance(name, str) or not name or kind is None:
            f.partial("GraphQL types without a name and a known kind were not read")
            continue
        if name.startswith("__") or (kind == "scalar" and name in BUILT_IN) or f.holds_secret(name):
            continue
        f.emit("data.schema-type", name, f"The GraphQL schema declares {name}.", {"kind": kind})
        operation = ROOT_TYPES.get(name)
        fields = entry.get("fields")
        if operation is None or not isinstance(fields, list):
            continue
        for field in fields:
            field = _obj(field).get("name")
            if isinstance(field, str) and field and not f.holds_secret(field):
                f.emit("data.endpoint", f"{operation} {field}", f"The GraphQL schema offers the {operation} {field}.",
                       {})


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
    path, in_paths, offset = None, False, 0
    for number, line in enumerate(lines, 1):
        if not number % 1000:
            f.em.budget.check_time()
        start, offset = offset, offset + len(line) + 1
        line = line.rstrip("\r")
        body = line.lstrip(" ")
        indent = len(line) - len(body)
        if not body.strip() or body.startswith("#"):
            continue
        if not indent:      # a top-level key: endpoints are read only under `paths:`
            key, colon, rest = body.partition(":")
            rest = rest.strip()
            in_paths = bool(colon) and key in ("paths", '"paths"', "'paths'") and (not rest or rest.startswith("#"))
            path = None
        elif indent <= 2:
            stripped = body.rstrip()
            is_path = in_paths and indent == 2 and stripped.startswith("/") and stripped.endswith(":") \
                and len(stripped.split()) == 1
            path = stripped[:-1] if is_path else None
            if path is not None and f.holds_secret(path, start + 2, start + 2 + len(path)):
                path = None
        elif indent == 4 and path is not None:
            method, colon, _ = body.partition(":")
            if colon and method in METHODS:
                key = f"{method.upper()} {_operation_path(path)}"
                f.emit("data.endpoint", key, f"The API description declares {key}.",
                       {"operationId": None, "tags": []}, line=number)


# ------------------------------------------------------------------------------------------------ GraphQL SDL

def _graphql(f, text):
    types, fields = [], []      # (kind, name, line, start, end), (operation, name, line, start, end)
    braces = parens = 0
    keyword = owner = pending = None
    previous = ""                   # the token before this one; a word taken as a name is not remembered
    before = ""
    open_end = False
    for n, (kind, word, start, end, line) in enumerate(_tokens(text, _GRAPHQL)):
        if not n % 4096:
            f.em.budget.check_time()
        if kind == "open":
            open_end = True
            break
        if pending is not None:     # a name in a root type's block is a field when '(' or ':' follows it
            if kind == "p" and word in "(:":
                fields.append(pending)
            pending = None
        taken = False
        if kind == "p" and word == "{":
            braces += 1
        elif kind == "p" and word == "}":
            braces = max(0, braces - 1)
            if not braces:
                owner = None
        elif kind == "p" and word in "()":
            parens = parens + 1 if word == "(" else max(0, parens - 1)
        elif kind == "w" and not braces and not parens:
            # after '=', '|', '&' and `implements` a word is a type's name, whatever it spells
            named = previous in ("@", "=", "|", "&", "implements")
            if keyword is not None:
                owner = ROOT_TYPES.get(word) if keyword[0] == "type" else None
                if not keyword[1]:
                    types.append((keyword[0], word, keyword[2], start, end))
                keyword, taken = None, True
            elif named:
                taken = True
            elif word in SDL_KINDS:
                keyword = (word, before == "extend", line)
            elif word in ("schema", "directive"):
                owner = None    # a root type declared without a block owns no later block
        elif kind == "w" and braces == 1 and not parens and owner is not None and previous != "@":
            pending = (owner, word, line, start, end)
        previous = "" if taken else word
        before = word
    if open_end or braces or parens:
        f.partial(UNCLOSED_NOTE)
    for kind, name, line, start, end in types:
        if not name.startswith("__") and not f.holds_secret(name, start, end):
            f.emit("data.schema-type", name, f"The GraphQL schema declares {name}.", {"kind": kind}, line=line)
    for operation, name, line, start, end in fields:
        if not f.holds_secret(name, start, end):
            f.emit("data.endpoint", f"{operation} {name}", f"The GraphQL schema offers the {operation} {name}.", {},
                   line=line)


# ------------------------------------------------------------------------------------------------ proto

def _rpc(window):
    """(name, request, response) tokens of `rpc M ( [stream] A ) returns ( [stream] B )`, or None."""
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
            types.append(window[i])
            i += 2
            if len(types) == 1:
                if words[i] != "returns":
                    return None
                i += 1
    except IndexError:
        return None
    return (window[1], types[0], types[1]) if name and window[1][0] == "w" else None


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
            if rpc is None:
                f.partial(BAD_RPC_NOTE)
            elif inside[1] is not None and not any(f.holds_secret(t[1], t[2], t[3]) for t in rpc):
                name, request, response = rpc
                key = f"{inside[1]}.{_short(name[1])}"
                found.append(("data.rpc", key, f"The proto file declares the rpc {key}.",
                              {"request": request[1], "response": response[1]}, window[0][4]))
        if word == "{":
            block = ("other", "")
            if len(tail) == 2 and tail[0][1] in ("message", "enum", "service") and tail[1][0] == "w" \
                    and inside[0] in ("file", "message"):
                what, token_ = tail[0][1], tail[1]
                name = _short(token_[1])
                if inside[1] is None or f.holds_secret(token_[1], token_[2], token_[3]):
                    name = None     # nothing under a name that may not be stored is named after it
                elif inside[1] and what != "service":
                    name = f"{inside[1]}.{name}"[:SEGMENT_MAX]
                block = (what, name)
                if name is not None and what != "service" and len(stack) < NESTING_MAX:
                    found.append(("data.schema-type", name, f"The proto file declares the {what} {name}.",
                                  {"kind": what}, tail[0][4]))
            if len(stack) >= NESTING_MAX:
                too_deep, block = True, ("other", "")
            stack.append(block)
        elif word == "}" and stack:
            stack.pop()
        window, tail = [], []
    if too_deep:
        f.partial(safety.deeper_note(NESTING_MAX), cap=True)
    if open_end or stack:
        f.partial(UNCLOSED_NOTE)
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


def _read(target, em, rel, reading):
    """Read one file. Its _File is put in `reading`, and run() flushes it."""
    head = target.head(rel, HEAD)
    kind = _sniff(head) or _by_extension(target.name if rel == "." else rel)
    if kind is None:
        raise safety.Skip("unsupported")
    if kind == "sqlite":
        return _sqlite(target, em, rel, head, reading)
    data = target.read(rel, em.budget.limits["textBytes"])
    if kind == "bplist":
        reading.append(_binary_plist(target, em, rel, data))
        return
    text, replaced = safety.decode_text(data)
    em.text(rel, text)
    f = _File(em, rel, target.digest_of(rel, data), text)
    if replaced:
        f.partial(safety.UTF8_NOTE)
    _, names = safety.scrub(text)
    for name in sorted(set(names)):      # the engine scrubs the key and the claim, path included
        f.emit("secret.embedded", f"{name}@{rel}", f"A credential-like string ({name}) is embedded in {rel}.",
               {"count": names.count(name)})
    f.secret_records = len(f.records)
    reading.append(f)
    _TEXT[kind](f, text)


def run(target, em, opts):
    """Read every selected file of the target in sorted order. A file that cannot be read or parsed is a skip; one
    note per reason says how many (never which: a note holds no name)."""
    skipped = {}
    rels = target.files() if target.kind == "folder" else ["."]
    try:
        for rel in rels:
            em.budget.check_time()
            reading = []
            try:
                _read(target, em, rel, reading)
                reason = reading[0].flush() if reading else None
                if reason is None:
                    continue
                note = None
            except safety.Stop:
                if reading:     # what the file gave before the study stopped is stored, and says so
                    reading[0].partial(STOPPED_NOTE, cap=True)
                    reading[0].flush(stopped=True)
                raise
            except safety.Skip as e:
                reason, note = e.reason, e.note
            except safety.PARSE_ERRORS as e:    # a parser error nothing above expected costs this file, not the rest
                reason, note = "depth" if isinstance(e, RecursionError) else "malformed", None
            if reading:
                reading[0].flush_secrets()
            em.skip(rel, reason, note)
            counted = "error" if reason == safety.MISSING else reason  # em.skip writes the note of a gone file
            skipped[counted] = skipped.get(counted, 0) + 1
    finally:
        for reason, count in sorted(skipped.items()):
            em.note(f"the data lane did not read {count} file(s): {reason}")
