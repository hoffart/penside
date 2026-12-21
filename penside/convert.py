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

CONVERTER_VERSION = 7  # bump to force re-render of all cached documents
# Renderings by an older converter that are still valid, by version. v5 OCR'd typed text along with
# the handwriting; v5 and v6 drew PDF annotations without the page and left out PDF text. Notebooks
# without typed text came out the same, so those are kept.
STILL_VALID = {
    5: lambda d: d.file_type == "notebook" and not any(p.typed for p in d.pages),
    6: lambda d: d.file_type == "notebook",
}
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
    pdf_page: int | None = None   # page of the original PDF shown on this page (1-based)
    inserted: bool = False        # a page added on the tablet to a PDF/EPUB: not in the original
    pdf_text: list[str] = field(default_factory=list)  # text of that PDF page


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


def page_entries(content: dict) -> list[tuple[str, int | None]]:
    """Visible pages in device order, each with the 0-based page of the original PDF it shows
    (None for pages added on the tablet). Firmware 3.x cPages, or the legacy pages list."""
    cpages = content.get("cPages")
    if isinstance(cpages, dict) and isinstance(cpages.get("pages"), list):
        pages = [
            p for p in cpages["pages"]
            if isinstance(p, dict) and p.get("id") and not (p.get("deleted") or {}).get("value")
        ]
        pages.sort(key=lambda p: str((p.get("idx") or {}).get("value", "")))
        if not any("redir" in p for p in pages):  # no page map at all: pages follow the original
            return [(p["id"], i) for i, p in enumerate(pages)]
        redirs = [(p.get("redir") or {}).get("value") for p in pages]
        return [(p["id"], r if isinstance(r, int) and r >= 0 else None) for p, r in zip(pages, redirs)]
    ids = content.get("pages") or []
    redir = content.get("redirectionPageMap")
    if not isinstance(redir, list) or len(redir) != len(ids):
        redir = list(range(len(ids)))  # empty or missing map: pages follow the original
    return [(pid, r if isinstance(r, int) and r >= 0 else None)
            for pid, r in zip(ids, redir) if isinstance(pid, str)]


def page_ids(content: dict) -> list[str]:
    """Visible pages in device order."""
    return [pid for pid, _ in page_entries(content)]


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


def is_legacy(data: bytes) -> bool:
    """A v3/v5 page from firmware 2.x (not yet edited on 3.x)."""
    return data.startswith(LINES_HEADER) and not data[len(LINES_HEADER):43].strip().startswith(b"6")


class Pdf:
    """An original PDF (for an EPUB, the PDF the tablet made from it), read with Apple's PDFKit."""

    def __init__(self, path: Path):
        import Quartz
        from Foundation import NSURL

        self.doc = Quartz.PDFDocument.alloc().initWithURL_(NSURL.fileURLWithPath_(str(path)))
        if self.doc is None:
            raise ValueError("not a readable PDF")
        self.page_count = self.doc.pageCount()

    def text(self, index: int) -> list[str]:
        page = self.doc.pageAtIndex_(index)
        text = str(page.string() or "") if page is not None else ""
        return [line.strip() for line in text.splitlines() if line.strip()]

    def size(self, index: int) -> tuple[float, float]:
        """Page size in points, as displayed (rotation applied)."""
        import Quartz

        page = self.doc.pageAtIndex_(index).pageRef()
        box = Quartz.CGPDFPageGetBoxRect(page, Quartz.kCGPDFCropBox)
        w, h = box.size.width, box.size.height
        return (h, w) if Quartz.CGPDFPageGetRotationAngle(page) % 180 else (w, h)

    def render(self, index: int, size: tuple[int, int] = V5_SIZE):
        """The page as an RGB image of the given size: scaled to fit and centered."""
        import Quartz
        from PIL import Image

        page = self.doc.pageAtIndex_(index).pageRef()
        w, h = self.size(index)
        width, height = size
        scale = min(width / w, height / h)
        ctx = Quartz.CGBitmapContextCreate(None, width, height, 8, width * 4, Quartz.CGColorSpaceCreateDeviceRGB(),
                                           Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, width, height))
        Quartz.CGContextTranslateCTM(ctx, (width - w * scale) / 2, (height - h * scale) / 2)
        Quartz.CGContextScaleCTM(ctx, scale, scale)
        # Handles the crop box origin and page rotation; never scales up, so it gets the unscaled rect.
        Quartz.CGContextConcatCTM(ctx, Quartz.CGPDFPageGetDrawingTransform(
            page, Quartz.kCGPDFCropBox, Quartz.CGRectMake(0, 0, w, h), 0, True))
        Quartz.CGContextDrawPDFPage(ctx, page)
        image = Quartz.CGBitmapContextCreateImage(ctx)
        data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(image))
        return Image.frombuffer("RGBA", (width, height), bytes(data), "raw", "RGBA",
                                Quartz.CGImageGetBytesPerRow(image), 1).convert("RGB")


PDF_PIXELS_PER_POINT = 226 / 72  # current-format ink on a PDF: tablet pixels, 1 PDF point = 226/72 of them


def draw_on_pdf_page(pdf: Pdf, index: int, ink_png: Path, out_png: Path) -> None:
    """Firmware 2.x ink: screen pixels over the page as the tablet shows it, scaled to fit the
    1404x1872 screen and centered. The ink (dark on white) darkens what is under it."""
    from PIL import Image, ImageChops

    ink = Image.open(ink_png).convert("RGB")
    ImageChops.multiply(pdf.render(index, ink.size), ink).save(out_png)


