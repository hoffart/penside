import asyncio
import json
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from penside import sync
from penside.config import Config
from penside.device import LocalSource
from penside.mcp_server import build_server

sys.path.insert(0, str(Path(__file__).parent))
import fixtures  # noqa: E402


@pytest.fixture
def synced(tmp_path):
    lib = tmp_path / "xochitl"
    ids = fixtures.build(lib)
    cfg = Config(folders=[], output_dir=tmp_path / "out", cache_dir=tmp_path / "cache")
    assert sync.run(cfg, LocalSource(lib), do_ocr=False)["last_attempt"]["result"] == "ok"
    cfg.meeting = f"Work/Meeting--{ids['Meeting'][:8]}"  # 3-page "Meeting"; the other one keeps the plain name
    return cfg


def call(server, tool: str, **args):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(tool, args)
    return asyncio.run(go())


def text(result) -> str:
    return "".join(c.text for c in result.content if c.type == "text")


def data(result):
    assert not result.is_error, text(result)
    return json.loads(text(result))


def test_tools_are_read_only(synced):
    async def go():
        async with Client(build_server(synced.output_dir)) as client:
            return (await client.list_tools()).tools
    tools = {t.name: t for t in asyncio.run(go())}
    assert set(tools) == {"sync_status", "list_notebooks", "search_notes", "read_notebook", "get_page_image",
                          "recent_notebooks"}
    assert all(t.annotations.read_only_hint for t in tools.values())


def test_status_list_search_read_image(synced):
    server, meeting = build_server(synced.output_dir), synced.meeting
    assert "# penside sync status" in text(call(server, "sync_status"))

    books = {b["notebook"]: b for b in data(call(server, "list_notebooks"))["notebooks"]}
    assert books["Work/Projects/Alpha plan"]["title"] == "Alpha plan"
    assert books["Work/Projects/Alpha plan"]["folder"] == "Work / Projects"
    assert books[meeting]["pages"] == 3 and books["Work/Meeting"]["pages"] == 1
    assert {b["notebook"] for b in data(call(server, "list_notebooks", folder="Personal"))["notebooks"]} == {
        "Personal/Diary", "Personal/Work/Decoy"}

    hits = data(call(server, "search_notes", query="ALPHACANARY budget"))
    assert hits["more"] is False and hits["results"] == [{"notebook": "Work/Projects/Alpha plan", "page": 1, "matches": ["typed: alphacanary budget"]}]
    assert data(call(server, "search_notes", query="alphacanary", folder="Personal"))["results"] == []
    assert data(call(server, "search_notes", query="meeting drawing"))["results"][0] == {
        "notebook": meeting, "page": 1, "matches": ["typed: Drawing review"]}  # "meeting" from the title

    page1 = text(call(server, "read_notebook", notebook=meeting, page=1))
    assert "# Meeting" in page1 and "Drawing review" in page1 and "## Page 2" not in page1
    assert "## Page 3" in text(call(server, "read_notebook", notebook=meeting + "/note.md"))
    assert call(server, "read_notebook", notebook=meeting, page=9).is_error

    image = call(server, "get_page_image", notebook=meeting, page=2)
    assert not image.is_error and image.content[0].type == "image" and image.content[0].mime_type == "image/png"
    assert call(server, "get_page_image", notebook=meeting, page=3).is_error  # blank page


@pytest.mark.parametrize("bad", ["../cache", "/etc", "Work/../../out", "", "Work", "Nope"])
def test_paths_stay_inside_the_mirror(synced, bad):
    result = call(build_server(synced.output_dir), "read_notebook", notebook=bad)
    assert result.is_error and "No notebook" in text(result)


def test_search_limit(synced):
    result = data(call(build_server(synced.output_dir), "search_notes", query="work", limit=2))  # in many paths
    assert len(result["results"]) == 2 and result["more"] is True


def test_before_first_sync(tmp_path):
    server = build_server(tmp_path / "out")
    for tool, args in [("sync_status", {}), ("list_notebooks", {}), ("read_notebook", {"notebook": "x"})]:
        result = call(server, tool, **args)
        assert result.is_error and "penside sync" in text(result)


