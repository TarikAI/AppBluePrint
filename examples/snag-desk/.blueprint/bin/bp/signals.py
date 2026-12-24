"""signals: automatic loop signals (contract 9.4, maintainers/SPEC.md "Automatic signals").

`record(root, signal, code)` appends one friction record to the local store (`friction.jsonl`) when a guard
refuses a write or a verify command fails. The record holds a fixed code, the signal name and the project's
fingerprint, nothing else: no path, no file name, no command, no roster id, no project name.

Rules this module keeps:
- It never raises and never prints. A full disk, a read-only or missing store, a store or file that is a link, a
  damaged stamp file and a second process writing at once all end in "nothing recorded".
- `APP_BLUEPRINT_NO_CAPTURE=1` turns it off before anything is looked at: no file, no folder.
- At most one record per (projectId, code) per hour, across processes. The stamp file
  `$APP_BLUEPRINT_HOME/signals-stamp.json` is read and rewritten holding an OS lock on `signals-stamp.lock`
  (`msvcrt` on Windows, `flock` elsewhere: a process that dies never leaves it held). When the lock cannot be taken
  within a fraction of a second, or the stamp cannot be rewritten, nothing is recorded (fail closed).
- The stamp is written before the record is appended, so a failure in between loses one record rather than letting
  the limit be bypassed. Both happen under the lock: appends from two processes are not atomic on Windows.
- Only the store's own files are written, atomically (a unique temp name, then a replace) or as one whole-line
  append, and never through a link.

Domain module: imports only `version`, `core` and `learn`, never the registry (contract 1.2). Called through
`registry.signal` by `commands.progress`.
"""
import datetime as _dt
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import time
from pathlib import Path

from bp import learn
from bp.version import TOOL_VERSION

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

SIGNALS = ("guard", "verify")
CODES = {"guard": ("guard-unplanned", "guard-wrong-owner", "guard-protected"),
         "verify": ("verify-fail", "verify-timeout", "verify-error")}
STAMP_FILE = "signals-stamp.json"
LOCK_FILE = "signals-stamp.lock"
FRICTION_FILE = "friction.jsonl"
WINDOW_SECONDS = 3600  # one record per (projectId, code) per hour
SKEW_SECONDS = 300  # a stamp this far ahead of the clock is a hand edit or a clock jump, not "recorded just now"
MAX_STAMP_BYTES = 64 * 1024
MAX_STAMP_ENTRIES = 200
LOCK_WAIT_SECONDS = 0.25
_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: a Windows link or junction
_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CEILING_DIRECTORIES", "GIT_CONFIG_COUNT",
            "GIT_CONFIG_PARAMETERS")  # with any of these set, only git can say which config applies

_RX_KEY = re.compile(r"[0-9a-f]{12}:[a-z][a-z0-9-]{0,40}")
_RX_AT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
_RX_PID = re.compile(r"[0-9a-f]{12}")


def record(root, signal, code):
    """Write one rate-limited friction record for a guard or verify signal. Returns the record id, or None when
    nothing was written. Never raises."""
    try:
        return _record(root, signal, code)
    except Exception:  # noqa: BLE001 - a signal must never change a command's outcome
        return None


def _record(root, signal, code):
    if not isinstance(signal, str) or signal not in SIGNALS:  # whole values only
        return None
    if not isinstance(code, str) or code not in CODES[signal]:
        return None
    if not learn.capture_on():  # first: with capture off nothing is read, created or written
        return None
    if learn.redact(code, root) != code:  # what is stored goes through the tool's redaction; a code never changes
        return None
    pid = project_id(Path(root))
    if pid is None or not _RX_PID.fullmatch(pid):
        return None
    store = learn.store_dir()
    if not _store_ready(store):
        return None
    key = f"{pid}:{code}"
    now = time.time()
    if _limited(store / STAMP_FILE, key, now):  # the common repeat: one read, no lock, nothing written
        return None
    lock = _take_lock(store)
    if lock is None:
        return None
    try:
        if _stamp(store, key, now) != "record":
            return None
        rec = {"id": secrets.token_hex(6), "at": _iso(now), "tool": TOOL_VERSION, "codes": {code: 1},
               "signal": signal, "projectId": pid}
        # under the lock: on Windows O_APPEND is a seek and then a write, so two appends at once can lose a line
        return rec["id"] if _append_line(store / FRICTION_FILE, json.dumps(rec, ensure_ascii=False)) else None
    finally:
        _drop_lock(lock)


