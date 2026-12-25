"""study.capture: tier B, an agent-recorded flow (`app-blueprint-capture/1`, contract 6.10) and its optional HAR.

Both files were written elsewhere and every byte of them is foreign. Stored is structure only: step numbers, actions,
element and screen labels, URL path templates, query names and the key names and types of bodies. Never a typed value
(a claim says `<typed:N chars>`), a query or header value, a body value, a note, or the target's label and origin.

Public: LANE, KINDS, FORMATS, detect(), run() (the engine's lane interface), command().

Imports core, learn.redact and the shared study helpers (engine, safety, keys, jsscan); no other lane.
"""
import base64
import bisect
import heapq
import json
import os
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote, unquote_plus, urlsplit

from bp import core, evidence
from bp.core import BlueprintError
from bp.learn import redact
from bp.study import engine, jsscan, keys, safety

LANE = "capture"
FORMAT = "app-blueprint-capture/1"
FORMATS = "an app-blueprint-capture/1 file (study capture --template prints one)"
KINDS = {
    "flow.step": "a step of a recorded flow",
    "flow.screen": "a screen a recorded flow reaches",
    "web.endpoint": "a request the app made, from a capture or its HAR",
    "web.payload-shape": "the key names and types of a JSON request or response body",
    "secret.embedded": "a credential-like string embedded in a file",
}
ACTIONS = ("navigate", "click", "type", "select", "submit", "wait", "observe")
_VERBS = {"navigate": "navigates to", "click": "clicks", "submit": "submits", "wait": "waits for",
          "observe": "observes"}

LABEL_MAX = 1000          # a longer target or screen is not a label: not stored
URL_MAX = 8192
TYPED_MIN = 4             # a shorter typed value is not searched for in other texts
BARE_MIN = 6              # letters and digits of a value that is also searched for without the other characters
TYPED_DISTINCT = 500      # more distinct typed values: nothing concrete is stored (templates only)
TYPED_LEARNED = 1000      # a longer typed value is searched for by its first characters
STEP_MAX = 10 ** 12
NOT_REQUEST = "request not understood; skipped"
NOT_SHAPE = "shape not understood; not shaped"
NOT_JSON = "body not parseable as JSON; not shaped"
TOO_DEEP = "body nested deeper than the parser allows; not shaped"
NOT_BASE64 = "body not valid base64; not shaped"
NO_LABEL = "a label of this step was not stored"
REPLACED_LABEL = "part of a label of this step held a credential or a path and was replaced"
NO_QUERY = "some query names were not recorded"
NO_KEYS = "some keys were not recorded"
BAD_STATUS = "some response statuses were not understood"
ODD_TYPE = "a declared type was not one of string, number, boolean, null; it is stored as string"
REPEATED = "the capture has more than one step with this number"
_TYPES = ("string", "number", "boolean", "null")
SOME_LEFT = "some requests or steps were not read; counts and shapes may be incomplete"
MANY_KEYS = "more than 50 keys in an object; the rest not read"
STOPPED = "the reading stopped early; what was not yet read is missing from this study"
TYPED_PART = "a part of this held a value typed in the flow and was replaced; different things may read alike"
TYPED_HOST = "the host held a typed value; it is stored as {host}"
MANY_VALUES = "over 500 distinct typed values: labels, path segments, query names and key names were not stored"
# a key or a query name that is a path of a computer (a file listing may use them)
_PATHLIKE = re.compile(r"\\|^[A-Za-z]:/|/(?:home|Users|root|var|tmp|private|mnt|opt|srv|Volumes)/")
_SCHEMES = {"http": "http", "https": "https", "ws": "http", "wss": "https"}  # the same default ports
_COUNTED = {
    "steps": "{} steps were not understood and were skipped",
    "repeat": "{} steps repeat the number of an earlier step",
    "requests": "{} requests of the capture were not understood and were skipped",
    "shapes": "{} request or response shapes were not understood",
    "urls": "{} URLs could not be read safely and were left out",
    "other": "{} HAR entries without an http or websocket URL were not recorded",
    "secrets": "{} names or URLs held a credential-like string; they were left out or stored with the match replaced",
    "values": "{} query parameters that are a value written as a name were not recorded",
    "typed": "{} names held a value typed in the flow; it is stored as a placeholder",
    "labels": "{} element or screen labels were too long to be labels and were not stored",
    "many": "the capture types more than 500 different values: labels, path segments, query names and key names "
            "were not stored",
    "folder": "{} requests or navigate URLs named a folder of this machine and were left out",
    "bodies": "{} bodies of the HAR could not be shaped",
    "encoded": "{} labels that look like encoded data were not stored",
    "navigate": "{} navigate steps have no URL that can be stored",
}

TEMPLATE_PROCEDURE = (
    "Record a flow of an app you may use, with your own browser tool, and write it as the JSON below.",
    "1. Sign in only with the user's own test account, typed by the user.",
    "2. Never record passwords, payment data or personal data. Write what was typed as \"<typed>\".",
    "3. Never bypass a login, captcha, paywall or rate limit.",
    "4. Stop at any step that would send, buy, post or delete.",
    "5. One step per action: n (1, 2, ...), action (navigate, click, type, select, submit, wait, observe), url "
    "(navigate), target (the element, e.g. button 'Sign in'), screen (the screen after the step).",
    "6. requests: method, url, status, requestShape and responseShape (key names and the types string, number, "
    "boolean, null; never values).",
    "7. Then run: study capture <capture.json> [--har <file.har>] --authorization \"<what the user said>\"",
    "A typed value shorter than 4 characters is not searched for in other texts: do not type a secret that short "
    "into a recorded step, or leave that step's value out and keep the secret out of every other field.",
)
SKELETON = {
    "format": FORMAT,
    "target": {"label": "<app name>", "origin": "https://<host>"},
    "recordedWith": "<browser tool>",
    "steps": [
        {"n": 1, "action": "navigate", "url": "https://<host>/<path>", "screen": "<screen name>"},
        {"n": 2, "action": "click", "target": "button '<label>'", "screen": "<screen name>",
         "requests": [{"method": "GET", "url": "https://<host>/<path>", "status": 200,
                       "responseShape": {"<key>": "string"}}]},
    ],
}


