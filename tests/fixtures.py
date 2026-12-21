"""Build a synthetic xochitl directory (firmware 3.x layout, v6 .rm pages)."""

from __future__ import annotations

import json
import struct
import uuid as uuidlib
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from rmscene import CrdtId, write_blocks
from rmscene import scene_items as si
from rmscene.crdt_sequence import CrdtSequenceItem
from rmscene.scene_stream import SceneLineItemBlock, simple_text_document

HAND_FONTS = [
    "/System/Library/Fonts/Supplemental/Bradley Hand Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
]


def uid(name: str) -> str:
    return str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, name))


def text_strokes(text: str, y0: int = 400, size: int = 90) -> list[si.Line]:
    """Turn text into pen strokes (one horizontal stroke per run of ink pixels per scanline)."""
    font = next((ImageFont.truetype(f, size) for f in HAND_FONTS if Path(f).exists()), ImageFont.load_default())
    img = Image.new("L", (1300, size * 2), 255)
    ImageDraw.Draw(img).text((10, 10), text, fill=0, font=font)
    px = img.load()
    lines = []
    for y in range(0, img.height, 2):
        x = 0
        while x < img.width:
            if px[x, y] < 128:
                start = x
                while x < img.width and px[x, y] < 128:
                    x += 1
                pts = [si.Point(x=float(px_ - 650), y=float(y + y0), speed=0, direction=0, width=4, pressure=100)
                       for px_ in (start, max(start + 1, x - 1))]
                lines.append(si.Line(color=si.PenColor.BLACK, tool=si.Pen.FINELINER_2, points=pts,
                                     thickness_scale=2.0, starting_length=0.0))
            x += 1
    return lines


def eraser_stroke(y: float = 450) -> si.Line:
    """A pixel-eraser stroke across the page (tool ERASER, as firmware 3.x writes it)."""
    pts = [si.Point(x=float(x), y=y, speed=0, direction=0, width=20, pressure=100) for x in (-600, 0, 600)]
    return si.Line(color=si.PenColor.BLACK, tool=si.Pen.ERASER, points=pts, thickness_scale=2.0, starting_length=0.0)


def write_rm(path: Path, typed: str = "", ink: str = "", eraser: bool = False) -> None:
    blocks = list(simple_text_document(typed or " "))
    strokes = (text_strokes(ink) if ink else []) + ([eraser_stroke()] if eraser else [])
    for i, line in enumerate(strokes):
        blocks.append(SceneLineItemBlock(
            parent_id=CrdtId(0, 11),
            item=CrdtSequenceItem(item_id=CrdtId(2, 100 + i), left_id=CrdtId(0, 0), right_id=CrdtId(0, 0),
                                  deleted_length=0, value=line)))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        write_blocks(f, blocks, options={"version": "3.1"})