def _iso(t):
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_at(text):
    """Seconds since the epoch, or None for anything that is not exactly `YYYY-MM-DDTHH:MM:SSZ` (parsed by hand:
    `strptime` costs several milliseconds on its first use in a process)."""
    if not isinstance(text, str) or not _RX_AT.fullmatch(text):
        return None
    try:
        y, mo, d, h, mi, sec = (int(x) for x in re.findall(r"\d+", text))
        return _dt.datetime(y, mo, d, h, mi, sec, tzinfo=_dt.timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


# ----------------------------------------------------------------------------- the project's fingerprint

def project_id(root):
    """The projectId the tool's own friction uses (`learn.project_ident`), computed without starting git for the
    usual layouts: the repository's `config` file is read directly. Anything unusual (an include, an escape, a
    quoted value) falls back to `learn.project_ident`, which asks git (two processes when there is a remote). None
    when `root` holds no plan."""
    if not (root / ".blueprint" / "blueprint.json").exists():
        return None
    ident = _fast_identity(root)
    if ident is None:
        pid, _name = learn.project_ident(root)
        return pid
    return hashlib.sha256(("app-blueprint:" + ident).encode("utf-8")).hexdigest()[:12]


def _git_entry(root):
    """(top folder, .git entry) of the repository holding root, or None."""
    here = Path(os.path.realpath(root))
    for d in (here, *here.parents):
        entry = d / ".git"
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode) and (entry / "HEAD").is_file():
            return d, entry
        return None  # a link, or a .git folder git would skip: ask git
    return "", None


def _config_path(entry):
    if entry.is_dir():
        return entry / "config"
    try:
        text = entry.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.fullmatch(r"gitdir:[ \t]*([^\r\n]+)\s*", text)
    if not m:
        return None
    gitdir = Path(m.group(1))
    if not gitdir.is_absolute():
        gitdir = entry.parent / gitdir
    common = gitdir / "commondir"
    if common.is_file():
        try:
            rel = common.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        gitdir = gitdir / rel if rel else gitdir
    return gitdir / "config"


def _origin_url(config):
    """The last `url` of `[remote "origin"]` in a git config file; '' when there is none; None when the file holds
    anything this reader does not handle (the caller then asks git)."""
    try:
        st = os.stat(config)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1_000_000:  # a pipe would hang the read
            return None
        text = Path(config).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError):
        return None
    if "worktreeconfig" in text.lower():  # config.worktree may override the url
        return None
    inside, url = False, ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            m = re.fullmatch(r'\[([A-Za-z0-9.-]+)(?:[ \t]+"([^"\\]*)")?\][ \t]*', line)
            if not m:
                return None
            name = m.group(1).lower()
            if name in ("include", "includeif") or name.startswith("remote."):  # also the old [remote.origin]
                return None
            inside = name == "remote" and m.group(2) == "origin"
            continue
        if inside:
            m = re.fullmatch(r"url[ \t]*=[ \t]*(.*)", line, re.I)
            if m:
                value = m.group(1).strip()
                if any(ch in value for ch in '"\\#;'):
                    return None
                url = value
    return url


def _fast_identity(root):
    """learn.project_identity(root), or None when it cannot be reproduced exactly without git."""
    if any(os.environ.get(name) for name in _GIT_ENV):
        return None
    found = _git_entry(root)
    if found is None:
        return None
    top, entry = found
    if entry is None:  # no repository: git prints nothing, so the identity is the path itself
        return str(Path(root).resolve())
    config = _config_path(entry)
    if config is None:
        return None
    url = _origin_url(config)
    if url is None:
        return None
    if not url:
        return str(Path(root).resolve())
    here = Path(os.path.realpath(root))
    try:
        rel = here.relative_to(top)
    except ValueError:
        return None
    prefix = "" if str(rel) == "." else rel.as_posix() + "/"
    u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", url.strip(), flags=re.I)
    u = re.sub(r"^[^@/]+@", "", u)
    u = re.sub(r"^([^/:]+):(?!\d)", r"\1/", u)
    u = re.sub(r"\.git$", "", u.rstrip("/")).lower()
    return u + "#" + prefix


# ----------------------------------------------------------------------------- store files

