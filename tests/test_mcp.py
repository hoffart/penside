import asyncio
import json
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from remarkdown import sync
from remarkdown.config import Config
from remarkdown.device import LocalSource
from remarkdown.mcp_server import build_server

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
    assert set(tools) == {"sync_status", "list_notebooks", "search_notes", "read_notebook", "get_page_image"}
    assert all(t.annotations.read_only_hint for t in tools.values())


def test_status_list_search_read_image(synced):
    server, meeting = build_server(synced.output_dir), synced.meeting
    assert "# remarkdown sync status" in text(call(server, "sync_status"))

    books = {b["notebook"]: b for b in data(call(server, "list_notebooks"))["notebooks"]}
    assert books["Work/Projects/Alpha plan"]["title"] == "Alpha plan"
    assert books["Work/Projects/Alpha plan"]["folder"] == "Work / Projects"
    assert books[meeting]["pages"] == 3 and books["Work/Meeting"]["pages"] == 1
    assert {b["notebook"] for b in data(call(server, "list_notebooks", folder="Personal"))["notebooks"]} == {
        "Personal/Diary", "Personal/Work/Decoy"}

    hits = data(call(server, "search_notes", query="ALPHACANARY budget"))
    assert hits["more"] is False and hits["results"] == [{"notebook": "Work/Projects/Alpha plan", "page": 1, "matches": ["alphacanary budget"]}]
    assert data(call(server, "search_notes", query="alphacanary", folder="Personal"))["results"] == []
    assert data(call(server, "search_notes", query="meeting drawing"))["results"][0] == {
        "notebook": meeting, "page": 1, "matches": ["Drawing review"]}  # "meeting" from the title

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
    result = data(call(build_server(synced.output_dir), "search_notes", query="canary", limit=2))
    assert len(result["results"]) == 2 and result["more"] is True


def test_before_first_sync(tmp_path):
    server = build_server(tmp_path / "out")
    for tool, args in [("sync_status", {}), ("list_notebooks", {}), ("read_notebook", {"notebook": "x"})]:
        result = call(server, tool, **args)
        assert result.is_error and "remarkdown sync" in text(result)


def test_cli_serves_over_stdio(synced, tmp_path):
    """`remarkdown mcp` as Claude Code would start it: a subprocess speaking MCP on stdin/stdout."""
    config = tmp_path / "config.toml"
    config.write_text(f'output_dir = "{synced.output_dir}"\n')
    params = StdioServerParameters(command=sys.executable, args=["-m", "remarkdown", "mcp"],
                                   env={"REMARKDOWN_CONFIG": str(config)})
    result = call(params, "search_notes", query="zebracanary")
    assert data(result)["results"] == [
        {"notebook": "Work/Meeting", "page": 1, "matches": ["second meeting zebracanary"]}]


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
