"""study.asar: a reader for Electron's asar archives (contract 6.6), and the freshness resolver of 5.6.

Layout: four little-endian uint32 (4, headerSize, headerPayloadSize, jsonLength), the header JSON at byte 16, the file
data from byte 8 + headerSize. The JSON is {"files": {name: entry}}; an entry is a folder {"files": {...}}, a file
{"size": n, "offset": "<decimal>"} (or "unpacked": true, its bytes then lie beside the archive) or a link {"link": x}.

An archive is read in memory and never extracted. Nothing in the header is trusted: every offset and size is checked
against the bytes there are, a link is never followed, and what a small header can make this module build (entries,
name lengths, JSON values) is bounded. A damaged archive raises ValueError (one of safety.PARSE_ERRORS), one past a
limit safety.Skip.

Public: read_header(), iter_files(), read_file(), resolve(). Imports study.safety only (contract 1.2).
"""
import json
import re
import struct
from collections import deque

from bp.study import safety

DEPTH = 64          # folders below each other (6.2 rule 3)
NAME_MAX = 255      # characters of one name: no file system stores a longer one
PATH_MAX = 1024     # characters of one member path
JSON_VALUES = 2_000_000  # braces, brackets and commas of the header JSON: bounds the memory json.loads can take

NO_BYTES = "an unpacked file's bytes are not in the archive"
TOO_MANY = "archive entries past the {}-entry limit were not read"
TOO_LONG = f"a member path is longer than {PATH_MAX} characters"
BANG = "a folder name that ends in '!' cannot be told from an archive step in a stored path"

_BAD_CHAR = re.compile("[\x00-\x1f\x7f\x85\u2028\u2029\ud800-\udfff/\\\\]")  # a separator, a control mark, half a pair
_DRIVE = re.compile(r"[A-Za-z]:")