# ------------------------------------------------------------------------------------------------ text rules
# The same in capture.py and importers.py, which may not import each other (contract 1.2: one rank); a test compares
# the two copies.

# user:password@host without its scheme, which no URL rule sees
_USERPASS = re.compile(r"(?<![\w.%+-])[\w.%+-]{1,64}:[^\s/:@\"'<>]{1,256}@(?=[\w\[])")
# a name and the ':' or '=' after it
_ASSIGNED = re.compile(r"(?<![A-Za-z0-9_.<-])([A-Za-z0-9_.-]{1,200})([\"'\])]{0,3}[^\S\n]{0,4}[:=][^\S\n]{0,4})")
_WORDS = frozenset(("pass", "passcode", "passphrase", "pin", "otp", "sid", "auth", "bearer", "jwt", "pw", "psk", "totp",
                    "creds", "csrf", "sig", "signature", "dbpass", "userpass", "accesskey"))  # names, as whole words
_WORD_PAIRS = frozenset(("accesskey", "signingkey", "encryptionkey"))  # and as two words side by side
_CAMEL = re.compile(r"[A-Z]{1,64}(?![a-z])|[A-Z]?[a-z]{1,64}|[0-9]{1,64}")  # the words of a name
# a path of a computer: a drive, a UNC or device path, a file: URL, a rooted folder of users or of the system
_FOREIGN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z](?::[\\/]|%3[Aa](?:[\\/]|%2[Ff]|%5[Cc]))"
                      r"|\\\\[A-Za-z0-9_.?$-]{1,255}\\"
                      r"|(?<![A-Za-z0-9])file:/{1,3}"
                      r"|(?<![A-Za-z0-9_])Users\\"
                      r"|(?<![\w.])(?:/[A-Za-z]|/mnt/[a-z]|/cygdrive/[a-z]|/usr|/export)?/(?:home|Users|root|var|tmp"
                      r"|private|mnt|opt|srv|Volumes)/")
_PATH_END = re.compile(r"[\"'`<>|\r\n]")
_RUN = re.compile(r"[A-Za-z0-9_-]+")  # where a token can stand in a path segment (abc.json, key:abc, abc=)

class _Long(float):
    """A number too long to be held (a very long one is slow to convert on Python 3.10): a number all the same, with
    its text kept so that nothing is made up in its place."""

    def __new__(cls, text):
        number = super().__new__(cls, 0)
        number.text = text
        return number


def _int(text):
    return int(text) if len(text) <= 30 else _Long(text)


def _float(text):
    return float(text) if len(text) <= 100 else _Long(text)


def credential_name(name):
    """True when a value under this name is a credential: a name of the shared mask (password, token, cookie, ...) or
    one of the short words, as a whole word of the name."""
    words = _CAMEL.findall(name)
    probe = "_".join(words) + '="x"'  # the words alone: an address or a URL in a key is not a credential name
    low = [word.lower() for word in words]
    return jsscan.mask(probe) != probe or any(word in _WORDS for word in low) \
        or any(a + b in _WORD_PAIRS for a, b in zip(low, low[1:]))


def hide_assigned(text):
    """text with everything after a credential name and ':' or '=' replaced, to the end of its line, and with the user
    and password of a URL written without its scheme replaced."""
    lines = _USERPASS.sub("<redacted>@", text).split("\n")
    for i, line in enumerate(lines):
        for found in _ASSIGNED.finditer(line):
            if found.end() < len(line) and credential_name(found.group(1)):
                lines[i] = line[:found.end()] + "<redacted>"
                break
    return "\n".join(lines)


def hide_paths(text):
    """text with every absolute path of a computer replaced by <path>, up to the end of its line or quote (a user name
    may hold spaces)."""
    parts, pos = [], 0
    while True:
        m = _FOREIGN.search(text, pos)
        if m is None:
            return "".join(parts) + text[pos:] if parts else text
        end = _PATH_END.search(text, m.end())
        stop = end.start() if end else len(text)
        parts += [text[pos:m.start()], "<path>"]
        pos = stop


def _token(run):
    """A run of 20 or more base64url characters that does not read as words: it holds a digit or strongly mixed case,
    and its pieces (at '-', '_', the humps of camel case and runs of digits) are under 3.5 characters on average. So
    getUserNotificationSettings is a name and a random key is not."""
    if len(run) < 20:
        return False
    letters, upper = sum(c.isalpha() for c in run), sum(c.isupper() for c in run)
    mixed = letters and 4 * min(upper, letters - upper) >= letters
    pieces = _CAMEL.findall(run)
    return bool(mixed or any(c.isdigit() for c in run)) and 2 * sum(map(len, pieces)) < 7 * len(pieces)


def secret_segment(segment):
    """True for a path segment that is or holds a token (a webhook or bot URL is a credential): {id} in a key. Two runs
    of 16 or more side by side are read as one."""
    if len(segment) < 20:
        return False
    runs = _RUN.findall(segment)
    return any(map(_token, runs)) or any(len(a) >= 16 and len(b) >= 16 and _token(a + b) for a, b in zip(runs, runs[1:]))


# host and path without a scheme: what stands in a sentence or a label as a URL does
_BARE_URL = re.compile(r"(?<![\w.%-])((?:[\w-]{1,63}\.){1,10}[A-Za-z]{2,24}(?::[0-9]{1,5})?)(/[^\s\"'<>`]*)")


def hide_url_tokens(text):
    """text with {id} for each token segment of a URL written without its scheme (and of one with it)."""
    return _BARE_URL.sub(lambda m: m.group(1) + "/".join(
        "{id}" if secret_segment(unquote(seg)) else seg for seg in m.group(2).split("/")), text)


