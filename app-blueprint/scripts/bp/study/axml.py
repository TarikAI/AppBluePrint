"""study.axml: a reader for the binary AndroidManifest.xml of an APK (AXML, contract 6.7).

Bytes in, a list out: nothing is run, opened or written. Every offset and count of the file is checked before it is
used, and the work is bounded by the size of the file: the chunks follow each other, an attribute record is at least 20
bytes long, and the strings of a pool may not overlap (many offsets into one long string would make a small file large).

parse(b) -> [(depth, name, attrs)]: the elements in document order, the root at depth 0. An attribute of the android
namespace is keyed "android:<name>", one without a namespace "<name>", any other "{<uri>}<name>". Values: a string, an
int, a bool, or for a reference "@0x7f0a0001". read(b, budget, names) also returns the limitations of what was read; with
names, only attributes of these names that are android's or have no namespace are kept, and no other key is built.

Many attributes may share one name or namespace of the pool, and a key is a copy of both: an attribute or element with a
name longer than NAME_MAX is left out before its key is built, and the keys of one manifest are together no longer than
KEY_TEXT_MAX. Both are counted in a limitation. An element that is left out goes with all it holds.

Damage: a chunk, a pool or an element that does not fit its file is a ValueError (the manifest is not read at all, 6.2
rule 2). An attribute whose name or value points nowhere is left out and counted in a limitation.

Imports the standard library only (contract 1.2).
"""
import struct

ANDROID = "http://schemas.android.com/apk/res/android"
MAGIC = b"\x03\x00\x08\x00"
ELEMENTS_MAX = 100_000      # elements read from one manifest
ATTRIBUTES_MAX = 500_000    # attributes read from one manifest
NAME_MAX = 2_048            # characters of the name or namespace of an attribute or element
KEY_TEXT_MAX = 16_000_000   # characters of all attribute keys together
LONG_NOTE = "{} attributes or elements were left out: their names are too long"

_XML, _POOL, _RESOURCE_MAP = 0x0003, 0x0001, 0x0180
_ELEMENT, _ELEMENT_END = 0x0102, 0x0103
_NONE = 0xFFFFFFFF
_UTF8 = 0x100
_REFERENCE, _ATTRIBUTE, _STRING, _FLOAT, _DECIMAL, _HEX, _BOOLEAN = 0x01, 0x02, 0x03, 0x04, 0x10, 0x11, 0x12

# attribute resource ids, for an attribute whose name string is empty (6.7)
ATTRIBUTE_IDS = {
    0x01010003: "name", 0x01010001: "label", 0x01010006: "permission", 0x01010010: "exported", 0x01010027: "scheme",
    0x01010028: "host", 0x0101002A: "path", 0x0101002B: "pathPrefix", 0x0101002C: "pathPattern",
    0x0101020C: "minSdkVersion", 0x0101021B: "versionCode", 0x0101021C: "versionName", 0x01010270: "targetSdkVersion",
}


def _need(ok, why):
    if not ok:
        raise ValueError(why)


class _Strings:
    """The string pool: a string is decoded when it is first asked for."""

    def __init__(self, b, at, header, size):
        _need(header >= 28, "a string pool header is too short")
        self.count, styles, self.flags, start, styles_at = struct.unpack_from("<5I", b, at + 8)
        self.b, self.table = b, at + header
        self.base, self.end = at + start, at + (styles_at if styles else size)
        _need(header + 4 * self.count <= size and self.end <= at + size, "a string pool runs past its chunk")
        self.room = size            # strings of a sound pool do not overlap: together they are shorter than it
        self.found = {}             # offset -> text
        self.replaced = False

    def _length(self, at, width):
        """(length, where the next field starts): one unit, or two when the high bit of the first is set. get() checks
        that what follows lies in the pool."""
        n = int.from_bytes(self.b[at:at + width], "little")
        high = 1 << (8 * width - 1)
        if not n & high:
            return n, at + width
        return (n & (high - 1)) << (8 * width) | int.from_bytes(self.b[at + width:at + 2 * width], "little"), \
            at + 2 * width

    def get(self, index):
        _need(index < self.count, "a string index is out of range")
        offset = struct.unpack_from("<I", self.b, self.table + 4 * index)[0]
        text = self.found.get(offset)
        if text is None:
            at = self.base + offset
            if self.flags & _UTF8:
                _, start = self._length(at, 1)
                size, start = self._length(start, 1)
            else:
                size, start = self._length(at, 2)
                size *= 2
            _need(start + size <= self.end, "a string runs past the pool")
            self.room -= size
            _need(self.room >= 0, "the strings of the pool overlap")
            raw, encoding = self.b[start:start + size], "utf-8" if self.flags & _UTF8 else "utf-16-le"
            try:
                text = raw.decode(encoding)
            except UnicodeDecodeError:
                text, self.replaced = raw.decode(encoding, "replace"), True
            self.found[offset] = text
        return text


