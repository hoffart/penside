"""Convert one fetched document into page PNGs, text and an original PDF/EPUB copy."""

from __future__ import annotations

import io
import json
import logging
import shutil
import struct
import traceback
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

CONVERTER_VERSION = 6  # bump to force re-render of all cached documents
# Renderings by an older converter that are still valid, by version: v5 OCR'd typed text along with
# the handwriting, so only its documents without typed text are kept.
STILL_VALID = {5: lambda d: not any(p.typed for p in d.pages)}
RENDER_SCALE = 226 / 72  # rmc emits points; scale back to the tablet's native pixels


@dataclass
class Page:
    number: int
    page_id: str
    status: str            # rendered | blank | error
    image: str | None = None
    typed: list[str] = field(default_factory=list)
    ocr: list[str] = field(default_factory=list)
    note: str = ""
    warnings: list[str] = field(default_factory=list)  # reader/renderer warnings: page may be incomplete


@dataclass
class Derived:
    file_type: str          # notebook | pdf | epub | unknown
    original: str | None    # file name of copied PDF/EPUB
    pages: list[Page]
    error: str = ""

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1))

    @classmethod
    def load(cls, path: Path) -> "Derived":
        d = json.loads(path.read_text())
        d["pages"] = [Page(**p) for p in d["pages"]]
        return cls(**d)


def page_ids(content: dict) -> list[str]:
    """Visible pages in device order (firmware 3.x cPages, or legacy pages list)."""
    cpages = content.get("cPages")
    if isinstance(cpages, dict) and isinstance(cpages.get("pages"), list):
        pages = [
            p for p in cpages["pages"]
            if isinstance(p, dict) and p.get("id") and not (p.get("deleted") or {}).get("value")
        ]
        pages.sort(key=lambda p: str((p.get("idx") or {}).get("value", "")))
        return [p["id"] for p in pages]
    return [p for p in content.get("pages") or [] if isinstance(p, str)]


def typed_text(tree) -> list[str]:
    from rmscene import scene_items as si
    from rmscene.text import TextDocument

    if tree.root_text is None:
        return []
    prefix = {
        si.ParagraphStyle.BULLET: "- ",
        si.ParagraphStyle.BULLET2: "  - ",
        si.ParagraphStyle.HEADING: "**",
        si.ParagraphStyle.CHECKBOX: "- [ ] ",
        si.ParagraphStyle.CHECKBOX_CHECKED: "- [x] ",
    }
    lines = []
    for para in TextDocument.from_scene_item(tree.root_text).contents:
        text = str(para).strip()
        if text:
            lines.append(prefix.get(para.style.value, "") + text)
    return lines


LINES_HEADER = b"reMarkable .lines file, version="
V5_SIZE = (1404, 1872)        # native page size in pixels; v3/v5 coordinates are in this space
V5_ERASE_AREA = {8}           # selection-erase rectangles: not ink
V5_ERASER = {6}               # pixel eraser: painted white, as on the device
V5_HIGHLIGHTER = {5, 18}


def read_lines_v5(data: bytes) -> list[tuple[int, int, float, list[tuple[float, float, float]]]]:
    """Parse a v3/v5 .lines file into (pen, color, width, [(x, y, point_width)]) strokes."""
    version = int(data[len(LINES_HEADER):43].strip() or b"0")
    if version not in (3, 5):
        raise ValueError(f"unsupported .lines version {version}")
    pos = 43

    def take(fmt: str):
        nonlocal pos
        vals = struct.unpack_from("<" + fmt, data, pos)
        pos += struct.calcsize("<" + fmt)
        return vals

    strokes = []
    (n_layers,) = take("i")
    for _ in range(n_layers):
        (n_lines,) = take("i")
        for _ in range(n_lines):
            pen, color, _unk, width = take("iiif")
            if version == 5:
                take("i")  # unknown extra field added in v5
            (n_points,) = take("i")
            pts = [(x, y, w) for x, y, _speed, _dir, w, _pressure in
                   (take("ffffff") for _ in range(n_points))]
            strokes.append((pen, color, width, pts))
    return strokes