def without_query(rest):
    """What follows '://' of a URL, without its query and fragment, so that a long query does not lose the endpoint.
    Kept whole when an '@' after them could mean that they stand inside the user part."""
    cut = min((i for i in (rest.find("?"), rest.find("#")) if i >= 0), default=-1)
    if cut < 0 or "/" not in rest[:cut] and "@" in rest[cut:]:
        return rest
    return rest[:cut]


def _looks_encoded(text):
    """A long run of the base64 alphabet with upper case, lower case and digits: key material, never a name."""
    return (len(text) >= 40 and all(c.isascii() and (c.isalnum() or c in "+/=") for c in text)
            and any(c.isdigit() for c in text) and any(c.isupper() for c in text) and any(c.islower() for c in text))


# '//host', or a host name before its path: what follows is also looked at alone, since a folder that is not on a drive
# is not looked for behind a host name
_AUTHORITY = re.compile(r"//[^/\\\s\"'<>`]{1,512}(?=/)"
                        r"|(?<![\w.%-])(?:[\w-]{1,63}\.){1,10}[A-Za-z]{2,24}(?::[0-9]{1,5})?(?=/)")


def names_machine(text, forms):
    """True when a text names a folder of this machine (forms: evidence.known_folders): as written and percent decoded
    (one to three rounds), and each time also with the host of every URL taken away."""
    for _ in range(4):
        if evidence.names_folder(text, forms) or evidence.names_folder(_AUTHORITY.sub("\n", text), forms):
            return True
        again = unquote(text)
        if again == text:
            break
        text = again
    return False


class _Guard:
    """The emitter as a lane uses it. A record any field of which names a folder of this machine is not stored: the
    last word, after each field has been treated by its own rule."""

    def __init__(self, em):
        self.em = em
        self.forms = evidence.known_folders(em.target.root, em.target.folders)
        self.refused = 0

    def __getattr__(self, name):
        return getattr(self.em, name)

    def holds(self, value):
        """True when a string of value, keys included, names a folder of this machine."""
        stack = [value]
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                if names_machine(v, self.forms):
                    return True
            elif isinstance(v, dict):
                stack.extend(v)
                stack.extend(v.values())
            elif isinstance(v, (list, tuple)):
                stack.extend(v)
        return False

    def emit(self, kind, key, claim, **kwargs):
        if self.holds([key, claim] + [kwargs.get(k) for k in ("data", "limitations", "artifact", "path")]):
            self.refused += 1
            return None
        return self.em.emit(kind, key, claim, **kwargs)

    def note_refused(self):
        if self.refused:
            self.em.note(f"{self.refused} records were not stored: a value names a folder of this computer",
                         force=True)


# ------------------------------------------------------------------------------------------------ JSON

def _parse(text):
    return json.loads(text, parse_int=_int, parse_float=_float)


def _document(data):
    """(document, text, replaced) of a capture file's bytes; bad-capture's reason as a ValueError."""
    try:
        text, replaced = safety.decode_text(data)
    except safety.Skip:
        raise ValueError("it is not a text file") from None
    try:
        doc = _parse(text)
    except RecursionError:
        raise ValueError("it is nested too deep") from None
    except ValueError:
        raise ValueError("it is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError(f"it is not a JSON object with \"format\": \"{FORMAT}\"")
    if not isinstance(doc.get("steps"), list):
        raise ValueError("it has no \"steps\" list")
    return doc, text, replaced


# ------------------------------------------------------------------------------------------------ what is stored

def _low(text):
    """Lower case without moving any offset (a character whose lower case is longer stays)."""
    if text.isascii():
        return text.lower()
    return "".join(c.lower() if len(c.lower()) == 1 else c for c in text)


def _plain(text):
    """text as it is compared with typed values, both sides alike: NFKC, format characters out, white space one space,
    trimmed (case is folded by _fold)."""
    text = safety.clean_text(text)
    if not text.isascii():
        text = "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")
    return safety.one_line(text)


def _fold(text):
    """(text case folded, the index in text of each of its characters, or None when they are the same)."""
    if text.isascii():
        return text.lower(), None
    out, index = [], []
    for i, c in enumerate(text):
        folded = c.casefold()
        out.append(folded)
        index += [i] * len(folded)
    return "".join(out), index


_DECODERS = (unquote, unquote_plus)


def _decodings(text):
    """text and what it says after one to three rounds of percent decoding, '+' read as itself and as a space."""
    yield text
    if "%" not in text and "+" not in text:
        return
    for decode in _DECODERS:
        out = text
        for _ in range(3):
            out = decode(out)
            yield out


class _Typed:
    """The typed values, searched in one pass over a text: at each place the longest value that begins there, found by
    bisection over the sorted values (the longest value that begins a text is an ancestor, by prefix, of the last
    value sorted before it), so the cost does not grow with the number of values."""

    def __init__(self, values=(), bare=()):
        """bare: values (of letters and digits only) searched for in a text with its other characters taken out."""
        self.bare = _Typed(v for v in bare if len(v) >= BARE_MIN) if bare else None
        self.values = sorted({v for v in values if len(v) >= TYPED_MIN})
        self.heads = {v[:TYPED_MIN] for v in self.values}
        self.longest = max(map(len, self.values), default=0)
        self.parent, stack = {}, []
        for v in self.values:
            while stack and not v.startswith(stack[-1]):
                stack.pop()
            self.parent[v] = stack[-1] if stack else None
            stack.append(v)

    def spans(self, folded):
        """(start, end) of every part of folded that a value covers, overlaps merged."""
        out = self._found(folded)
        if self.bare is None or not self.bare.values:
            return out
        kept = [i for i, c in enumerate(folded) if c.isalnum() or c == "\n"]  # a line break still parts two texts
        found = [[kept[s], kept[e - 1] + 1] for s, e in self.bare._found("".join(folded[i] for i in kept))]
        merged = []
        for start, end in heapq.merge(out, found):
            if merged and start < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        return merged

    def _found(self, folded):
        out = []
        if not self.values:
            return out
        for i in range(len(folded) - TYPED_MIN + 1):
            if folded[i:i + TYPED_MIN] not in self.heads:
                continue
            window = folded[i:i + self.longest]
            at = bisect.bisect_right(self.values, window)
            v = self.values[at - 1] if at else None
            while v is not None and not window.startswith(v):
                v = self.parent[v]
            if v is None:
                continue
            end = i + len(v)
            if out and i < out[-1][1]:
                out[-1][1] = max(out[-1][1], end)
            else:
                out.append([i, end])
        return out


