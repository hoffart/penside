"""One sync run: tablet -> cache -> fresh notes/ tree -> atomic-ish swap -> STATUS.md."""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from . import convert
from .config import Config
from .device import DeviceError, Offline, check_uuid
from .tree import ScopeError, resolve

log = logging.getLogger(__name__)

MARKER = ".penside-mirror"
MARKER_CONTENT = b"penside notes v1\n"
STATUS_HEADER = b"# penside sync status\n"
CACHE_MARKER = ".penside-cache"
CACHE_MARKER_CONTENT = b"penside cache v1\n"
LOG_HINT = "~/Library/Logs/penside.log"
RETRY_BASE = 300        # seconds before retrying a document that failed; doubles per attempt
RETRY_MAX = 6 * 3600
NOTES_FORMAT = 1        # bump when the layout of the notes tree changes, to force a rebuild
CLONE_NOFOLLOW = 0x0001
RENAME_SWAP = 0x0002


class UnsafeOutput(Exception):
    """A reserved output path may contain unrelated files."""


def _check_mirror(path: Path) -> None:
    if not path.is_symlink():
        if not path.exists():
            return
        marker = path / MARKER
        if path.is_dir() and not marker.is_symlink() and marker.is_file() and marker.read_bytes() == MARKER_CONTENT:
            return
    raise UnsafeOutput(f"Refusing to replace unverified mirror {path}. Move it aside or choose a new output_dir.")


def _check_status(path: Path) -> None:
    if not path.is_symlink():
        if not path.exists():
            return
        if path.is_file():
            with path.open("rb") as status:
                if status.readline(100) == STATUS_HEADER:
                    return
    raise UnsafeOutput(f"Refusing to overwrite {path}. Move it aside or choose a new output_dir.")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def safe_name(name: str, limit: int = 100) -> str:
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r"[\x00-\x1f\x7f/:\\]", "_", name).strip().lstrip(".")
    return (name[:limit].rstrip() or "untitled")


def scope_label(cfg: Config) -> str:
    if not cfg.folders:
        return "Mirrored: entire library"
    return "Mirrored folders: " + ", ".join(" / ".join(f) for f in cfg.folders)


# --- state / status -------------------------------------------------------

