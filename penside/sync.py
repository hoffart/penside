"""One sync run: tablet -> cache -> fresh notes/ tree -> atomic-ish swap -> STATUS.md."""

from __future__ import annotations

import fcntl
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
LEGACY_MARKER = ".remarkdown-mirror"  # written before the rename to penside
LEGACY_MARKER_CONTENT = b"remarkdown notes v1\n"
STATUS_HEADERS = (b"# penside sync status\n", b"# remarkdown sync status\n")
CACHE_MARKER = ".penside-cache"
CACHE_MARKER_CONTENT = b"penside cache v1\n"
LEGACY_CACHE_MARKER = ".remarkdown-cache"
LEGACY_CACHE_MARKER_CONTENT = b"remarkdown cache v1\n"


class UnsafeOutput(Exception):
    """A reserved output path may contain unrelated files."""


def _check_mirror(path: Path) -> None:
    if not path.is_symlink():
        if not path.exists():
            return
        for name, content in ((MARKER, MARKER_CONTENT), (LEGACY_MARKER, LEGACY_MARKER_CONTENT)):
            marker = path / name
            if path.is_dir() and not marker.is_symlink() and marker.is_file() and marker.read_bytes() == content:
                return
    raise UnsafeOutput(f"Refusing to replace unverified mirror {path}. Move it aside or choose a new output_dir.")


def _check_status(path: Path) -> None:
    if not path.is_symlink():
        if not path.exists():
            return
        if path.is_file():
            with path.open("rb") as status:
                if status.readline(100) in STATUS_HEADERS:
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
    failed = sum(p.note.startswith("OCR failed") for p in images)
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
        legacy = cache / LEGACY_CACHE_MARKER
        if not any(cache.iterdir()):
            with marker.open("xb") as file:
                file.write(CACHE_MARKER_CONTENT)
        elif (not marker.exists() and not marker.is_symlink() and not legacy.is_symlink() and legacy.is_file()
                and legacy.read_bytes() == LEGACY_CACHE_MARKER_CONTENT):
            legacy.rename(marker)
            marker.write_bytes(CACHE_MARKER_CONTENT)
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
        summary = _sync(cfg, source, do_ocr)
        attempt.update(result="ok", host=source.host)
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


def _sync(cfg: Config, source, do_ocr: bool) -> dict:
    source.connect()
    scratch = cfg.cache_dir / "metadata-scratch"
    try:
        metadata = source.list_metadata(scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # holds out-of-scope titles; don't keep
    if not metadata:
        raise DeviceError("tablet returned no metadata at all; refusing to treat as empty")
    docs, empty_folders = resolve(metadata, cfg.folders or None)

    log.info("connected via %s; %d documents in scope (%s)", source.host, len(docs), scope_label(cfg))

    derived_root = cfg.cache_dir / "derived"
    raw_root = cfg.cache_dir / "raw"
    changed = 0
    width = len(str(len(docs)))
    for i, doc in enumerate(docs, start=1):
        check_uuid(doc.uuid)
        started = time.monotonic()
        dest = derived_root / doc.uuid
        stamp = {"last_modified": doc.last_modified, "converter": convert.CONVERTER_VERSION, "ocr": do_ocr,
                 "languages": cfg.languages, "ocr_engine": cfg.ocr_engine}
        stamp_file = dest / "stamp.json"
        if stamp_file.exists() and json.loads(stamp_file.read_text()) == stamp and (dest / "derived.json").exists():
            if log.isEnabledFor(logging.INFO):
                _log_doc(i, width, len(docs), "cached", doc, convert.Derived.load(dest / "derived.json"), None, do_ocr)
            continue
        status = "updated" if dest.exists() else "new"
        changed += 1
        raw = raw_root / doc.uuid
        shutil.rmtree(raw, ignore_errors=True)
        source.fetch_doc(doc.uuid, raw)
        tmp = derived_root / f".{doc.uuid}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        d = convert.convert(raw, doc.uuid, tmp, cfg.languages, do_ocr=do_ocr,
                            title=" / ".join(doc.folder + [doc.name]), engine=cfg.ocr_engine)
        (tmp / "stamp.json").write_text(json.dumps(stamp))
        shutil.rmtree(dest, ignore_errors=True)
        tmp.rename(dest)
        shutil.rmtree(raw, ignore_errors=True)  # no native copies kept
        _log_doc(i, width, len(docs), status, doc, d, time.monotonic() - started, do_ocr)

    # Build a fresh notes tree.
    out = cfg.output_dir
    out.mkdir(parents=True, exist_ok=True)
    build = out / ".notes.building"
    _check_mirror(build)
    if build.exists():
        shutil.rmtree(build)
    build.mkdir()
    (build / MARKER).write_bytes(MARKER_CONTENT)
    # Reserve folder paths so a document named like a sibling folder can't merge into it.
    used: set[str] = set()
    for parts in [d.folder for d in docs] + empty_folders:
        for i in range(1, len(parts) + 1):
            used.add(str(Path(*[safe_name(p) for p in parts[:i]])).casefold())
    index = ["# Notes index", "", scope_label(cfg), ""]
    pages_total = 0
    for doc in docs:
        d = convert.Derived.load(derived_root / doc.uuid / "derived.json")
        rel = Path(*[safe_name(p) for p in doc.folder], safe_name(doc.name)) if doc.folder else Path(safe_name(doc.name))
        if str(rel).casefold() in used:
            rel = rel.with_name(f"{rel.name}--{doc.uuid[:8]}")
        used.add(str(rel).casefold())
        target = build / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(derived_root / doc.uuid, target,
                        ignore=shutil.ignore_patterns("stamp.json", "derived.json"))
        (target / "note.md").write_text(convert.note_markdown(doc.name, doc.folder, doc.uuid, doc.last_modified, d))
        pages_total += len(d.pages)
        link = f"{rel.as_posix()}/note.md".replace("<", "%3C").replace(">", "%3E")
        index.append(f"- [{' / '.join(doc.folder + [doc.name])}](<{link}>) — {len(d.pages)} page(s)")  # <…>: paths may contain spaces
    for folder in empty_folders:
        index.append(f"- {' / '.join(folder)} (empty folder)")
    (build / "INDEX.md").write_text("\n".join(index) + "\n")

    # Swap into place; the old tree survives until the new one is complete.
    live, old = out / "notes", out / ".notes.old"
    _check_mirror(live)
    _check_mirror(old)
    _check_mirror(build)
    if old.exists() and not live.exists():
        old.rename(live)
    if old.exists():
        shutil.rmtree(old)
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

    # Drop cached renderings of documents no longer in scope.
    keep = {d.uuid for d in docs}
    removed = 0
    if derived_root.exists():
        for p in derived_root.iterdir():
            if p.name not in keep:
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
    return {"documents": len(docs), "pages": pages_total, "changed": changed, "removed": removed}