def _typed_text(value):
    """What was typed, as text, or None when it has no length to speak of."""
    if isinstance(value, _Long):
        return value.text
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return repr(value)
    return None


def _strings_of(value, budget):
    """Every text a typed value holds: itself, or the strings and numbers inside a list or an object."""
    stack, n = [value], 0
    while stack:
        v = stack.pop()
        n += 1
        if not n % 4096:
            budget.check_time()
        if isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
        else:
            text = _typed_text(v)
            if text is not None:
                yield text


def _marker(value):
    text = _typed_text(value)
    return "<typed>" if text is None else f"<typed:{len(text)} chars>"


def _is_id(name):
    """The web lane's rule for a JSON key that is an identifier, from the shared path templating: all digits, a UUID,
    16 or more hex characters, or 20 or more base64url characters with a digit; or a name holding an e-mail address."""
    if jsscan.hide_emails(name) != name:
        return True
    if not name.isascii() or any(c in "/?#" for c in name):
        return False
    return keys.path_template("/" + name, concrete=True) == "/{id}" and (
        any(c.isdigit() for c in name) or all(c in "abcdefABCDEF" for c in name))


class _Flow:
    """What one capture study keeps: the typed values (to take out of every other text), counts for the notes, the
    aggregated requests."""

    def __init__(self, em):
        self.em = em
        self.counts = dict.fromkeys(_COUNTED, 0)
        self.typed = _Typed()
        self.many = False
        self.unlabelled = 0  # labels not stored
        self.replaced = 0    # labels stored with part of them replaced
        self.swapped = 0     # path segments, labels and keys in which a typed value was replaced
        self.unnamed = 0     # query names not stored

    def learn(self, steps):
        """Every value of every step, and joined: the values of consecutive type steps (all of them, and those into one
        target), those typed into one screen whatever happens between them (a code typed box by box), and each two of
        those with a space (a first and a last name): a value typed in parts comes back whole."""
        values, forms, bare = set(), set(), set()
        runs = [[], []]  # [the consecutive type steps], [those of them into one target]
        target = None
        screen, held = None, []  # the values typed into the screen the flow is on

        def add(text, count=True):
            text = text[:TYPED_LEARNED]
            plain = _fold(_plain(text))[0]
            if len(plain) < TYPED_MIN:
                return
            if count:
                values.add(plain)
            forms.add(plain)
            bare.add("".join(c for c in plain if c.isalnum()))
            raw = safety.clean_text(text).encode("utf-8")
            for encode in (base64.b64encode, base64.urlsafe_b64encode):
                coded = encode(raw).decode("ascii").casefold()
                forms.add(coded)
                forms.add(coded.rstrip("="))

        def close(run):
            if len(run) > 1:
                add("".join(run), count=False)
            run.clear()

        for i, step in enumerate(steps):
            if not i % 256:
                self.em.budget.check_time()
            step = step if isinstance(step, dict) else {}
            texts = []
            for text in _strings_of(step.get("value"), self.em.budget):
                texts.append(text)
                self.em.budget.check_time()
                add(text)
            typed = step.get("action") == "type" and len(texts) == 1
            named = step.get("screen")
            if step.get("action") in ("navigate", "submit") or isinstance(named, str) and named != screen:
                close(held)
                screen = named if isinstance(named, str) else None
            if typed:
                if held:
                    add(held[-1] + " " + texts[0], count=False)
                if sum(map(len, held)) < TYPED_LEARNED:
                    held.append(texts[0])
            here = step.get("target") if typed else None
            if not typed:
                close(runs[0])
            if not typed or here != target:
                close(runs[1])
            target = here
            if typed:
                for run in runs:
                    if sum(map(len, run)) < TYPED_LEARNED:
                        run.append(texts[0])
        for run in runs + [held]:
            close(run)
        self.many = len(values) > TYPED_DISTINCT
        self.counts["many"] = int(self.many)
        self.typed = _Typed(forms, bare)

    def holds_typed(self, text):
        """True when text holds a typed value, as written or percent decoded."""
        for view in _decodings(text):
            if self.typed.spans(_fold(_plain(view))[0]):
                return True
        return False

    def untype(self, text):
        """A label (already plain) with every typed value in it replaced by <typed:N chars>; None when one is left that
        cannot be cut out, because it is there only percent encoded."""
        folded, index = _fold(text)
        parts, pos = [], 0
        for start, end in self.typed.spans(folded):
            if index is not None:
                start, end = index[start], index[end - 1] + 1
            start = max(start, pos)
            parts += [text[pos:start], f"<typed:{end - start} chars>"]
            pos = end
        rest = "\n".join(parts[::2] + [text[pos:]])
        if parts or self.holds_typed(text):
            self.counts["typed"] += 1
        if self.holds_typed(rest):
            return None
        self.swapped += bool(parts)
        return "".join(parts) + text[pos:]

    def label(self, value):
        """A target or screen as stored, or None. Secrets are found on the whole text before anything is changed."""
        if not isinstance(value, str) or not value.strip():
            return None
        out = self._label(value)
        if out is None:
            self.unlabelled += 1
        return out

    def _label(self, value):
        if len(value) > LABEL_MAX:
            self.counts["labels"] += 1
            return None
        if self.many:
            return None
        text = safety.clean_text(value)
        if safety.scrub(text)[1]:
            self.counts["secrets"] += 1
        text = safety.scrub(jsscan.mask(text))[0]  # mask() covers whole a secret it touches
        text = _plain(text)  # one line before anything is searched for
        if _looks_encoded(text):
            self.counts["encoded"] += 1
            return None
        text = self.untype(text)
        if text is None:
            return None
        kept = hide_url_tokens(hide_assigned(hide_paths(text)))
        if self.em.holds(kept):
            return None
        if kept != text or "<secret:" in kept or "****" in kept:
            self.replaced += 1
        return safety.one_line(redact(kept)) or None

    def url(self, url):
        """(host, path template, query names) of an http or websocket URL; None when it is not one; "" when it is one
        that cannot be read safely. The web lane's rules (6.5), through the shared helpers."""
        if not isinstance(url, str):
            return None
        text = safety.clean_text(url)
        if safety.scrub(text)[1]:  # on the whole URL, before it is split
            self.counts["secrets"] += 1
            text = safety.scrub(text)[0]
        scheme, sep, rest = text.partition("://")
        if not sep or scheme.lower() not in _SCHEMES:
            return None
        rest = without_query(rest)
        if len(rest) > URL_MAX:
            self.counts["urls"] += 1
            return ""
        quoted = f'"{_SCHEMES[scheme.lower()]}://{rest}"'
        found = list(jsscan.endpoint_literals(quoted))
        host = ""
        if len(found) == 1 and found[0][:2] == (0, len(quoted)):
            literal = found[0][2]
            try:
                parts = urlsplit(literal)
                parts.port  # noqa: B018 - a port that is not a number: the URL is not what it looks like
                host, path = keys.url_host(literal), parts.path or "/"
                query = urlsplit(text).query
            except ValueError:
                host = ""
        if not host or len(host) > 255 or not all(c.isalnum() or c in ".-_:[]" for c in host):
            self.counts["urls"] += 1
            return ""
        def a_folder(route):
            return self.em.holds([f"http://{host}{route}", route])

        if a_folder(path):
            self.counts["folder"] += 1
            return ""
        if self.holds_typed(host):
            self.counts["typed"] += 1
            host = "{host}"
        segments = []
        raw = path.split("/")
        typed = self.typed_segments(raw)
        for i, seg in enumerate(raw):
            if seg and i in typed:
                self.counts["typed"] += 1
                self.swapped += 1
                seg = "{id}"
            plain = unquote(seg)
            if plain == "@fs" or (len(plain) == 2 and plain[1] in ":|" and plain[0].isalpha()):
                segments += [seg, "{rest*}"]  # a development server naming a file of its computer
                break
            held = jsscan.mask(seg) != seg or hide_assigned(seg) != seg  # password=... written as a segment
            segments.append("{id}" if held or secret_segment(plain) or (seg and self.many) else seg)
        template = keys.path_template("/".join(segments), concrete=True)
        if a_folder(template):
            self.counts["folder"] += 1
            return ""
        return host, template, self.query_names(query)

    def typed_segments(self, segments):
        """The indexes of the path segments a typed value covers: the path is compared as one text, percent decoded in
        each way, so a value holding '/' or running over two segments is found too."""
        out = set()
        if not self.typed.values:
            return out
        views = [list(segments)]
        for decode in _DECODERS:
            view = segments
            for _ in range(3):
                view = [decode(s) for s in view]
                views.append(view)
        for view in views:
            self.em.budget.check_time()
            folded = [_fold(_plain(s))[0] for s in view]
            ends, at = [], 0
            for s in folded:
                at += len(s) + 1
                ends.append(at - 1)
            for start, end in self.typed.spans("/".join(folded)):
                first = bisect.bisect_right(ends, start)
                out.update(range(first, bisect.bisect_left(ends, end) + 1))
        return out

    def query_name(self, name):
        """A query parameter's decoded name as stored, or None (counted)."""
        out = self._query_name(name)
        if out is None:
            self.unnamed += 1
        return out

    def _query_name(self, name):
        if len(name) > 100:
            self.counts["values"] += 1
            return None
        if safety.scrub(name)[1] or "<secret:" in name or hide_assigned(name) != name:
            self.counts["secrets"] += 1
            return None
        plain = name.replace("%3D", "=").replace("%3d", "=").rstrip("=")
        parts = plain.replace("/", ".").split(".")
        if jsscan.hide_emails(plain) != plain or _PATHLIKE.search(name) or any(
                _is_id(p.rstrip("=")) and not (len(parts) > 1 and p.isdigit() and len(p) <= 4) for p in parts):
            self.counts["values"] += 1
            return None
        if self.holds_typed(name):
            self.counts["typed"] += 1
            return None
        return None if self.many else name

    def query_names(self, query):
        out = set()
        for i, part in enumerate(query.split("&")):
            if not i % 1024:
                self.em.budget.check_time()
            name, eq, _ = part.partition("=")
            if not eq:
                if part:
                    self.counts["values"] += 1
                    self.unnamed += 1
                continue
            name = self.query_name(unquote_plus(name)) if name else None
            if name:
                out.add(name)
        return out

    def shape(self, value, declared=False):
        """(shape, limitations) of a parsed body or a declared shape: json_shape, then the key names as the web lane
        keeps them: an id-like key is {id}; a key holding a secret is left out. In a declared shape the four type
        words say the type."""
        shape, cut = keys.json_shape_info(value)
        lims = [safety.deeper_note(4)] if cut else []
        many, lost, odd, swapped = [False], [False], [False], [False]

        def clean(raw, out):
            self.em.budget.check_time()
            if isinstance(out, dict):
                if len(raw) > 50:
                    many[0] = True
                done = {}
                for key, sub in out.items():
                    if safety.scrub(key)[1] or hide_assigned(key) != key:
                        self.counts["secrets"] += 1
                        lost[0] = True
                        continue
                    name = key
                    if self.many or len(name) > 100 or _is_id(name) or _PATHLIKE.search(name):
                        name = "{id}"
                    elif self.holds_typed(name):
                        self.counts["typed"] += 1
                        self.swapped += 1
                        swapped[0] = True
                        name = "{id}"
                    sub = clean(raw.get(key), sub)
                    done[name] = _merge(done[name], sub) if name in done else sub
                return done
            if isinstance(out, list) and out:
                return [clean(raw[0], out[0])]
            if declared and isinstance(raw, str) and out != "...":
                if raw in _TYPES:
                    return raw
                odd[0] = True
            return out

        shape = clean(value, shape)
        return shape, lims + ([MANY_KEYS] if many[0] else []) + ([NO_KEYS] if lost[0] else []) \
            + ([ODD_TYPE] if odd[0] else []) + ([TYPED_PART] if swapped[0] else [])

    def note(self):
        for name, text in _COUNTED.items():
            if self.counts[name]:
                self.em.note(text.format(self.counts[name]), force=True)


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