def _value(strings, raw, kind, data):
    if raw != _NONE:
        return strings.get(raw)
    if kind == _STRING:
        return strings.get(data)
    if kind == _DECIMAL:
        return data - (1 << 32) if data >> 31 else data
    if kind == _HEX:
        return data
    if kind == _BOOLEAN:
        return data != 0
    if kind == _REFERENCE:
        return f"@0x{data:08x}"
    if kind == _ATTRIBUTE:
        return f"?0x{data:08x}"
    if kind == _FLOAT:
        return f"{struct.unpack('<f', struct.pack('<I', data))[0]:g}"
    return f"0x{data:08x}"


def _name(strings, ids, ns, name):
    """(namespace, name) of an attribute; an empty name is looked up by its resource id (its index in the resource
    map)."""
    text = strings.get(name)
    uri = strings.get(ns) if ns != _NONE else ""
    if not text:
        start, count = ids
        _need(name < count, "an attribute has no name")
        number = struct.unpack_from("<I", strings.b, start + 4 * name)[0]
        text, uri = ATTRIBUTE_IDS.get(number, f"@0x{number:08x}"), uri or ANDROID
    return uri, text


def read(b, budget=None, names=None):
    """([(depth, name, attrs)], [limitations]) of an AXML manifest; ValueError when it is damaged. budget: its time
    limit is looked at while reading. names: the attributes to keep (None: all)."""
    _need(len(b) >= 8, "too short")
    kind, header, size = struct.unpack_from("<HHI", b, 0)
    _need(kind == _XML and header <= size <= len(b), "not an XML chunk of this file's size")
    strings, ids = None, (0, 0)
    out, at, depth, attributes, lost, cut = [], header, 0, 0, 0, False
    long, room = 0, KEY_TEXT_MAX
    hidden = None               # the depth of the element being left out
    chunks = 0
    while at < size:
        chunks += 1
        if budget is not None and not chunks % 1024:
            budget.check_time()
        _need(at + 8 <= size, "a chunk header is cut")
        kind, header, length = struct.unpack_from("<HHI", b, at)
        _need(8 <= header <= length <= size - at, "a chunk runs past the file")
        if kind == _POOL and strings is None:
            strings = _Strings(b, at, header, length)
        elif kind == _RESOURCE_MAP:
            ids = (at + header, (length - header) // 4)
        elif kind == _ELEMENT_END:
            depth -= 1
            _need(depth >= 0, "an element ends that did not start")
            if hidden == depth:
                hidden = None
        elif kind == _ELEMENT:
            _need(strings is not None and length >= 36, "an element without strings, or cut")
            _, name, start, width, count = struct.unpack_from("<IIHHH", b, at + 16)
            _need(not count or (width >= 20 and 16 + start + count * width <= length),
                  "the attributes run past the element")
            if len(out) >= ELEMENTS_MAX or attributes + count > ATTRIBUTES_MAX:
                cut = True
                break
            name = strings.get(name)
            if hidden is None and len(name) > NAME_MAX:
                hidden = depth
                long += 1
            depth += 1
            if hidden is None:
                attributes += count
                attrs = {}
                for i in range(count):
                    if budget is not None and not i % 1024:
                        budget.check_time()
                    ns, label, raw, _, _, value_kind, data = struct.unpack_from("<IIIHBBI", b,
                                                                                at + 16 + start + i * width)
                    try:
                        uri, text = _name(strings, ids, ns, label)
                        value = _value(strings, raw, value_kind, data)
                    except ValueError:
                        lost += 1
                        continue
                    if len(text) > NAME_MAX or len(uri) > NAME_MAX:
                        long += 1
                        continue
                    if names is not None and (text not in names or uri not in ("", ANDROID)):
                        continue
                    room -= len(uri) + len(text)
                    if room < 0:
                        long += 1
                        continue
                    attrs.setdefault("android:" + text if uri == ANDROID else f"{{{uri}}}{text}" if uri else text, value)
                out.append((depth - 1, name, attrs))
        at += length
    _need(out and (cut or depth == 0), "no element, or one that does not end")
    limitations = []
    if cut:
        limitations.append(f"more than {ELEMENTS_MAX} elements or {ATTRIBUTES_MAX} attributes; the rest was not read")
    if lost:
        limitations.append(f"{lost} damaged attributes were left out")
    if long:
        limitations.append(LONG_NOTE.format(long))
    if strings.replaced:
        limitations.append("undecodable characters replaced")
    return out, limitations


def parse(b):
    """The elements of a binary AndroidManifest.xml as [(depth, name, attrs)] (6.7)."""
    return read(b)[0]