def _is_link(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _store_ready(store):
    """The store folder exists as a real folder (made when missing); a link in its place is refused."""
    try:
        st = os.lstat(store)
    except FileNotFoundError:
        store.mkdir(parents=True, exist_ok=True)
        st = os.lstat(store)
    return stat.S_ISDIR(st.st_mode) and not _is_link(st)


def _plain_or_missing(path):
    """True when `path` does not exist or is a regular file that is not a link."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    return stat.S_ISREG(st.st_mode) and not _is_link(st)


def _open_flags():
    return getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _try_lock(fd):
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)


def _take_lock(store):
    """The held lock (an fd), or None when the file is not a plain file, cannot be opened, or stays busy."""
    path = store / LOCK_FILE
    if not _plain_or_missing(path):
        return None
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _open_flags(), 0o600)
    except OSError:
        return None
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            _try_lock(fd)
            return fd
        except OSError as e:
            busy = (errno.EACCES, errno.EAGAIN, errno.EDEADLK, getattr(errno, "EWOULDBLOCK", errno.EAGAIN))
            if e.errno not in busy or time.monotonic() >= deadline:
                break
        time.sleep(0.002 + secrets.randbelow(6) / 1000)
    try:
        os.close(fd)
    except OSError:
        pass
    return None


def _drop_lock(fd):
    try:
        if fcntl is None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    try:
        os.close(fd)  # closing also releases a flock
    except OSError:
        pass


def _read_stamp(path):
    """{key: at} from the stamp file. A missing, unreadable, oversized or malformed file reads as empty (the file is
    then rewritten whole). Keys that are not `<12 hex>:<code>` are dropped; a value that is not a time is kept, so
    the caller treats it as a hand edit and fails closed."""
    try:
        fd = os.open(path, os.O_RDONLY | _open_flags())
    except OSError:
        return {}
    try:
        raw = os.read(fd, MAX_STAMP_BYTES + 1)
    except OSError:
        return {}
    finally:
        os.close(fd)
    if len(raw) > MAX_STAMP_BYTES:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if _RX_KEY.fullmatch(k)}  # a bad value is judged by _stamp


def _limited(path, key, now):
    """True when the stamp file already shows a record for `key` within the window (read without the lock: the
    file is only ever replaced whole, so a reader sees an old or a new copy). Anything else is decided under it."""
    if not _plain_or_missing(path):
        return True
    then = _parse_at(_read_stamp(path).get(key))
    return then is not None and -SKEW_SECONDS <= now - then < WINDOW_SECONDS


def _stamp(store, key, now):
    """Decide under the lock: "record" (the stamp was rewritten with `now`), or "skip" (limited, or nothing could
    be written). A limited call writes nothing."""
    path = store / STAMP_FILE
    if not _plain_or_missing(path):
        return "skip"
    stamps = _read_stamp(path)
    verdict = "record"
    if key in stamps:
        then = _parse_at(stamps[key])
        if then is None:  # a hand edit: in doubt record nothing, and put a valid time back
            verdict = "heal"
        elif now - then < -SKEW_SECONDS:  # far in the future: same
            verdict = "heal"
        elif now - then < WINDOW_SECONDS:
            return "skip"
    keep = {}
    for k, v in stamps.items():
        if k == key:
            continue
        t = _parse_at(v)
        if t is None or now - t < -SKEW_SECONDS:  # another code's hand edit: it must stay blocked, for an hour
            keep[k] = _iso(now)
        elif now - t < WINDOW_SECONDS:
            keep[k] = v
    if len(keep) >= MAX_STAMP_ENTRIES:  # keep the newest
        keep = dict(sorted(keep.items(), key=lambda kv: kv[1])[-(MAX_STAMP_ENTRIES - 1):])
    keep[key] = _iso(now)
    if not _write_atomic(path, json.dumps(keep, sort_keys=True)):
        return "skip"
    return "record" if verdict == "record" else "skip"


def _write_atomic(path, text):
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _open_flags(), 0o600)
        try:
            os.write(fd, text.encode("utf-8"))
        finally:
            os.close(fd)
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                return True
            except PermissionError:  # Windows: a reader has the old file open for a moment
                if attempt == 19:
                    raise
                time.sleep(0.003)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def _append_line(path, line):
    """One whole line appended with a single write; a file that lacks a final newline (a cut-short earlier line)
    gets one first, so the new record never joins it. A link, a folder or any other non-file is refused."""
    if not _plain_or_missing(path):
        return False
    data = (line + "\n").encode("utf-8")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | _open_flags(), 0o600)
    except OSError:
        return False
    try:
        size = os.fstat(fd).st_size
        if size:
            with open(path, "rb") as f:
                f.seek(size - 1)
                if f.read(1) not in (b"\n", b"\r"):
                    data = b"\n" + data
        return os.write(fd, data) == len(data)
    except OSError:
        return False
    finally:
        os.close(fd)