def _host_limits(key):
    return [TYPED_HOST] if " {host}" in key else []


class _Requests:
    """web.endpoint and web.payload-shape aggregated over one file (6.5)."""

    def __init__(self):
        self.endpoints, self.shapes = {}, {}
        self.left = 0  # entries of the file that are not in these

    def add(self, method, target, status, given=True):
        host, path, query = target
        key = f"{keys.route_key(method, '/').split(' ', 1)[0]} {host}{path}"
        e = self.endpoints.setdefault(key, {"statuses": set(), "request": set(), "response": set(), "count": 0,
                                            "query": set(), "limitations": {}})
        e["count"] += 1
        if _status(status) is not None:
            e["statuses"].add(_status(status))
        elif given:
            e["limitations"][BAD_STATUS] = None
        e["query"].update(query)
        return key

    def shaped(self, key, side, shape, limitations, status):
        ok = 200 <= (_status(status) or 0) < 300
        old = self.shapes.get((key, side))
        if old is None or (ok and not old[2]):  # the first successful body, else the first
            self.shapes[(key, side)] = (shape, limitations, ok)

    def emit(self, em, digest, coverage, extra):
        for key in sorted(self.endpoints):
            e = self.endpoints[key]
            lims = list(e["limitations"]) + _host_limits(key) + extra
            em.emit("web.endpoint", key, f"The app requests {key}.", path=".", digest=digest,
                    data={"statuses": sorted(e["statuses"]), "requestTypes": sorted(e["request"]),
                          "responseTypes": sorted(e["response"]), "count": e["count"],
                          "queryParams": sorted(e["query"])},
                    limitations=lims, coverage="partial" if lims else coverage)
        for key, side in sorted(self.shapes):
            shape, lims, _ = self.shapes[(key, side)]
            lims = lims + _host_limits(key) + extra
            em.emit("web.payload-shape", f"{key} {side}", f"The {side} body of {key} has this shape.", path=".",
                    digest=digest, data={"shape": shape}, limitations=lims,
                    coverage="partial" if lims else coverage)