def render_page_v5(data: bytes, png_path: Path) -> None:
    from PIL import Image, ImageDraw

    img = Image.new("L", V5_SIZE, 255)
    draw = ImageDraw.Draw(img)
    strokes = read_lines_v5(data)
    # Highlighters first so they never cover ink drawn after them.
    ordered = [s for s in strokes if s[0] in V5_HIGHLIGHTER] + [s for s in strokes if s[0] not in V5_HIGHLIGHTER]
    for pen, color, width, pts in ordered:
        if pen in V5_ERASE_AREA or not pts:
            continue
        if pen in V5_ERASER:
            fill = 255
        elif pen in V5_HIGHLIGHTER:
            fill = 215
        else:
            fill = {0: 0, 1: 128, 2: 255}.get(color, 0)
        w = max(2, round(sum(p[2] for p in pts) / len(pts)))
        xy = [(x, y) for x, y, _ in pts]
        if len(xy) == 1:
            x, y = xy[0]
            draw.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=fill)
        else:
            draw.line(xy, fill=fill, width=w, joint="curve")
    img.save(png_path)


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if msg not in self.messages:
            self.messages.append(msg)


@contextmanager
def capture_library_warnings():
    """Collect rmscene and renderer warnings for one page instead of printing them without context."""
    handler = _Collect()
    loggers = [logging.getLogger(n) for n in ("rmscene", "penside._rmc")]
    saved = [lg.propagate for lg in loggers]
    for lg in loggers:
        lg.addHandler(handler)
        lg.propagate = False
    try:
        yield handler.messages
    finally:
        for lg, prop in zip(loggers, saved):
            lg.removeHandler(handler)
            lg.propagate = prop


def where(e: BaseException) -> str:
    """Innermost frame of an exception, e.g. "svg.py:129 in build_anchor_pos"."""
    tb = traceback.extract_tb(e.__traceback__)
    return f"{Path(tb[-1].filename).name}:{tb[-1].lineno} in {tb[-1].name}" if tb else "?"


def render_page(rm_path: Path, png_path: Path, ink_path: Path | None = None) -> list[str]:
    """Render a .rm page (v6, or legacy v3/v5) to PNG; return its typed text lines.
    With ink_path, a page with typed text is also rendered there without it, for OCR."""
    data = rm_path.read_bytes()
    if data.startswith(LINES_HEADER) and not data[len(LINES_HEADER):43].strip().startswith(b"6"):
        render_page_v5(data, png_path)  # firmware 2.x pages: ink only, no typed text
        return []

    import cairosvg
    from ._rmc.svg import tree_to_svg
    from rmscene import read_tree

    tree = read_tree(io.BytesIO(data))
    typed = typed_text(tree)
    for path, include_text in [(png_path, True)] + ([(ink_path, False)] if ink_path and typed else []):
        svg = io.StringIO()
        tree_to_svg(tree, svg, include_text=include_text)
        cairosvg.svg2png(bytestring=svg.getvalue().encode(), write_to=str(path),
                         scale=RENDER_SCALE, background_color="white", unsafe=False)
    return typed


OCR_ENGINES = ("livetext", "vision")
_livetext_ok: bool | None = None  # None = not tried yet; False = unavailable, use Vision


def prepare_for_ocr(png_path: Path):
    """Grayscale, thicken strokes and crop to the ink, so handwriting is bolder and larger.
    Returns a PIL image, or None for a page without ink. The page PNG on disk is not changed."""
    from PIL import Image, ImageFilter, ImageOps

    img = Image.open(png_path).convert("L").filter(ImageFilter.MinFilter(3))
    box = ImageOps.invert(img).point(lambda v: 255 if v > 64 else 0).getbbox()
    if not box:
        return None
    m = 40
    return img.crop((max(box[0] - m, 0), max(box[1] - m, 0),
                     min(box[2] + m, img.width), min(box[3] + m, img.height))).convert("RGB")


def recognize(image, languages: list[str], engine: str) -> list[str]:
    """Run one engine on a path or PIL image; one string per recognized line."""
    from ocrmac import ocrmac

    image = str(image) if isinstance(image, Path) else image
    if engine == "livetext":
        results = ocrmac.OCR(image, framework="livetext", language_preference=languages or None,
                             unit="line").recognize()
    else:
        results = ocrmac.OCR(image, recognition_level="accurate",
                             language_preference=languages or None).recognize()
    return [r[0].strip() for r in results if r[0].strip()]


