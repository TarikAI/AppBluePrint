"""study.aabproto: a reader for the AndroidManifest.xml of an Android App Bundle (aapt2 XmlNode in protobuf wire
format, contract 6.7).

fields(b) -> [(field, wire type, value)] is the wire format of one message: an int for a varint and for the 32-bit and
64-bit types, bytes for a length-delimited field. Groups are refused. parse_xml(b) -> [(depth, name, attrs)] in the
shape of axml.parse, every value a string. read(b, budget, names) also returns the limitations of what was read; names as
in axml.read.

A message is walked by offsets, never copied level by level, so the work is bounded by the size of the file. Damage is a
ValueError; elements nested deeper than DEPTH_MAX are not read and a limitation says so. An attribute or element with a
name longer than NAME_MAX is left out and counted, as in axml.

Imports the standard library and study.safety only (contract 1.2).
"""
from bp.study import safety

ANDROID = "http://schemas.android.com/apk/res/android"
MAGIC = b"\x0a"
DEPTH_MAX = 64              # reading rule 3 of 6.2: "any other walk 64"
FIELDS_MAX = 2_000_000      # wire-format fields visited in one manifest
ELEMENTS_MAX = 100_000
NAME_MAX = 2_048            # characters of the name or namespace of an attribute or element
LONG_NOTE = "{} attributes or elements were left out: their names are too long"

_VARINT, _FIXED64, _BYTES, _FIXED32 = 0, 1, 2, 5


def _varint(b, at, end):
    value = shift = 0
    while True:
        if at >= end or shift > 63:
            raise ValueError("a varint runs past its message")
        byte = b[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7


def _walk(b, at, end):
    """(field, wire type, value or start, end) of each field of the message b[at:end]; a length-delimited field is
    given as the range of its bytes."""
    while at < end:
        tag, at = _varint(b, at, end)
        field, wire = tag >> 3, tag & 7
        if not 0 < field < 1 << 29:
            raise ValueError("a field number is out of range")
        if wire == _VARINT:
            value, at = _varint(b, at, end)
            yield field, wire, value, at
            continue
        if wire == _BYTES:
            size, at = _varint(b, at, end)
        elif wire in (_FIXED64, _FIXED32):
            size = 8 if wire == _FIXED64 else 4
        else:
            raise ValueError("a group or an unknown wire type")
        if size > end - at:
            raise ValueError("a field runs past its message")
        yield field, wire, at, at + size
        at += size


def fields(b):
    """[(field, wire type, value)] of one message."""
    out = []
    for field, wire, start, end in _walk(b, 0, len(b)):
        if len(out) >= FIELDS_MAX:
            raise ValueError(f"more than {FIELDS_MAX} fields")
        if wire == _BYTES:
            value = bytes(b[start:end])
        elif wire == _VARINT:
            value = start
        else:
            value = int.from_bytes(b[start:end], "little")
        out.append((field, wire, value))
    return out


class _Reader:
    def __init__(self, b, budget, names):
        self.b, self.budget, self.names = b, budget, names
        self.out, self.visited, self.long = [], 0, 0
        self.replaced = self.deeper = self.cut = False

    def walk(self, start, end):
        for item in _walk(self.b, start, end):
            self.visited += 1
            if self.visited > FIELDS_MAX:
                self.cut = True
                return
            if self.budget is not None and not self.visited % 1024:
                self.budget.check_time()
            yield item

    def text(self, start, end):
        raw = self.b[start:end]
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            self.replaced = True
            return raw.decode("utf-8", "replace")

    def attribute(self, start, end):
        """(key, value) of an XmlAttribute, or None for one that is not kept; the compiled item is not needed, the value
        is written as text."""
        uri = name = value = ""
        number = 0
        for field, wire, a, z in self.walk(start, end):
            if wire == _BYTES and field == 1:
                uri = self.text(a, z)
            elif wire == _BYTES and field == 2:
                name = self.text(a, z)
            elif wire == _BYTES and field == 3:
                value = self.text(a, z)
            elif wire == _VARINT and field == 5:
                number = a
        name = name or f"@0x{number & 0xFFFFFFFF:08x}"
        if len(name) > NAME_MAX or len(uri) > NAME_MAX:
            self.long += 1
            return None
        if self.names is not None and (name not in self.names or uri not in ("", ANDROID)):
            return None
        return ("android:" + name if uri == ANDROID else f"{{{uri}}}{name}" if uri else name), value

    def node(self, start, end, depth):
        """One XmlNode: its element (field 1), if it is one; a text node gives nothing."""
        for field, wire, a, z in self.walk(start, end):
            if field == 1 and wire == _BYTES:
                self.element(a, z, depth)

    def element(self, start, end, depth):
        if depth >= DEPTH_MAX:
            self.deeper = True
            return
        if len(self.out) >= ELEMENTS_MAX:
            self.cut = True
            return
        name, attrs, children = "", {}, []
        at = len(self.out)
        self.out.append(None)       # its place: before its children
        for field, wire, a, z in self.walk(start, end):
            if wire != _BYTES:
                continue
            if field == 3:
                name = self.text(a, z)
            elif field == 4:
                kept = self.attribute(a, z)
                if kept:
                    attrs.setdefault(*kept)
            elif field == 5:
                children.append((a, z))
        if len(name) > NAME_MAX:    # it goes with all it holds
            self.long += 1
            self.out.pop()
            return
        self.out[at] = (depth, name, attrs)
        for a, z in children:
            if self.cut:
                return
            self.node(a, z, depth + 1)


def read(b, budget=None, names=None):
    """([(depth, name, attrs)], [limitations]) of a proto manifest; ValueError when it is damaged. names: the attributes
    to keep (None: all)."""
    r = _Reader(bytes(b), budget, names)
    r.node(0, len(b), 0)
    if not r.out:
        raise ValueError("no element")
    limitations = []
    if r.cut:
        limitations.append(f"more than {ELEMENTS_MAX} elements or {FIELDS_MAX} fields; the rest was not read")
    if r.deeper:
        limitations.append(safety.deeper_note(DEPTH_MAX))
    if r.long:
        limitations.append(LONG_NOTE.format(r.long))
    if r.replaced:
        limitations.append(safety.UTF8_NOTE)
    return r.out, limitations


def parse_xml(b):
    """The elements of a proto manifest as [(depth, name, attrs)], the shape of axml.parse (6.7)."""
    return read(b)[0]