def _method(value):
    return isinstance(value, str) and value.isascii() and value.upper() in keys.METHODS


def _status(value):
    """A response status: a number from 0 to 999, or a text of three digits; else None."""
    if isinstance(value, str) and len(value) == 3 and value.isascii() and value.isdigit():
        return int(value)
    return value if type(value) is int and 0 <= value <= 999 else None


def _secrets(em, text, pieces, digest, where):
    """secret.embedded for a file (6.2): the matches of its text, or of the texts decoded from it when more."""
    found = safety.scrub(text)[1]
    inside = []
    try:
        for piece in pieces:
            em.budget.check_time()
            inside += safety.scrub(piece)[1]
    finally:  # what was found is stored even when the time runs out here
        for name in sorted(set(found) | set(inside)):
            em.emit("secret.embedded", f"{name}@.", f"A credential-like string ({name}) is embedded in {where}.",
                    path=".", digest=digest, data={"count": max(found.count(name), inside.count(name))})


def _strings(value, budget):
    """Every string of a parsed document, keys included (escapes hide a secret from the file's text)."""
    stack, n = [value], 0
    while stack:
        v = stack.pop()
        n += 1
        if not n % 4096:
            budget.check_time()
        if isinstance(v, str):
            yield v
        elif isinstance(v, dict):
            stack.extend(v)
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)


# ------------------------------------------------------------------------------------------------ the lane

def detect(path):
    """A file: command() has already read and checked it (bad-capture)."""
    return path.is_file()


def run(target, em, opts):
    data = target.read(".", em.budget.limits["captureBytes"])
    try:
        doc, text, replaced = _document(data)
    except ValueError:
        em.skip(".", "malformed", "the capture file changed while it was studied")
        return
    digest = target.digest_of(".", data)
    em = _Guard(em)
    _secrets(em, text, _strings(doc, em.budget), digest, ".")
    flow = _Flow(em)
    requests = _Requests()
    finished = False
    try:
        try:
            flow.learn(doc["steps"])
            _steps(em, flow, doc["steps"], requests, digest, replaced)
            finished = True
        finally:  # a Stop goes on to the engine; what was gathered is kept, marked
            some = flow.counts["steps"] or flow.counts["requests"]
            lims = ([safety.UTF8_NOTE] if replaced else []) + ([] if finished else [STOPPED]) \
                + ([SOME_LEFT] if some else []) + ([MANY_VALUES] if flow.many else [])
            requests.emit(em, digest, "partial" if lims else "complete", lims)
        if opts.get("har"):
            _har(em, flow, opts["har"])
    finally:
        flow.note()
        em.note_refused()


def _understood(step):
    return (isinstance(step, dict) and type(step.get("n")) is int and 0 <= step["n"] <= STEP_MAX
            and isinstance(step.get("action"), str) and step["action"] in ACTIONS)


