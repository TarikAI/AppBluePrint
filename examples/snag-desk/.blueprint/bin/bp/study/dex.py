"""study.dex: a reader for the string and type tables of a dex file (contract 6.7). No code is decoded.

strings(b) -> [str] and types(b) -> [str] give the tables in the order of the file. Reader(b, budget) is what the lane
uses: it looks at the first bytes of each entry and decodes only those with a wanted prefix, so a 64 MiB dex costs its
tables, not a copy of its text.

Every offset is checked. The strings of a sound dex do not overlap, so together they are never longer than the file; a
file whose ids point into one long run is damaged (ValueError) as soon as they are.

Imports the standard library only (contract 1.2).
"""
import struct

IDS_MAX = 300_000           # string ids, and type ids, read from one dex
TEXT_NOTE = "characters that are not plain UTF-8 (such as emoji) replaced"
_HEADER = 0x70


def _need(ok, why):
    if not ok:
        raise ValueError(why)


class Reader:
    """One dex file. limitations: what was not read, known once the tables were walked."""

    def __init__(self, b, budget=None):
        _need(len(b) >= _HEADER and b[:4] == b"dex\n" and b[4:7].isdigit() and b[7] == 0, "not a dex file")
        self.b, self.budget = b, budget
        self.end, _, endian = struct.unpack_from("<III", b, 0x20)
        _need(_HEADER <= self.end <= len(b) and endian == 0x12345678, "a header that does not fit the file")
        n_strings, strings_at, n_types, types_at = struct.unpack_from("<IIII", b, 0x38)
        self.limitations = []
        self.string_count, self.offsets = self._table(n_strings, strings_at, "string")
        _, self.type_ids = self._table(n_types, types_at, "type")
        self.strings_at = strings_at
        self.room = self.end        # what the strings not decoded yet can take up together
        self.found = {}             # offset -> text
        self.longer = 0             # wanted strings left out for their length
        if self.end < len(b):
            self.limitations.append("data after the first dex of this file was not read")

    def _table(self, count, at, what):
        """(the count the file gives, the first IDS_MAX numbers of the table)."""
        _need(not count or (at >= _HEADER and at + 4 * count <= self.end), f"the {what} ids run past the file")
        kept = min(count, IDS_MAX)
        if kept < count:
            self.limitations.append(f"more than {IDS_MAX} {what} ids; the rest was not read")
        return count, struct.unpack_from(f"<{kept}I", self.b, at) if kept else ()

    def _start(self, offset):
        """Where the bytes of the string item at offset begin: after its length, a ULEB128 of at most 5 bytes."""
        _need(_HEADER <= offset < self.end, "a string lies outside the file")
        for at in range(offset, min(offset + 5, self.end)):
            if not self.b[at] & 0x80:
                return at + 1
        raise ValueError("a string length does not end")

    def _text(self, offset, start, most=None):
        """The string whose bytes begin at start; None when it is longer than `most` bytes."""
        if offset in self.found:
            return self.found[offset]
        stop = self.end if most is None else min(self.end, start + most + 1)
        close = self.b.find(b"\0", start, stop)
        if close < 0:
            _need(stop < self.end, "a string does not end")
            text = None
            self.longer += 1
        else:
            self.room -= close + 1 - offset
            _need(self.room >= 0, "the strings overlap")
            raw = self.b[start:close]
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("utf-8", "replace")
                if TEXT_NOTE not in self.limitations:
                    self.limitations.append(TEXT_NOTE)
        self.found[offset] = text
        return text

    def _tick(self, i):
        if self.budget is not None and not i % 1024:
            self.budget.check_time()

    def strings(self, prefixes=None, most=None):
        """The strings in the order of the file. With prefixes (a tuple of bytes): those that start with one of them,
        each place in the file once, and none longer than `most` bytes."""
        for i, offset in enumerate(self.offsets):
            self._tick(i)
            start = self._start(offset)
            if prefixes is not None and (offset in self.found or not self.b.startswith(prefixes, start)):
                continue
            text = self._text(offset, start, most)
            if text is not None:
                yield text

    def types(self, prefixes=None, most=None):
        """The type descriptors in the order of the file; with prefixes, those of a class (or of an array of it) whose
        descriptor starts with one of them, given without the array brackets."""
        done = set()
        for i, index in enumerate(self.type_ids):
            self._tick(i)
            _need(index < self.string_count, "a type names a string that is not there")
            offset = struct.unpack_from("<I", self.b, self.strings_at + 4 * index)[0]
            start = self._start(offset)
            if prefixes is not None:
                if offset in done:
                    continue
                done.add(offset)
                head = self.b[start:start + 256]
                if not self.b.startswith(prefixes, start + len(head) - len(head.lstrip(b"["))):
                    continue
            text = self._text(offset, start, most)
            if text is not None:
                yield text if prefixes is None else text.lstrip("[")


def strings(b):
    """The first 300,000 strings of a dex file."""
    return list(Reader(b).strings())


def types(b):
    """The type descriptors of a dex file ("Lcom/acme/Foo;"), at most 300,000."""
    return list(Reader(b).types())
