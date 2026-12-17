"""Convert one fetched document into page PNGs, text and an original PDF/EPUB copy."""

from __future__ import annotations

import io
import json
import logging
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

CONVERTER_VERSION = 1  # bump to force re-render of all cached documents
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


def render_page(rm_path: Path, png_path: Path) -> list[str]:
    """Render a v6 .rm page to PNG; return its typed text lines."""
    import cairosvg
    from rmc.exporters.svg import tree_to_svg
    from rmscene import read_tree

    with rm_path.open("rb") as f:
        tree = read_tree(f)
    svg = io.StringIO()
    tree_to_svg(tree, svg)
    cairosvg.svg2png(bytestring=svg.getvalue().encode(), write_to=str(png_path),
                     scale=RENDER_SCALE, background_color="white", unsafe=False)
    return typed_text(tree)


def ocr(png_path: Path, languages: list[str]) -> list[str]:
    from ocrmac import ocrmac

    results = ocrmac.OCR(str(png_path), recognition_level="accurate",
                         language_preference=languages or None).recognize()
    return [text.strip() for text, _conf, _bbox in results if text.strip()]


def convert(raw: Path, uuid: str, out: Path, languages: list[str], do_ocr: bool = True) -> Derived:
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
            try:
                page.typed = render_page(rm, out / img)
                page.image, page.status = img, "rendered"
            except Exception as e:  # unsupported/older format, renderer bug, ...
                log.warning("render failed for page %d: %s", n, e)
                page.status, page.note = "error", f"could not render ({type(e).__name__})"
            if page.image and do_ocr:
                try:
                    typed = {t.lstrip("-*[]x ").strip().casefold() for t in page.typed}
                    page.ocr = [t for t in ocr(out / page.image, languages) if t.casefold() not in typed]
                except Exception as e:
                    page.note = f"OCR failed ({type(e).__name__})"
        elif file_type in ("pdf", "epub"):
            page.status, page.note = "original", "no annotations; see original file"
        pages.append(page)

    d = Derived(file_type, original, pages)
    d.save(out / "derived.json")
    return d


def note_markdown(title: str, folder: list[str], uuid: str, last_modified: str, d: Derived) -> str:
    def esc(s: str) -> str:  # keep note content from turning into headings/links
        return s.replace("\n", " ")

    lines = [f"# {esc(title)}", "",
             f"- Folder: {' / '.join(folder) or '(top level)'}",
             f"- Document ID: {uuid}",
             f"- Type: {d.file_type}, {len(d.pages)} page(s)",
             f"- Tablet lastModified: {last_modified}"]
    if d.original:
        lines.append(f"- Original file: [{d.original}]({d.original})")
    if d.error:
        lines += ["", f"> ⚠️ {d.error}"]
    for p in d.pages:
        lines += ["", f"## Page {p.number}", ""]
        if p.image:
            lines += [f"![Page {p.number}]({p.image})", ""]
        if p.note:
            lines += [f"_{p.note}_", ""]
        if p.status == "blank":
            lines += ["_(blank page)_", ""]
        if p.typed:
            lines += ["### Typed text", "", *p.typed, ""]
        if p.ocr:
            lines += ["### Handwriting (OCR, unverified — check the image)", "", *p.ocr, ""]
        elif p.status == "rendered":
            lines += ["_(no text recognized — check the image)_", ""]
    return "\n".join(lines).rstrip() + "\n"