def _steps(em, flow, steps, requests, digest, replaced):
    good = []
    for i, step in enumerate(steps):
        if not i % 256:
            em.budget.check_time()
        if _understood(step):
            good.append(i)
        else:
            flow.counts["steps"] += 1
            em.skip(f"steps[{i}]", "malformed")
    times, after = {}, [None] * len(good)  # after: the number of the next step that has another one
    for i in good:
        n = steps[i]["n"]
        times[n] = times.get(n, 0) + 1
    for at in range(len(good) - 2, -1, -1):
        n, later = steps[good[at]]["n"], steps[good[at + 1]]["n"]
        after[at] = later if later != n else after[at + 1]
    numbers = {}
    base = [safety.UTF8_NOTE] if replaced else []
    for at, i in enumerate(good):
        em.budget.check_time()
        step = steps[i]
        n, action = step["n"], step["action"]
        numbers[n] = numbers.get(n, 0) + 1
        if numbers[n] > 1:
            flow.counts["repeat"] += 1
        lims = list(base) + ([MANY_VALUES] if flow.many else []) + ([REPEATED] if times[n] > 1 else [])
        lims += _step_requests(em, flow, step.get("requests"), requests)
        unlabelled, hidden, swapped = flow.unlabelled, flow.replaced, flow.swapped
        screen = flow.label(step.get("screen"))
        screen_lims = base + ([TYPED_PART] if flow.swapped > swapped else [])
        value = _marker(step["value"]) if step.get("value") is not None else None
        if action == "navigate":
            where = flow.url(step.get("url"))
            what = where[0] + where[1] if where else ""
            if where and where[0] == "{host}":
                lims.append(TYPED_HOST)
            if not where:
                flow.counts["navigate"] += 1
                lims.append("url not understood; not stored")
        else:
            what = flow.label(step.get("target")) or ""
        if flow.unlabelled > unlabelled:
            lims.append(NO_LABEL)
        if flow.replaced > hidden:
            lims.append(REPLACED_LABEL)
        if flow.swapped > swapped:
            lims.append(TYPED_PART)
        number = f"{n}#{numbers[n]}" if numbers[n] > 1 else str(n)  # two steps never become one record
        key = f"{number} {action} {what}".rstrip()
        if action == "type":
            claim = f"types {value or '<typed>'}" + (f" into {what}" if what else "")
        elif action == "select":
            claim = f"selects {value or 'an option'}" + (f" in {what}" if what else "")
        else:
            claim = f"{_VERBS[action]} {what}" if what else action + "s"
            if value:
                claim += f" with {value}"
        em.emit("flow.step", key, f"Step {n} of the recorded flow {claim}.", path=".", digest=digest,
                data={"screen": screen, "next": after[at]}, limitations=lims,
                coverage="partial" if lims else "complete")
        if screen:
            em.emit("flow.screen", screen, f"The flow reaches the screen {screen}.", path=".", digest=digest,
                    data={}, limitations=screen_lims, coverage="partial" if screen_lims else "complete")


def _step_requests(em, flow, items, requests):
    """The requests of one step; the limitations they add to its flow.step (reading rule 4)."""
    if items is None:
        return []
    lims = {}
    if not isinstance(items, list):
        flow.counts["requests"] += 1
        return [NOT_REQUEST]
    for item in items:
        em.budget.check_time()
        if not (isinstance(item, dict) and _method(item.get("method")) and isinstance(item.get("url"), str)):
            flow.counts["requests"] += 1
            lims[NOT_REQUEST] = None
            continue
        unnamed, swapped = flow.unnamed, flow.swapped
        target = flow.url(item["url"])
        if not target:
            flow.counts["requests"] += 1
            lims[NOT_REQUEST] = None
            continue
        status = item.get("status")
        key = requests.add(item["method"], target, status, given="status" in item)
        if flow.unnamed > unnamed:
            requests.endpoints[key]["limitations"][NO_QUERY] = None
        if flow.swapped > swapped:
            requests.endpoints[key]["limitations"][TYPED_PART] = None
        for side, value in (("request", item.get("requestShape")), ("response", item.get("responseShape"))):
            if value is None:
                continue
            if not isinstance(value, (dict, list)):
                flow.counts["shapes"] += 1
                lims[NOT_SHAPE] = None
                continue
            shape, cut = flow.shape(value, declared=True)
            requests.shaped(key, side, shape, cut, status)
    return list(lims)


# ------------------------------------------------------------------------------------------------ the HAR

def _mime(value):
    """A mime type without its parameters, lower-cased; None for anything that is not one."""
    if not isinstance(value, str):
        return None
    mime = value.split(";", 1)[0].strip().lower()
    main, slash, sub = mime.partition("/")
    if not (slash and main and sub) or len(mime) > 100 or not mime.isascii() \
            or not all(c.isalnum() or c in "+-._" for c in main + sub):
        return None
    return mime


def _obj(value):
    return value if isinstance(value, dict) else {}


def _body(flow, container, encoded, pieces):
    """(shape, limitations) of a JSON body (reading rule 4); shape None when there is none."""
    text = container.get("text")
    if not isinstance(text, str) or not text:
        return None, []
    if encoded:
        try:
            text = base64.b64decode(text, validate=True).decode("utf-8", errors="replace")
        except ValueError:  # binascii.Error included
            return None, [NOT_BASE64]
    pieces.append(text)
    try:
        value = _parse(text.lstrip("\ufeff"))
    except RecursionError:
        return None, [TOO_DEEP]
    except ValueError:
        return None, [NOT_JSON]
    return flow.shape(value)


def _har(em, flow, path):
    """web.endpoint and web.payload-shape of the --har file: path ".", digest null (6.10). The file is not the
    target; its path is never stored."""
    try:
        data = safety.read_file(path, em.budget.limits["textBytes"], em.budget)
        text, replaced = safety.decode_text(data)
    except safety.Skip as e:
        em.skip(".", "error" if e.reason == safety.MISSING else e.reason)
        em.note(f"the HAR file was not read ({e.reason})", force=True)
        return
    pieces = []
    requests = _Requests()
    finished = False
    try:
        try:
            doc = _parse(text)
        except RecursionError:
            em.skip(".", "depth", "the HAR file is nested too deep and was not read")
            finished = True
            return
        except ValueError:
            doc = None
        log = _obj(doc).get("log")
        entries = _obj(log).get("entries")
        if not isinstance(entries, list):
            em.skip(".", "malformed", "the HAR file has no log.entries list and was not read")
            finished = True
            return
        for i, entry in enumerate(entries):
            em.budget.check_time()
            _har_entry(em, flow, i, entry, requests, pieces)
        finished = True
    finally:
        try:
            _secrets(em, text, pieces, None, "the HAR file")
        finally:
            lims = ([safety.UTF8_NOTE] if replaced else []) + ([] if finished else [STOPPED]) \
                + ([SOME_LEFT] if requests.left else []) + ([MANY_VALUES] if flow.many else [])
            requests.emit(em, None, "partial" if lims else "complete", lims)