def _bytes(source):
    """The archive's bytes: given, or read from a path by the rules of every read (no link, 512 MiB at most)."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        return source
    budget = safety.Budget()
    return safety.read_file(source, budget.limits["totalBytes"], budget)


def _number(text):
    return int(text) if len(text) <= 20 else -1  # a longer one is no size, and slow to convert on Python 3.10


def _fraction(text):
    return 0.0  # no field that is read is one; a long one is slow to convert


def _bounds(data):
    """(the end of the header JSON, the start of the file data); ValueError when they do not fit the bytes."""
    if len(data) < 16:
        raise ValueError("shorter than an asar header")
    first, header, _, length = struct.unpack_from("<4I", data)
    end, start = 16 + length, 8 + header
    if first != 4 or not end <= start <= len(data):
        raise ValueError("the asar header does not fit the file")
    if length > safety.LIMITS["asarHeader"]:
        raise safety.Skip("too-large", "an asar header over the size limit was not read")
    return end, start


def read_header(path_or_bytes):
    """(tree, data_start): the parsed header JSON, whose "files" is an object, and where the file data begins.
    ValueError for a damaged archive (RecursionError when it is nested too deep to parse), Skip past a limit."""
    data = _bytes(path_or_bytes)
    end, start = _bounds(data)
    raw = bytes(data[16:end])
    if raw.count(b"{") + raw.count(b"[") + raw.count(b",") > JSON_VALUES:
        raise safety.Skip("limit", "an asar header with too many values was not read")
    tree = json.loads(raw.decode("utf-8"), parse_int=_number, parse_float=_fraction)
    if not isinstance(tree, dict) or not isinstance(tree.get("files"), dict):
        raise ValueError("the asar header has no files object")
    return tree, start


def _unsafe(name):
    """Why a name is no safe name of one file or folder, or None. '..' alone climbs; '[...slug].js' is a name."""
    if name in ("", ".", ".."):
        return "a member name is empty or climbs out of the archive"
    if _BAD_CHAR.search(name):
        return "a member name holds a separator or a control character"
    if _DRIVE.match(name):
        return "a member name starts with a drive letter"
    return None


def _place(entry, start, total):
    """(size, offset in the archive or None, unpacked) of a file entry; ValueError when it does not fit the archive."""
    size, offset, unpacked = entry.get("size"), entry.get("offset"), entry.get("unpacked", False)
    if type(size) is not int or size < 0 or not isinstance(unpacked, bool):
        raise ValueError("a file entry without a usable size")
    if unpacked:
        return size, None, True
    if not isinstance(offset, str) or not 0 < len(offset) <= 20 or not (offset.isascii() and offset.isdigit()):
        raise ValueError("a file entry without a decimal offset")
    at = start + int(offset)
    if at + size > total:
        raise ValueError("a file entry that ends past the archive")
    return size, at, False


def iter_files(path_or_bytes, budget, skip=None):
    """(relpath, size, offset, unpacked) of every readable file of the archive, the files of a folder before those of
    its subfolders, sorted by name, so the app's own files come before its dependencies when a limit cuts the list.
    offset counts from the first byte of the archive and is None for an unpacked file. skip(relpath, reason, note) is
    told of every entry that is not a readable file: links (symlink), unsafe names (unsafe-path), entries that do not
    fit (malformed), folders below DEPTH (depth), and once when the entry limit is passed (limit)."""
    data = _bytes(path_or_bytes)
    budget.check_time()
    tree, start = read_header(data)
    total = len(data)
    report = skip or (lambda relpath, reason, note=None: None)
    limit = budget.limits["archiveEntries"]
    seen = 0
    todo = deque([("", tree["files"], 1)])
    while todo:
        prefix, files, depth = todo.popleft()
        budget.check_time()
        for name in sorted(files):
            if seen >= limit:
                report(".", "limit", TOO_MANY.format(limit))
                return
            seen += 1
            if not seen % 256:
                budget.check_time()
            why = _unsafe(name)
            if why:
                report(".", "unsafe-path", why)
                continue
            if len(name) > NAME_MAX or len(prefix) + len(name) > PATH_MAX:
                report(".", "limit", TOO_LONG)
                continue
            path, entry = prefix + name, files[name]
            if not isinstance(entry, dict):
                report(path, "malformed", "an archive entry is not an object")
            elif "link" in entry:
                report(path, "symlink", None)
            elif "files" in entry:
                if not isinstance(entry["files"], dict):
                    report(path, "malformed", "an archive folder without a files object")
                elif name.endswith("!"):
                    report(path, "unsupported", BANG)
                elif depth >= DEPTH:
                    report(path, "depth", safety.deeper_note(DEPTH))
                else:
                    todo.append((path + "/", entry["files"], depth + 1))
            else:
                try:
                    size, offset, unpacked = _place(entry, start, total)
                except ValueError as e:
                    report(path, "malformed", str(e))
                    continue
                yield path, size, offset, unpacked


def read_file(path_or_bytes, entry, cap):
    """The bytes of one entry of iter_files(), at most cap (else Skip too-large). An unpacked one is Skip unsupported:
    its bytes are not here."""
    _, size, offset, unpacked = entry
    if unpacked:
        raise safety.Skip("unsupported", NO_BYTES)
    if size > cap:
        raise safety.Skip("too-large")
    data = _bytes(path_or_bytes)
    if offset < 0 or size < 0 or offset + size > len(data):
        raise ValueError("a file entry that ends past the archive")
    return bytes(data[offset:offset + size])


_LAST = [None, None]  # the header bytes read last, and what they parse to: resolve() is called once per member


def _header(data):
    end, start = _bounds(data)
    raw = bytes(data[:end])
    if raw != _LAST[0]:
        _LAST[:] = [None, None]
        _LAST[:] = [raw, read_header(data)[0]]
    return _LAST[1], start


def resolve(outer, inner_path, budget):
    """The bytes of the member inner_path of an archive given as bytes (the resolver of 5.6). Skip(MISSING) when it is
    not there; ValueError when the archive or the entry is damaged; another Skip when the name is now a folder, a link
    or an unpacked file, or when a limit is passed."""
    budget.check_time()
    tree, start = _header(outer)
    entry = tree
    for name in inner_path.split("/"):
        if _unsafe(name):
            raise safety.Skip("unsafe-path")
        files = entry.get("files")
        if "link" in entry:
            raise safety.Skip("symlink")
        if not isinstance(files, dict) or name not in files:
            raise safety.Skip(safety.MISSING)
        entry = files[name]
        if not isinstance(entry, dict):
            raise ValueError("an archive entry is not an object")
    if "link" in entry:
        raise safety.Skip("symlink")
    if "files" in entry:
        raise safety.Skip("unsupported", "the member is now a folder")
    return read_file(outer, (inner_path,) + _place(entry, start, len(outer)), budget.limits["memberBytes"])