def write_rm_v5(path: Path, ink: str) -> None:
    """Legacy firmware 2.x page: .lines v5, one layer, native pixel coordinates."""
    lines = text_strokes(ink)
    out = bytearray(b"reMarkable .lines file, version=5          ")
    out += struct.pack("<ii", 1, len(lines))
    for line in lines:
        out += struct.pack("<iiifii", 17, 0, 0, 2.0, 0, len(line.points))  # fineliner v2, black
        for pt in line.points:
            out += struct.pack("<ffffff", pt.x + 650 + 50, pt.y, 0.0, 0.0, 4.0, 1.0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def write_pdf(path: Path, lines: list[str]) -> None:
    import cairocffi as cairo

    surface = cairo.PDFSurface(str(path), 595, 842)
    ctx = cairo.Context(surface)
    ctx.set_font_size(18)
    for i, text in enumerate(lines):
        ctx.move_to(60, 100 + 30 * i)
        ctx.show_text(text)
    ctx.show_page()
    surface.finish()


def write_pdf_pages(path: Path, pages: list[list[str]], size=(595, 842)) -> None:
    """A PDF with one page per entry, each a few lines of text from the top left."""
    import cairocffi as cairo

    surface = cairo.PDFSurface(str(path), *size)
    ctx = cairo.Context(surface)
    ctx.set_font_size(18)
    for lines in pages:
        for i, text in enumerate(lines):
            ctx.move_to(60, 100 + 30 * i)
            ctx.show_text(text)
        ctx.show_page()
    surface.finish()


class Library:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def meta(self, u: str, name: str, parent: str, kind: str, **extra) -> None:
        m = {"visibleName": name, "parent": parent, "type": kind, "lastModified": extra.pop("lm", "1700000000000"),
             "deleted": False, **extra}
        (self.root / f"{u}.metadata").write_text(json.dumps(m))

    def folder(self, name: str, parent: str = "", key: str | None = None) -> str:
        u = uid(key or f"folder:{parent}:{name}")
        self.meta(u, name, parent, "CollectionType")
        (self.root / f"{u}.content").write_text("{}")
        return u

    def notebook(self, name: str, parent: str, pages: list[dict], key: str | None = None, **extra) -> str:
        """pages: list of {"typed": str, "ink": str, "eraser": bool}, {"v5": ink} (legacy format) or {} for a blank page."""
        u = uid(key or f"doc:{parent}:{name}")
        self.meta(u, name, parent, "DocumentType", **extra)
        self._content(u, "notebook", pages)
        return u

    def pdf(self, name: str, parent: str, text: list[str], annotations: dict[int, str]) -> str:
        u = uid(f"pdf:{parent}:{name}")
        self.meta(u, name, parent, "DocumentType")
        write_pdf(self.root / f"{u}.pdf", text)
        self._content(u, "pdf", [{"ink": annotations[i]} if i in annotations else {} for i in range(1)])
        return u

    def pdf_doc(self, name: str, parent: str, pdf_pages: list[list[str]], pages: list[tuple[int | None, dict]],
                legacy: bool = False, **content) -> str:
        """A PDF as the tablet shows it: pages = [(PDF page index or None if added on the tablet,
        annotation dict as for notebook pages)]. legacy=True writes a formatVersion 1 .content."""
        u = uid(f"pdfdoc:{parent}:{name}")
        self.meta(u, name, parent, "DocumentType")
        write_pdf_pages(self.root / f"{u}.pdf", pdf_pages)
        ids = []
        for n, (_, page) in enumerate(pages):
            pid = uid(f"page:{u}:{n}")
            ids.append(pid)
            if page.get("v5"):
                write_rm_v5(self.root / u / f"{pid}.rm", page["v5"])
            elif page:
                write_rm(self.root / u / f"{pid}.rm", page.get("typed", ""), page.get("ink", ""))
        if legacy:
            data = {"fileType": "pdf", "formatVersion": 1, "pages": ids,
                    "redirectionPageMap": [-1 if r is None else r for r, _ in pages]}
        else:
            data = {"fileType": "pdf", "formatVersion": 2, "cPages": {"pages": [
                {"id": pid, "idx": {"value": f"b{chr(ord('a') + n)}"},
                 **({} if r is None else {"redir": {"value": r}})}
                for n, (pid, (r, _)) in enumerate(zip(ids, pages))]}}
        (self.root / f"{u}.content").write_text(json.dumps({**data, **content}))
        return u

    def _content(self, u: str, file_type: str, pages: list[dict]) -> None:
        cpages = []
        # Deliberately list pages out of order: idx decides order.
        for n, page in reversed(list(enumerate(pages))):
            pid = uid(f"page:{u}:{n}")
            cpages.append({"id": pid, "idx": {"timestamp": "1:2", "value": f"b{chr(ord('a') + n)}"}})
            if page.get("v5"):
                write_rm_v5(self.root / u / f"{pid}.rm", page["v5"])
            elif page:
                write_rm(self.root / u / f"{pid}.rm", page.get("typed", ""), page.get("ink", ""), page.get("eraser", False))
        cpages.append({"id": uid(f"deleted:{u}"), "idx": {"value": "ba0"}, "deleted": {"value": 1}})
        (self.root / f"{u}.content").write_text(json.dumps(
            {"fileType": file_type, "formatVersion": 2, "cPages": {"pages": cpages}}))


def build(root: Path) -> dict[str, str]:
    """Standard library used by the tests. Returns name -> uuid."""
    lib = Library(root)
    ids = {}
    work = ids["Work"] = lib.folder("Work")
    projects = ids["Projects"] = lib.folder("Projects", work)
    ids["Empty"] = lib.folder("Empty", work)
    ids["Meeting"] = lib.notebook("Meeting", work, [
        {"typed": "Drawing review"},
        {"ink": "Ask Nina Friday"},
        {},
    ])
    ids["Meeting2"] = lib.notebook("Meeting", work, [{"typed": "second meeting zebracanary"}], key="meeting2")
    ids["Alpha"] = lib.notebook("Alpha plan", projects, [{"typed": "alphacanary budget"}])
    ids["Spec"] = lib.pdf("Spec", projects, ["Specification text"], {0: "OK"})
    ids["Trashed"] = lib.notebook("Old", "trash", [{"typed": "trashedcanary"}])
    ids["Deleted"] = lib.notebook("Gone", work, [{"typed": "deletedcanary"}], deleted=True)
    personal = ids["Personal"] = lib.folder("Personal")
    ids["Diary"] = lib.notebook("Diary", personal, [{"typed": "personalcanary"}])
    decoy = ids["PersonalWork"] = lib.folder("Work", personal)  # same name, different path
    ids["Decoy"] = lib.notebook("Decoy", decoy, [{"typed": "decoycanary"}])
    ids["Loose"] = lib.notebook("Loose", "", [{"typed": "rootcanary"}])  # top level of the library
    return ids