def ocr(png_path: Path, languages: list[str], engine: str = "livetext") -> list[str]:
    global _livetext_ok
    img = prepare_for_ocr(png_path)
    if img is None:
        return []
    if engine == "livetext" and _livetext_ok is not False:
        try:
            lines = recognize(img, languages, "livetext")
            _livetext_ok = True
            return lines
        except (ImportError, ValueError) as e:
            if _livetext_ok is None:
                log.warning("Live Text OCR unavailable (%s); using Apple Vision instead", e)
            _livetext_ok = False
    return recognize(img, languages, "vision")


def convert(raw: Path, uuid: str, out: Path, languages: list[str], do_ocr: bool = True,
            title: str = "", engine: str = "livetext") -> Derived:
    """raw holds <uuid>.content, <uuid>.pdf, <uuid>/<page>.rm ...; write results into out."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "pages").mkdir(exist_ok=True)
    try:
        content = json.loads((raw / f"{uuid}.content").read_text())
    except (OSError, json.JSONDecodeError) as e:
        d = Derived("unknown", None, [], error=f"could not read document structure: {e}")
        d.save(out / "derived.json")
        return d

    file_type = content.get("fileType") or "notebook"
    original = None
    for ext in ("pdf", "epub"):
        src = raw / f"{uuid}.{ext}"
        if src.exists():
            original = f"original.{ext}"
            shutil.copy2(src, out / original)

    pages = []
    for n, pid in enumerate(page_ids(content), start=1):
        page = Page(number=n, page_id=pid, status="blank")
        rm = raw / uuid / f"{pid}.rm"
        if rm.exists():
            img = f"pages/{n:04d}.png"
            ink = out / "pages" / f".{n:04d}-ink.png"  # handwriting only, for OCR; deleted below
            label = f"{title or uuid} [{uuid[:8]}], page {n}"
            with capture_library_warnings() as warned:
                try:
                    page.typed = render_page(rm, out / img, ink if do_ocr else None)
                    page.image, page.status = img, "rendered"
                except Exception as e:  # unsupported/older format, renderer bug, ...
                    log.warning("%s: render failed: %s: %s (at %s)", label, type(e).__name__, e, where(e))
                    page.status = "error"
                    page.note = f"could not render ({type(e).__name__}: {e}, at {where(e)})"
            page.warnings = warned
            for w in warned:
                log.warning("%s: %s", label, w)
            if page.image and do_ocr:
                try:
                    # OCR the handwriting-only image if there is one: typed text is already exact
                    typed = {t.lstrip("-*[]x ").strip().casefold() for t in page.typed}
                    source = ink if ink.exists() else out / page.image
                    page.ocr = [t for t in ocr(source, languages, engine) if t.casefold() not in typed]
                except Exception as e:
                    page.note = f"OCR failed ({type(e).__name__})"
            ink.unlink(missing_ok=True)
        elif file_type in ("pdf", "epub"):
            page.status, page.note = "original", "no annotations; see original file"
        pages.append(page)

    d = Derived(file_type, original, pages)
    d.save(out / "derived.json")
    return d


def note_markdown(title: str, folder: list[str], uuid: str, last_modified: str, d: Derived,
                  warning: str = "") -> str:
    def esc(s: str) -> str:  # keep note content from turning into headings/links
        return s.replace("\n", " ")

    lines = [f"# {esc(title)}", "",
             f"- Folder: {' / '.join(folder) or '(top level)'}",
             f"- Document ID: {uuid}",
             f"- Type: {d.file_type}, {len(d.pages)} page(s)",
             f"- Tablet lastModified: {last_modified}"]
    if d.original:
        lines.append(f"- Original file: [{d.original}]({d.original})")
    if warning:
        lines += ["", f"> ⚠️ {esc(warning)}"]
    if d.error:
        lines += ["", f"> ⚠️ {d.error}"]
    for p in d.pages:
        lines += ["", f"## Page {p.number}", ""]
        if p.image:
            lines += [f"![Page {p.number}]({p.image})", ""]
        if p.note:
            lines += [f"_{esc(p.note)}_", ""]
        for w in p.warnings:
            lines += [f"> ⚠️ Reader warning: {esc(w)} Parts of this page may be missing; check the image.", ""]
        if p.status == "blank":
            lines += ["_(blank page)_", ""]
        if p.typed:
            lines += ["### Typed text", "", *p.typed, ""]
        if p.ocr:
            lines += ["### Handwriting (OCR, unverified — check the image)", "", *p.ocr, ""]
        elif p.status == "rendered":
            lines += ["_(no text recognized — check the image)_", ""]
    return "\n".join(lines).rstrip() + "\n"