def ink_origin(rm_path: Path) -> tuple[float, float]:
    """Where the top left of a current-format page's rendering is, in tablet pixels: x from the
    page's center line, y from its top. The renderer grows the image to fit ink beyond the screen."""
    from rmscene import read_tree

    from ._rmc.svg import build_anchor_pos, get_bounding_box

    with capture_library_warnings():  # already reported when the page was rendered
        tree = read_tree(io.BytesIO(rm_path.read_bytes()))
    x_min, _, y_min, _ = get_bounding_box(tree.root, build_anchor_pos(tree.root_text))
    return x_min, y_min


def draw_on_pdf_page_v6(pdf: Pdf, index: int, ink_png: Path, origin: tuple[float, float], out_png: Path) -> None:
    """Current-format ink: tablet pixels at 226 dpi of the PDF page, from the top of its center line.
    The image covers the page at that resolution, grown to include ink outside it."""
    from PIL import Image, ImageChops

    w, h = pdf.size(index)
    width, height = round(w * PDF_PIXELS_PER_POINT), round(h * PDF_PIXELS_PER_POINT)
    ink = Image.open(ink_png).convert("RGB")
    x, y = round(width / 2 + origin[0]), round(origin[1])
    left, top = min(0, x), min(0, y)
    right, bottom = max(width, x + ink.width), max(height, y + ink.height)
    canvas = Image.new("RGB", (right - left, bottom - top), "white")
    canvas.paste(pdf.render(index, (width, height)), (-left, -top))
    layer = Image.new("RGB", canvas.size, "white")
    layer.paste(ink, (x - left, y - top))
    ImageChops.multiply(canvas, layer).save(out_png)


def render_page(rm_path: Path, png_path: Path, ink_path: Path | None = None) -> list[str]:
    """Render a .rm page (v6, or legacy v3/v5) to PNG; return its typed text lines.
    With ink_path, a page with typed text is also rendered there without it, for OCR."""
    data = rm_path.read_bytes()
    if is_legacy(data):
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

    pdf = None
    if file_type in ("pdf", "epub") and (raw / f"{uuid}.pdf").exists():  # an EPUB comes with a PDF the tablet made
        try:
            pdf = Pdf(raw / f"{uuid}.pdf")
        except Exception as e:
            log.warning("%s [%s]: could not read the PDF: %s: %s", title or uuid, uuid[:8], type(e).__name__, e)
    # Ink is drawn on the PDF page in the layout of its format (both checked against real pages).
    # Landscape documents are not verified, so their ink is shown on its own.
    landscape = content.get("orientation") == "landscape"

    pages = []
    for n, (pid, pdf_index) in enumerate(page_entries(content), start=1):
        page = Page(number=n, page_id=pid, status="blank")
        if pdf is not None:
            if pdf_index is not None and pdf_index < pdf.page_count:
                page.pdf_page = pdf_index + 1
                try:
                    page.pdf_text = pdf.text(pdf_index)
                except Exception as e:
                    log.warning("%s [%s], page %d: PDF text failed: %s", title or uuid, uuid[:8], n, e)
            else:
                page.inserted = True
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
            if page.image and page.pdf_page:
                if not landscape:
                    try:
                        if not ink.exists():
                            shutil.copy(out / img, ink)  # OCR reads the ink alone, not the printed page
                        if is_legacy(rm.read_bytes()):
                            draw_on_pdf_page(pdf, page.pdf_page - 1, out / img, out / img)
                        else:
                            draw_on_pdf_page_v6(pdf, page.pdf_page - 1, out / img, ink_origin(rm), out / img)
                    except Exception as e:
                        log.warning("%s: could not draw the PDF page under the ink: %s: %s", label, type(e).__name__, e)
                        page.note = "ink only: the PDF page could not be drawn under it"
                else:
                    page.note = "ink only, without the PDF page under it"
            if page.image and do_ocr:
                try:
                    # OCR the handwriting-only image if there is one: typed text is already exact
                    typed = {t.lstrip("-*[]x ").strip().casefold() for t in page.typed}
                    source = ink if ink.exists() else out / page.image
                    page.ocr = [t for t in ocr(source, languages, engine) if t.casefold() not in typed]
                except Exception as e:
                    page.note = "; ".join(filter(None, [page.note, f"OCR failed ({type(e).__name__})"]))
            ink.unlink(missing_ok=True)
        elif file_type in ("pdf", "epub"):
            page.status, page.note = "original", "no annotations"
        pages.append(page)

    d = Derived(file_type, original, pages)
    d.save(out / "derived.json")
    return d


def _local_iso(last_modified: str) -> str:
    """The tablet's lastModified (ms since 1970) as local time, e.g. 2026-12-21T10:23:15+01:00."""
    if not str(last_modified).isdigit():
        return ""
    from datetime import datetime

    return datetime.fromtimestamp(int(last_modified) / 1000).astimezone().isoformat(timespec="seconds")


def note_markdown(title: str, folder: list[str], uuid: str, last_modified: str, d: Derived,
                  warning: str = "") -> str:
    def esc(s: str) -> str:  # keep note content from turning into headings/links
        return s.replace("\n", " ")

    lines = [f"# {esc(title)}", "",
             f"- Folder: {' / '.join(folder) or '(top level)'}",
             f"- Document ID: {uuid}",
             f"- Type: {d.file_type}, {len(d.pages)} page(s)",
             *([f"- Last modified: {_local_iso(last_modified)}"] if _local_iso(last_modified) else []),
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
        if p.pdf_page:
            lines += [f"_Original page {p.pdf_page}_", ""]
        elif p.inserted:
            lines += ["_Page added on the tablet; not in the original_", ""]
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
        if p.pdf_text:  # escaped so a line like "## Page 3" can't pose as a page heading
            lines += ["### PDF text", "", *[("\\" + t if t.startswith(("#", ">")) else t) for t in p.pdf_text], ""]
    return "\n".join(lines).rstrip() + "\n"