def load_state(cfg: Config) -> dict:
    try:
        return json.loads((cfg.cache_dir / "state.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(cfg: Config, state: dict, *, write_status: bool = True) -> None:
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = cfg.cache_dir / "state.json.tmp"
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(cfg.cache_dir / "state.json")
    if write_status:
        write_status_md(cfg, state)


def write_status_md(cfg: Config, state: dict) -> None:
    a, s = state.get("last_attempt", {}), state.get("last_success", {})
    lines = [
        "# penside sync status", "",
        f"- {scope_label(cfg)}",
        f"- Last successful sync: {s.get('time', 'never')}"
        + (f" via {s.get('host')} — {s.get('documents')} documents, {s.get('pages')} pages" if s else ""),
        f"- Last attempt: {a.get('time', 'never')} — {a.get('result', '-')}"
        + (f": {a['message']}" if a.get("message") else ""),
        *([f"- {s['skipped']} document(s) not mirrored: a folder above them is missing on the tablet "
           f"(names in {LOG_HINT})"] if s.get("skipped") else []),
        "",
        "Notes reflect the tablet as of the last successful sync. If that is old, tell the user the data may be stale.",
    ]
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    status = cfg.output_dir / "STATUS.md"
    _check_status(status)
    with tempfile.NamedTemporaryFile(dir=cfg.output_dir, delete=False) as tmp:
        tmp.write(("\n".join(lines) + "\n").encode())
    Path(tmp.name).replace(status)


def _ocr_status(d, do_ocr: bool) -> str:
    """e.g. "OCR 1,234 chars on 3/4 pages", "OCR off", "OCR no text", "OCR failed on 1 page"."""
    if not do_ocr:
        return "OCR off"
    images = [p for p in d.pages if p.image]
    if not images:
        return "OCR n/a (no ink pages)"
    failed = sum("OCR failed" in p.note for p in images)
    with_text = [p for p in images if p.ocr]
    chars = sum(len(t) for p in with_text for t in p.ocr)
    out = f"OCR {chars:,} chars on {len(with_text)}/{len(images)} pages" if with_text else "OCR no text"
    if failed:
        out += f", failed on {failed} page{'' if failed == 1 else 's'}"
    return out


def _log_doc(i: int, width: int, total: int, status: str, doc, d, seconds: float | None, do_ocr: bool) -> None:
    """One progress line per document (shown with `penside sync -v`)."""
    rendered = sum(p.status == "rendered" for p in d.pages)
    errors = sum(p.status == "error" for p in d.pages)
    n = len(d.pages)
    parts = [f"{n} page{'' if n == 1 else 's'}", f"{rendered} rendered"]
    if errors:
        parts.append(f"{errors} could not render")
    warned = sum(bool(p.warnings) for p in d.pages)
    if warned:
        parts.append(f"{warned} with reader warnings")
    parts.append(_ocr_status(d, do_ocr))
    if d.error:
        parts.append(f"error: {d.error}")
    if seconds is not None:
        parts.append(f"{seconds:.1f}s")
    log.info("[%*d/%d] %-7s %s — %s", width, i, total, status, " / ".join(doc.folder + [doc.name]), ", ".join(parts))


# --- main -----------------------------------------------------------------

def run(cfg: Config, source, do_ocr: bool = True) -> dict:
    """Run one sync. Returns the state dict. Raises nothing for offline/device errors."""
    cache = cfg.cache_dir
    cache.mkdir(parents=True, exist_ok=True)
    unsafe = f"Refusing unverified cache {cache}. Move the old cache aside or configure an empty cache_dir."
    if cache.is_symlink():
        return {"last_attempt": {"time": _now(), "result": "error", "message": unsafe}}
    fd = os.open(cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("another sync is running; skipping")
            return load_state(cfg)
        marker = cache / CACHE_MARKER
        if not any(cache.iterdir()):
            with marker.open("xb") as file:
                file.write(CACHE_MARKER_CONTENT)
        if (marker.is_symlink() or not marker.is_file() or marker.read_bytes() != CACHE_MARKER_CONTENT
                or any(p.is_symlink() for p in cache.iterdir())):
            return {"last_attempt": {"time": _now(), "result": "error", "message": unsafe}}
        return _run_locked(cfg, source, do_ocr)
    finally:
        os.close(fd)


def _run_locked(cfg: Config, source, do_ocr: bool) -> dict:
    state = load_state(cfg)
    started = time.monotonic()
    attempt = {"time": _now()}
    write_status = True
    try:
        _check_status(cfg.output_dir / "STATUS.md")
        for name in ("notes", ".notes.building", ".notes.old"):
            _check_mirror(cfg.output_dir / name)
        summary, failures = _sync(cfg, source, do_ocr, state)
        attempt.update(result="ok", host=source.host)
        if failures:
            more = f"; and {len(failures) - 3} more" if len(failures) > 3 else ""
            attempt.update(result="partial", message=f"{len(failures)} document(s) not updated: "
                           + "; ".join(failures[:3]) + more)
        state["last_success"] = {"time": attempt["time"], "host": source.host, **summary,
                                 "seconds": round(time.monotonic() - started, 1)}
    except UnsafeOutput as e:
        write_status = False
        attempt.update(result="error", message=str(e))
    except Offline as e:
        attempt.update(result="offline", message=str(e))
    except (DeviceError, ScopeError) as e:
        attempt.update(result="error", message=str(e))
    except Exception as e:  # keep the old view on anything unexpected
        log.exception("sync failed")
        attempt.update(result="error", message=f"{type(e).__name__}: {e}")
    state["last_attempt"] = attempt
    save_state(cfg, state, write_status=write_status)
    return state


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def _prune(derived_root: Path, docs) -> int:
    """Drop cached renderings of documents no longer in scope; return how many."""
    keep = {d.uuid for d in docs}
    removed = 0
    if derived_root.exists():
        for p in derived_root.iterdir():
            if p.name not in keep:
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
    return removed


def _tree_signature(root: Path) -> str:
    """Hash of every path, size and mtime in the mirror, to notice files edited, added or removed
    since it was published (Finder's .DS_Store files aside)."""
    entries = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        rel = os.path.relpath(dirpath, root)
        for name in sorted(dirnames):
            entries.append((os.path.join(rel, name), "d"))
        for name in sorted(filenames):
            if name == ".DS_Store":
                continue
            st = os.lstat(os.path.join(dirpath, name))
            entries.append((os.path.join(rel, name), st.st_mode, st.st_size, st.st_mtime_ns))
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()


_libc = None


def _libc_call(name: str, *args) -> None:
    """Call a macOS libc function taking (path, path, flags); raise OSError on failure."""
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(_libc, name)
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    if fn(os.fsencode(args[0]), os.fsencode(args[1]), args[2]) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(args[1]))


def _clonefile(src: Path, dst: Path) -> None:
    """APFS copy-on-write clone of a file or a whole directory tree (macOS clonefile(2))."""
    _libc_call("clonefile", src, dst, CLONE_NOFOLLOW)


def _swap_dirs(a: Path, b: Path) -> bool:
    """Exchange two directories in one step (macOS renamex_np with RENAME_SWAP); False if unsupported."""
    try:
        _libc_call("renamex_np", a, b, RENAME_SWAP)
        return True
    except (OSError, AttributeError):
        return False


def _clone_tree(src: Path, dst: Path) -> None:
    """Copy src to dst cheaply: a clone shares the cache's blocks until either side changes,
    so it takes no extra space and editing the mirror can't change the cache."""
    try:
        _clonefile(src, dst)
    except (OSError, AttributeError):  # another volume, not APFS, not macOS
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst)


def _set_mtimes(target: Path, last_modified: str) -> None:
    """Give a notebook's files the time it was last changed on the tablet, so `ls -t` and
    `find -newer` show what was written recently."""
    if not str(last_modified).isdigit():
        return
    t = int(last_modified) / 1000
    for p in sorted(target.rglob("*"), reverse=True):  # files before their directories
        os.utime(p, (t, t), follow_symlinks=False)
    os.utime(target, (t, t))


def _stamp_current(stamp_file: Path, stamp: dict, derived: Path) -> bool:
    """Whether a cached rendering matches the wanted stamp, or is from an older converter whose
    output is still valid for this document (then its stamp is updated, so this is checked once)."""
    try:
        old = json.loads(stamp_file.read_text())
    except (OSError, ValueError):
        return False
    if old == stamp:
        return True
    valid = convert.STILL_VALID.get(old.get("converter"))
    if valid is None or {**old, "converter": stamp["converter"]} != stamp:
        return False
    if not valid(convert.Derived.load(derived)):
        return False
    stamp_file.write_text(json.dumps(stamp))
    return True


def _keep_failed(dest: Path) -> None:
    """Keep the last good rendering of a document that failed; without one, leave an empty placeholder
    (no stamp.json, so it is retried)."""
    if not (dest / "derived.json").exists():
        dest.mkdir(parents=True, exist_ok=True)
        convert.Derived("unknown", None, []).save(dest / "derived.json")


def _local_time(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds).astimezone().isoformat(timespec="seconds")


def _failure_warning(dest: Path, last_modified: str, error: str) -> tuple[str, str]:
    """(lastModified to show, warning) for a document that could not be updated this sync."""
    try:
        old = json.loads((dest / "stamp.json").read_text())["last_modified"]
    except (OSError, ValueError, KeyError):
        return last_modified, f"Could not fetch this document from the tablet ({error}). It will be retried on a later sync."
    when = _local_time(int(old) / 1000) if str(old).isdigit() else old
    return old, (f"Could not update this document from the tablet ({error}). "
                 f"Showing the version from {when}; it may be out of date.")


def _sync(cfg: Config, source, do_ocr: bool, state: dict) -> tuple[dict, list[str]]:
    source.connect()
    scratch = cfg.cache_dir / "metadata-scratch"
    try:
        metadata = source.list_metadata(scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # holds out-of-scope titles; don't keep
    if not metadata:
        raise DeviceError("tablet returned no metadata at all; refusing to treat as empty")
    skipped: list = []
    unmatched: list = []
    docs, empty_folders = resolve(metadata, cfg.folders or None, skipped, cfg.exclude, unmatched)
    for path in unmatched:
        log.warning("excluded folder %r not found on the tablet; if it was renamed, its notes are now mirrored",
                    "/".join(path))
    for doc in skipped:
        log.warning("%s [%s]: not mirrored: a folder above it is missing on the tablet", doc.name, doc.uuid[:8])

    log.info("connected via %s; %d documents in scope (%s)", source.host, len(docs), scope_label(cfg))

    derived_root = cfg.cache_dir / "derived"
    raw_root = cfg.cache_dir / "raw"
    failed = state.setdefault("failed", {})
    for uuid in [u for u in failed if u not in {d.uuid for d in docs}]:
        del failed[uuid]
    problems: dict[str, str] = {}  # uuid -> error, for documents not updated this sync
    changed = 0
    width = len(str(len(docs)))
    for i, doc in enumerate(docs, start=1):
        check_uuid(doc.uuid)
        started = time.monotonic()
        dest = derived_root / doc.uuid
        stamp = {"last_modified": doc.last_modified, "converter": convert.CONVERTER_VERSION, "ocr": do_ocr,
                 "languages": cfg.languages, "ocr_engine": cfg.ocr_engine}
        stamp_file = dest / "stamp.json"
        if (dest / "derived.json").exists() and _stamp_current(stamp_file, stamp, dest / "derived.json"):
            failed.pop(doc.uuid, None)
            if log.isEnabledFor(logging.INFO):
                _log_doc(i, width, len(docs), "cached", doc, convert.Derived.load(dest / "derived.json"), None, do_ocr)
            continue
        label = " / ".join(doc.folder + [doc.name])
        entry = failed.get(doc.uuid)
        if entry and entry.get("last_modified") != doc.last_modified:
            del failed[doc.uuid]  # changed on the tablet since: start over
            entry = None
        if entry and time.time() < entry.get("next_try", 0):
            _keep_failed(dest)
            problems[doc.uuid] = entry["error"]
            log.warning("%s [%s]: not updated, retrying after %s: %s", label, doc.uuid[:8],
                        _local_time(entry["next_try"]), entry["error"])
            continue
        status = "updated" if dest.exists() else "new"
        raw = raw_root / doc.uuid
        tmp = derived_root / f".{doc.uuid}.tmp"
        try:
            shutil.rmtree(raw, ignore_errors=True)
            source.fetch_doc(doc.uuid, raw)
            shutil.rmtree(tmp, ignore_errors=True)
            d = convert.convert(raw, doc.uuid, tmp, cfg.languages, do_ocr=do_ocr, title=label, engine=cfg.ocr_engine)
            (tmp / "stamp.json").write_text(json.dumps(stamp))
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
        except Offline:
            raise
        except Exception as e:  # one bad document must not block the rest of the mirror
            shutil.rmtree(tmp, ignore_errors=True)
            error = f"{type(e).__name__}: {e}"[:200]
            attempts = (entry or {}).get("attempts", 0) + 1
            failed[doc.uuid] = {"last_modified": doc.last_modified, "attempts": attempts, "error": error,
                                "next_try": time.time() + min(RETRY_BASE * 2 ** (attempts - 1), RETRY_MAX)}
            _keep_failed(dest)
            problems[doc.uuid] = error
            log.warning("%s [%s]: could not update (attempt %d, at %s): %s",
                        label, doc.uuid[:8], attempts, convert.where(e), error)
            continue
        finally:
            shutil.rmtree(raw, ignore_errors=True)  # no native copies kept
        failed.pop(doc.uuid, None)
        changed += 1
        _log_doc(i, width, len(docs), status, doc, d, time.monotonic() - started, do_ocr)

    # Plan the notes tree: where each document goes and what its note.md says.
    # Reserve folder paths so a document named like a sibling folder can't merge into it.
    used: set[str] = set()
    for parts in [d.folder for d in docs] + empty_folders:
        for i in range(1, len(parts) + 1):
            used.add(str(Path(*[safe_name(p) for p in parts[:i]])).casefold())
    index = ["# Notes index", "", scope_label(cfg), ""]
    pages_total = 0
    failures: list[str] = []
    planned = []  # (doc, rel, note.md text, lastModified shown)
    for doc in docs:
        d = convert.Derived.load(derived_root / doc.uuid / "derived.json")
        rel = Path(*[safe_name(p) for p in doc.folder], safe_name(doc.name)) if doc.folder else Path(safe_name(doc.name))
        if str(rel).casefold() in used:
            rel = rel.with_name(f"{rel.name}--{doc.uuid[:8]}")
        used.add(str(rel).casefold())
        last_modified, warning = doc.last_modified, ""
        if doc.uuid in problems:
            last_modified, warning = _failure_warning(derived_root / doc.uuid, doc.last_modified, problems[doc.uuid])
            failures.append(f"{' / '.join(doc.folder + [doc.name])} ({problems[doc.uuid]})")
        note = convert.note_markdown(doc.name, doc.folder, doc.uuid, last_modified, d, warning=warning)
        planned.append((doc, rel, note, last_modified))
        pages_total += len(d.pages)
        link = f"{rel.as_posix()}/note.md".replace("<", "%3C").replace(">", "%3E")
        index.append(f"- [{' / '.join(doc.folder + [doc.name])}](<{link}>) — {len(d.pages)} page(s)")  # <…>: paths may contain spaces
    for folder in empty_folders:
        index.append(f"- {' / '.join(folder)} (empty folder)")

    # The published tree is fully determined by the plan plus each document's rendering (its stamp).
    fingerprint = hashlib.sha256(json.dumps([
        NOTES_FORMAT, index,
        [(doc.uuid, str(rel), note, _read_text(derived_root / doc.uuid / "stamp.json"))
         for doc, rel, note, _ in planned],
    ]).encode()).hexdigest()
    out = cfg.output_dir
    live = out / "notes"
    _check_mirror(live)
    summary = {"documents": len(docs), "pages": pages_total, "changed": changed, "failed": len(failures),
               "skipped": len(skipped)}
    published = state.get("published") or {}
    if (published.get("fingerprint") == fingerprint and live.is_dir()
            and published.get("tree") == _tree_signature(live)):
        summary.update(removed=_prune(derived_root, docs), rebuilt=False)
        return summary, failures

    # Build a fresh notes tree.
    out.mkdir(parents=True, exist_ok=True)
    build = out / ".notes.building"
    _check_mirror(build)
    if build.exists():
        shutil.rmtree(build)
    build.mkdir()
    (build / MARKER).write_bytes(MARKER_CONTENT)
    for doc, rel, note, last_modified in planned:
        target = build / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        _clone_tree(derived_root / doc.uuid, target)
        for name in ("stamp.json", "derived.json"):
            (target / name).unlink(missing_ok=True)
        (target / "note.md").write_text(note)
        _set_mtimes(target, last_modified)
    (build / "INDEX.md").write_text("\n".join(index) + "\n")

    # Swap into place; the old tree survives until the new one is complete.
    old = out / ".notes.old"
    _check_mirror(live)
    _check_mirror(old)
    _check_mirror(build)
    if old.exists() and not live.exists():
        old.rename(live)
    if old.exists():
        shutil.rmtree(old)
    if live.exists() and _swap_dirs(build, live):  # atomic: readers never find notes/ missing
        _check_mirror(build)  # now the previous tree
        shutil.rmtree(build)
    else:  # no live tree yet, or a volume without atomic swap
        if live.exists():
            live.rename(old)
        try:
            build.rename(live)
        except OSError:
            if old.exists() and not live.exists():
                old.rename(live)
            raise
        _check_mirror(old)
        if old.exists():
            shutil.rmtree(old)

    state["published"] = {"fingerprint": fingerprint, "tree": _tree_signature(live)}
    summary.update(removed=_prune(derived_root, docs), rebuilt=True)
    return summary, failures