def test_cli_serves_over_stdio(synced, tmp_path):
    """`penside mcp` as Claude Code would start it: a subprocess speaking MCP on stdin/stdout."""
    config = tmp_path / "config.toml"
    config.write_text(f'output_dir = "{synced.output_dir}"\n')
    params = StdioServerParameters(command=sys.executable, args=["-m", "penside", "mcp"],
                                   env={"PENSIDE_CONFIG": str(config)})
    result = call(params, "search_notes", query="zebracanary")
    assert data(result)["results"] == [
        {"notebook": "Work/Meeting", "page": 1, "matches": ["typed: second meeting zebracanary"]}]


def test_mcp_rejects_linked_files(synced, tmp_path):
    server = build_server(synced.output_dir)
    external = tmp_path / "outside"
    external.write_text("external content")
    book = synced.output_dir / "notes" / synced.meeting
    for path in (book / "note.md", book / "pages/0002.png", synced.output_dir / "STATUS.md"):
        path.unlink()
        path.symlink_to(external)
    for tool, args in [
        ("read_notebook", {"notebook": synced.meeting}),
        ("search_notes", {"query": "external"}),
        ("list_notebooks", {}),
        ("get_page_image", {"notebook": synced.meeting, "page": 2}),
        ("sync_status", {}),
    ]:
        result = call(server, tool, **args)
        assert result.is_error and "external content" not in text(result)


def notebook_with(lib: Path, ids, name: str, pages: list[dict], lm: str = "1700000000000") -> None:
    fixtures.Library(lib).notebook(name, ids["Work"], pages, lm=lm)


@pytest.fixture
def library(tmp_path):
    """A synced library plus extra notebooks for search ranking; returns (server, cfg)."""
    lib = tmp_path / "xochitl"
    ids = fixtures.build(lib)
    notebook_with(lib, ids, "Education", [{"typed": "education reform notes"}])
    notebook_with(lib, ids, "Cats", [{"typed": "my cat sleeps"}], lm="1700000500000")
    notebook_with(lib, ids, "Categories", [{"typed": "category theory"}], lm="1700000900000")
    fixtures.Library(lib).pdf_doc("Paper", ids["Work"], [["cat genetics overview"]], [(0, {})])
    cfg = Config(folders=[], output_dir=tmp_path / "out", cache_dir=tmp_path / "cache")
    assert sync.run(cfg, LocalSource(lib), do_ocr=False)["last_attempt"]["result"] == "ok"
    return build_server(cfg.output_dir), lib, ids, cfg


def test_search_matches_word_starts_and_ranks(library):
    server = library[0]
    results = data(call(server, "search_notes", query="cat"))["results"]
    books = [r["notebook"] for r in results]
    assert "Work/Education" not in books                      # "cat" inside "education" is not a match
    assert books[:3] == ["Work/Cats", "Work/Categories", "Work/Paper"]  # whole word, word start, then PDF text
    assert results[0]["matches"] == ["typed: my cat sleeps"]
    assert results[2]["matches"] == ["pdf: cat genetics overview"]


def test_search_without_pdf_text(library):
    server = library[0]
    books = [r["notebook"] for r in data(call(server, "search_notes", query="genetics", include_pdf_text=False))["results"]]
    assert books == []
    assert [r["notebook"] for r in data(call(server, "search_notes", query="genetics"))["results"]] == ["Work/Paper"]


def test_search_ignores_page_layout(library):
    server = library[0]
    # every page has an image link and a "## Page" heading; neither is content
    assert data(call(server, "search_notes", query="pages"))["results"] == []
    assert data(call(server, "search_notes", query="original"))["results"] == []


def test_recent_notebooks(library):
    import time
    server, lib, ids, cfg = library
    now = str(int(time.time() * 1000))
    notebook_with(lib, ids, "Today", [{"typed": "fresh"}], lm=now)
    assert sync.run(cfg, LocalSource(lib), do_ocr=False)["last_attempt"]["result"] == "ok"
    recent = data(call(server, "recent_notebooks", days=7))
    assert [b["notebook"] for b in recent["notebooks"]] == ["Work/Today"] and recent["more"] is False
    everything = data(call(server, "recent_notebooks", days=100000, limit=3))
    assert len(everything["notebooks"]) == 3 and everything["more"] is True
    assert everything["notebooks"][0]["notebook"] == "Work/Today"
    assert everything["notebooks"][1]["notebook"] == "Work/Categories"  # then by last change
    assert data(call(server, "recent_notebooks", days=100000, folder="Personal"))["notebooks"][0]["folder"] == "Personal"