def _har_entry(em, flow, i, entry, requests, pieces):
    request, response = _obj(entry).get("request"), _obj(entry).get("response")
    if not (isinstance(request, dict) and isinstance(response, dict) and _method(request.get("method"))
            and isinstance(request.get("url"), str)):
        em.skip(f"log.entries[{i}]", "malformed")
        em.note("HAR entries that are not a request and a response were skipped")
        requests.left += 1
        return
    unnamed, swapped = flow.unnamed, flow.swapped
    target = flow.url(request["url"])
    if target is None:
        flow.counts["other"] += 1
    if not target:
        requests.left += target == ""  # a URL that could not be read; another scheme is not a request of the app
        return
    bare = {unquote_plus(p) for p in urlsplit(safety.clean_text(request["url"])).query.split("&") if p and "=" not in p}
    listed = request.get("queryString")
    names = set()
    for q in listed if isinstance(listed, list) else []:
        name = _obj(q).get("name")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(_obj(q).get("value"), str) or name in bare:
            flow.counts["values"] += 1
            flow.unnamed += 1
            continue
        name = flow.query_name(name)
        if name:
            names.add(name)
    status = response.get("status")
    key = requests.add(request["method"], (target[0], target[1], names), status)
    if flow.unnamed > unnamed:
        requests.endpoints[key]["limitations"][NO_QUERY] = None
    if flow.swapped > swapped:
        requests.endpoints[key]["limitations"][TYPED_PART] = None
    post, content = _obj(request.get("postData")), _obj(response.get("content"))
    for side, container, encoded in (("request", post, False),
                                     ("response", content, content.get("encoding") == "base64")):
        mime = _mime(container.get("mimeType"))
        if mime is None:
            continue
        # searched as written: a key's shape may need its capitals
        if safety.scrub(container["mimeType"].split(";", 1)[0])[1]:
            flow.counts["secrets"] += 1
        elif flow.holds_typed(mime):
            flow.counts["typed"] += 1
        else:
            requests.endpoints[key][side].add(mime)
        if mime != "application/json" and not mime.endswith("+json"):
            continue
        shape, lims = _body(flow, container, encoded, pieces)
        if shape is None:
            for x in lims:
                flow.counts["bodies"] += 1
                requests.endpoints[key]["limitations"][x] = None
            continue
        requests.shaped(key, side, shape, lims, status)


# ------------------------------------------------------------------------------------------------ the command

def _bad_capture(root, why):
    return BlueprintError("bad-capture", f"not a capture file: {why}; nothing was stored",
                          next=core.run_hint(root, "study capture --template", "commands/study"))


def _check(root, path):
    """bad-capture unless the file at path is a capture (6.10). Nothing there and a link are the engine's to say."""
    if not os.path.lexists(path) or safety.is_link(path):
        return
    if not Path(path).is_file():
        raise _bad_capture(root, "it is not a file")
    try:
        data = safety.read_file(path, safety.LIMITS["captureBytes"], safety.Budget())
    except safety.Skip as e:
        why = "it is over 5 MiB" if e.reason == "too-large" else f"it cannot be read ({e.reason})"
        raise _bad_capture(root, why) from None
    try:
        _document(data)
    except ValueError as e:
        raise _bad_capture(root, str(e)) from None


def _check_har(path):
    if not os.path.lexists(path):
        raise BlueprintError("target-not-found", "nothing exists at the --har path given",
                             next=f"{core.AGAIN} with the path of a HAR file that exists")
    if safety.is_link(path) or not Path(path).is_file():
        raise BlueprintError("target-unsupported", "--har takes a regular file; links are never followed",
                             next=f"{core.AGAIN} with the HAR file itself")


def command(sub, args, root):
    """`study capture` (7.2)."""
    if args.template:
        lines = list(TEMPLATE_PROCEDURE) + ["", json.dumps(SKELETON, indent=2)]
        core.emit(args, args.cmd, {"procedure": list(TEMPLATE_PROCEDURE), "skeleton": SKELETON}, lines)
        return 0
    if args.path is None:
        raise BlueprintError("usage", "give the capture file, or --template for the procedure", code=64,
                             next=core.run_hint(root, "study capture --template", "commands/study"))
    # nothing of the app is looked at before the user has said it may be analysed
    engine.authorize("capture", False, False, args.authorization, args.own, root)
    _check(root, args.path)
    if args.har is not None:
        _check_har(args.har)
    study = engine.run_study(root, "capture", args.path, study_id=args.id, authorization=args.authorization,
                             own=args.own, lanes=[_LANE], opts={"har": args.har})
    cov, counts = study["coverage"], study["counts"]
    skipped = sum(cov["skipped"].values())
    line = (f"Studied {study['target']['name']} (capture): {counts['evidence']} evidence records, {skipped} skipped, "
            f"{counts['secrets']} secrets redacted.")
    if cov["truncated"]:
        line += f" Stopped by the {cov['stoppedBy']}: what was read before is kept."
    lines = [line + " Next: " + core.run_hint(root, f"study synth {study['id']}", "commands/study")]
    if not study["target"]["own"]:
        lines.append("Not committed: remove .gitignore in the study folder to share it.")
    core.emit(args, args.cmd, {"study": study}, lines)
    return 0


class _Lane:
    """This module as the engine takes it (it holds LANE, KINDS, detect and run)."""
    LANE, KINDS, FORMATS = LANE, KINDS, FORMATS
    detect = staticmethod(detect)
    run = staticmethod(run)


_LANE = _Lane()
