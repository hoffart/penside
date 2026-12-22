import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from penside import sync
from penside.config import Config, parse_folder, parse_folders
from penside.convert import page_ids
from penside.device import XOCHITL, DeviceError, LocalSource, Offline, SshSource, doc_command, metadata_command
from penside.tree import ScopeError, resolve

sys.path.insert(0, str(Path(__file__).parent))
import fixtures  # noqa: E402

MAC = sys.platform == "darwin"


@pytest.fixture
def env(tmp_path):
    lib = tmp_path / "xochitl"
    ids = fixtures.build(lib)
    cfg = Config(folders=[["Work"]], output_dir=tmp_path / "out", cache_dir=tmp_path / "cache")
    return cfg, lib, ids


def all_text(root: Path) -> str:
    return "\n".join(p.read_text() for p in root.rglob("*.md"))


def notes(cfg) -> Path:
    return cfg.output_dir / "notes"


def run(cfg, source, ocr=False):
    state = sync.run(cfg, source, do_ocr=ocr)
    return state


@pytest.mark.parametrize("name", ["notes", ".notes.building", ".notes.old"])
def test_unowned_tree_preserved(env, name):
    cfg, lib, _ = env
    tree = cfg.output_dir / name
    tree.mkdir(parents=True)
    private = tree / "private.txt"
    private.write_text("keep me")
    src = LocalSource(lib)
    attempt = run(cfg, src)["last_attempt"]
    assert attempt["result"] == "error" and str(tree) in attempt["message"]
    assert private.read_text() == "keep me"
    assert src.fetched == []
    assert not (cfg.output_dir / "STATUS.md").exists()


def test_mirror_marker_required_on_every_sync(env):
    cfg, lib, _ = env
    src = LocalSource(lib)
    assert run(cfg, src)["last_attempt"]["result"] == "ok"
    marker = notes(cfg) / sync.MARKER
    marker.write_text("invalid")
    assert run(cfg, src)["last_attempt"]["result"] == "error"
    assert marker.read_text() == "invalid"
    marker.unlink()
    marker.symlink_to(cfg.output_dir / "other")
    marker.write_bytes(sync.MARKER_CONTENT)
    assert run(cfg, src)["last_attempt"]["result"] == "error"
    assert marker.is_symlink()


def test_unrelated_status_preserved(env):
    cfg, lib, _ = env
    cfg.output_dir.mkdir()
    status = cfg.output_dir / "STATUS.md"
    status.write_text("other project")
    assert run(cfg, LocalSource(lib))["last_attempt"]["result"] == "error"
    assert status.read_text() == "other project"


def test_scope_only_selected_folder(env):
    cfg, lib, ids = env
    src = LocalSource(lib)
    state = run(cfg, src)
    assert state["last_attempt"]["result"] == "ok", state
    text = all_text(notes(cfg))
    for canary in ("alphacanary", "zebracanary", "Drawing review"):
        assert canary in text
    for canary in ("personalcanary", "decoycanary", "rootcanary", "trashedcanary", "deletedcanary"):
        assert canary not in text
    # Never even fetched out-of-scope bodies.
    assert set(src.fetched) == {ids["Meeting"], ids["Meeting2"], ids["Alpha"], ids["Spec"]}
    assert (notes(cfg) / "Work" / "Projects" / "Spec" / "original.pdf").exists()
    index = (notes(cfg) / "INDEX.md").read_text()
    assert "Work / Empty (empty folder)" in index
    links = re.findall(r"\]\(<([^>]+)>\)", index)
    assert links and all((notes(cfg) / link).is_file() for link in links)  # incl. titles with spaces


def test_page_order_and_blank(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    md = next(p for p in notes(cfg).rglob("note.md") if ids["Meeting"] in p.read_text()).read_text()
    assert md.index("## Page 1") < md.index("Drawing review") < md.index("## Page 2") < md.index("## Page 3")
    assert "(blank page)" in md.split("## Page 3")[1]


def test_cpages_order_skips_deleted():
    content = {"cPages": {"pages": [
        {"id": "c", "idx": {"value": "bc"}},
        {"id": "x", "idx": {"value": "bb"}, "deleted": {"value": 1}},
        {"id": "a", "idx": {"value": "ba"}},
        {"id": "b", "idx": {"value": "bb"}},
    ]}}
    assert page_ids(content) == ["a", "b", "c"]
    assert page_ids({"pages": ["p1", "p2"]}) == ["p1", "p2"]


def test_changes_propagate_and_cache_reused(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    src = LocalSource(lib)
    run(cfg, src)
    assert src.fetched == []  # nothing changed -> nothing fetched

    lib_ = fixtures.Library(lib)
    # rename Alpha (metadata only), trash Meeting2, move Spec out of scope
    m = json.loads((lib / f"{ids['Alpha']}.metadata").read_text())
    m["visibleName"] = "Beta plan"
    (lib / f"{ids['Alpha']}.metadata").write_text(json.dumps(m))
    for key, parent in (("Meeting2", "trash"), ("Spec", ids["Personal"])):
        m = json.loads((lib / f"{ids[key]}.metadata").read_text())
        m["parent"] = parent
        (lib / f"{ids[key]}.metadata").write_text(json.dumps(m))
    # edit Meeting page 1 (new content + new lastModified)
    pages = page_ids(json.loads((lib / f"{ids['Meeting']}.content").read_text()))
    fixtures.write_rm(lib / ids["Meeting"] / f"{pages[0]}.rm", typed="Revised review")
    m = json.loads((lib / f"{ids['Meeting']}.metadata").read_text())
    m["lastModified"] = "1800000000000"
    (lib / f"{ids['Meeting']}.metadata").write_text(json.dumps(m))
    del lib_

    src = LocalSource(lib)
    state = run(cfg, src)
    assert src.fetched == [ids["Meeting"]]
    text = all_text(notes(cfg))
    assert "Beta plan" in text and "Alpha plan" not in text
    assert not (notes(cfg) / "Work" / "Projects" / "Alpha plan").exists()
    assert "zebracanary" not in text and "Specification" not in text and "Drawing review" not in text
    assert "Revised review" in text
    assert not list(notes(cfg).rglob("original.pdf"))
    assert state["last_success"]["removed"] == 2
    assert not (cfg.cache_dir / "derived" / ids["Spec"]).exists()


def test_offline_keeps_old_view(env):
    cfg, lib, _ = env
    run(cfg, LocalSource(lib))
    before = all_text(notes(cfg))
    state = run(cfg, LocalSource(lib.parent / "missing"))
    assert state["last_attempt"]["result"] == "offline"
    assert all_text(notes(cfg)) == before
    status = (cfg.output_dir / "STATUS.md").read_text()
    assert "offline" in status and "Last successful sync: 2" in status


def test_folder_missing_or_ambiguous_does_not_publish_empty(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    before = all_text(notes(cfg))
    fixtures.Library(lib).folder("Work", key="second-work")
    state = run(cfg, LocalSource(lib))
    assert state["last_attempt"]["result"] == "error" and "ambiguous" in state["last_attempt"]["message"]
    assert all_text(notes(cfg)) == before


def test_empty_folder_publishes_empty_view(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    for key in ("Meeting", "Meeting2", "Alpha", "Spec", "Projects", "Empty"):
        m = json.loads((lib / f"{ids[key]}.metadata").read_text())
        m["parent"] = "trash"
        (lib / f"{ids[key]}.metadata").write_text(json.dumps(m))
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["documents"] == 0
    assert {p.name for p in notes(cfg).iterdir()} == {sync.MARKER, "INDEX.md"}
    assert "Work (empty folder)" in (notes(cfg) / "INDEX.md").read_text()


def test_render_failure_still_lists_page(env):
    cfg, lib, ids = env
    pages = page_ids(json.loads((lib / f"{ids['Alpha']}.content").read_text()))
    (lib / ids["Alpha"] / f"{pages[0]}.rm").write_bytes(b"garbage, not a scene file")
    state = run(cfg, LocalSource(lib))
    assert state["last_attempt"]["result"] == "ok"
    md = (notes(cfg) / "Work" / "Projects" / "Alpha plan" / "note.md").read_text()
    assert "## Page 1" in md and "could not render" in md


def test_local_edits_are_overwritten(env):
    cfg, lib, _ = env
    run(cfg, LocalSource(lib))
    f = notes(cfg) / "Work" / "Projects" / "Alpha plan" / "note.md"
    f.write_text("tampered")
    (notes(cfg) / "stray.md").write_text("x")
    run(cfg, LocalSource(lib))
    assert "alphacanary" in f.read_text()
    assert not (notes(cfg) / "stray.md").exists()


def test_config_folder_parsing():
    assert parse_folder("Work/Projects") == ["Work", "Projects"]
    assert parse_folder(["Work"]) == ["Work"]
    with pytest.raises(ValueError):
        parse_folder("")


def test_resolve_cycle_is_excluded():
    md = {
        "r": {"type": "CollectionType", "visibleName": "Work", "parent": ""},
        "a": {"type": "CollectionType", "visibleName": "A", "parent": "b"},
        "b": {"type": "CollectionType", "visibleName": "B", "parent": "a"},
        "d": {"type": "DocumentType", "visibleName": "D", "parent": "a"},
    }
    docs, _ = resolve(md, [["Work"]])
    assert docs == []
    assert resolve(md, None)[0] == []
    with pytest.raises(ScopeError):
        resolve(md, [["Nope"]])


def note_paths(cfg) -> set[str]:
    return {p.relative_to(notes(cfg)).as_posix() for p in notes(cfg).rglob("note.md")}


def test_all_mode_mirrors_whole_library(env):
    cfg, lib, ids = env
    cfg.folders = []
    state = run(cfg, LocalSource(lib))
    assert state["last_attempt"]["result"] == "ok", state
    text = all_text(notes(cfg))
    for canary in ("alphacanary", "personalcanary", "decoycanary", "rootcanary"):
        assert canary in text
    for canary in ("trashedcanary", "deletedcanary"):
        assert canary not in text
    assert {"Loose/note.md", "Personal/Diary/note.md", "Personal/Work/Decoy/note.md",
            "Work/Projects/Alpha plan/note.md"} <= note_paths(cfg)
    assert "entire library" in (notes(cfg) / "INDEX.md").read_text()


def test_same_paths_in_both_modes(env, tmp_path):
    cfg, lib, ids = env
    cfg.folders = []
    run(cfg, LocalSource(lib))
    everything = note_paths(cfg)

    sel = Config(folders=[["Work", "Projects"], ["Personal"]],
                 output_dir=tmp_path / "out2", cache_dir=tmp_path / "cache2")
    src = LocalSource(lib)
    assert run(sel, src)["last_attempt"]["result"] == "ok"
    selected = note_paths(sel)
    assert selected == {p for p in everything if p.startswith(("Work/Projects/", "Personal/"))}
    assert set(src.fetched) == {ids["Alpha"], ids["Spec"], ids["Diary"], ids["Decoy"]}


def test_overlapping_selection_dedupes(env):
    cfg, lib, ids = env
    cfg.folders = [["Work"], ["Work", "Projects"]]
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["documents"] == 4


def test_doc_named_like_folder_gets_suffix(env):
    cfg, lib, ids = env
    cfg.folders = []
    u = fixtures.Library(lib).notebook("Work", "", [{"typed": "clashcanary"}], key="clash")
    run(cfg, LocalSource(lib))
    assert (notes(cfg) / f"Work--{u[:8]}" / "note.md").exists()
    assert (notes(cfg) / "Work" / "Projects" / "Alpha plan" / "note.md").exists()


def test_config_folders_parsing():
    assert parse_folders({}) == [] and parse_folders({"folders": []}) == []
    assert parse_folders({"folders": ["Work/Projects", ["A", "B"]]}) == [["Work", "Projects"], ["A", "B"]]
    assert parse_folders({"folders": "Work"}) == [["Work"]]
    for bad in ({"folders": [""]}, {"folders": [" / "]}):
        with pytest.raises(ValueError):
            parse_folders(bad)


# --- result lines of `penside sync` ---

@pytest.mark.parametrize("tty", [False, True])
def test_sync_result_lines_have_timestamps_in_log(env, monkeypatch, capsys, tty):
    from penside import cli
    cfg, lib, _ = env
    monkeypatch.setattr(cli.config_mod, "load", lambda: cfg)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty, raising=False)
    stamp = "" if tty else r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} "
    info, error = ("", "") if tty else ("INFO ", "ERROR ")
    assert cli.main(["sync", "--no-ocr", "--from-dir", str(lib)]) == 0
    assert re.match(stamp + info + "ok via local: 4 docs", capsys.readouterr().out)
    assert cli.main(["sync", "--no-ocr", "--from-dir", str(lib.parent / "missing")]) == 0
    assert re.match(stamp + info + "offline: ", capsys.readouterr().err)
    cfg.folders = [["Nope"]]
    assert cli.main(["sync", "--no-ocr", "--from-dir", str(lib)]) == 1
    assert re.match(stamp + error + "error: ", capsys.readouterr().err)


# --- excluded folders ---

def test_exclude_from_whole_library(env):
    cfg, lib, ids = env
    cfg.folders, cfg.exclude = [], [["Work", "Projects"]]
    src = LocalSource(lib)
    assert run(cfg, src)["last_attempt"]["result"] == "ok"
    assert set(src.fetched) == {ids[k] for k in ("Meeting", "Meeting2", "Diary", "Decoy", "Loose")}
    text = all_text(cfg.output_dir)  # notes, INDEX.md and STATUS.md
    assert "zebracanary" in text and "alphacanary" not in text and "Projects" not in text
    assert not (notes(cfg) / "Work" / "Projects").exists()
    assert "Work / Empty (empty folder)" in text


def test_exclude_matches_full_path(env):
    cfg, lib, _ = env
    cfg.folders, cfg.exclude = [], [["Work"]]
    run(cfg, LocalSource(lib))
    assert note_paths(cfg) == {"Loose/note.md", "Personal/Diary/note.md", "Personal/Work/Decoy/note.md"}


def test_exclude_wins_over_folders(env):
    cfg, lib, ids = env
    cfg.exclude = [["Work", "Projects"]]
    src = LocalSource(lib)
    run(cfg, src)
    assert set(src.fetched) == {ids["Meeting"], ids["Meeting2"]}
    cfg.folders, cfg.exclude = [["Work", "Projects"]], [["Work"]]
    assert run(cfg, LocalSource(lib))["last_success"]["documents"] == 0


def test_new_exclude_removes_notes_and_cache(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    assert "alphacanary" in all_text(notes(cfg))
    cfg.exclude = [["Work", "Projects"]]
    src = LocalSource(lib)
    assert run(cfg, src)["last_success"]["removed"] == 2
    assert src.fetched == [] and "alphacanary" not in all_text(notes(cfg))
    assert not any((cfg.cache_dir / "derived" / ids[k]).exists() for k in ("Alpha", "Spec"))


def test_unknown_exclude_warns_and_continues(env, caplog):
    cfg, lib, _ = env
    cfg.exclude = [["Work", "Nope"]]
    state = run(cfg, LocalSource(lib))
    assert state["last_attempt"]["result"] == "ok" and state["last_success"]["documents"] == 4
    assert any("'Work/Nope' not found" in r.getMessage() for r in caplog.records)
    assert "Nope" not in all_text(cfg.output_dir)


def test_exclude_covers_all_folders_with_that_path(env, caplog):
    cfg, lib, ids = env
    lib_ = fixtures.Library(lib)
    twin = lib_.folder("Projects", ids["Work"], key="twin")
    lib_.notebook("Twin", twin, [{"typed": "twincanary"}])
    cfg.exclude = [["Work", "Projects"]]
    assert run(cfg, LocalSource(lib))["last_success"]["documents"] == 2
    assert "twincanary" not in all_text(notes(cfg)) and not caplog.records


def test_folder_with_only_excluded_content_is_not_called_empty(env):
    cfg, lib, _ = env
    cfg.folders, cfg.exclude = [], [["Outer", "Private"]]
    lib_ = fixtures.Library(lib)
    lib_.notebook("Secret", lib_.folder("Private", lib_.folder("Outer")), [{"typed": "secretcanary"}])
    run(cfg, LocalSource(lib))
    index = (notes(cfg) / "INDEX.md").read_text()
    assert "Outer" not in index and "Work / Empty (empty folder)" in index


def test_config_exclude(tmp_path):
    from penside import config
    toml = tmp_path / "config.toml"
    toml.write_text("folders = []\n")
    assert config.load(toml).exclude == []
    toml.write_text('exclude = ["Work/Private", ["A", "B"]]\n')
    assert config.load(toml).exclude == [["Work", "Private"], ["A", "B"]] and config.load(toml).folders == []
    assert parse_folders({"exclude": "Work"}, "exclude") == [["Work"]]
    with pytest.raises(ValueError, match="'exclude'"):
        parse_folders({"exclude": [""]}, "exclude")


# --- ssh transport, with a fake ssh that serves tar output from the fixture dir ---

class FakeSsh:
    def __init__(self, lib: Path, reachable=("10.11.99.1",)):
        self.lib, self.reachable, self.calls, self.stdouts = lib, reachable, [], []

    def __call__(self, args, timeout, stdout=None):
        """Runs the real remote command locally with sh, against the fixture dir."""
        self.calls.append(args)
        self.stdouts.append(stdout)
        host, command = args[-2].split("@")[1], args[-1]
        if host not in self.reachable:
            return 255, b"", b"ssh: connect to host port 22: Operation timed out"
        p = subprocess.run(["sh", "-c", command.replace(XOCHITL, str(self.lib))],
                           stdout=stdout or subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout or b"", p.stderr


def test_ssh_source_end_to_end(env):
    cfg, lib, _ = env
    fake = FakeSsh(lib, reachable=("192.168.1.50",))
    src = SshSource(["10.11.99.1", "192.168.1.50"], Path("/k"), runner=fake)
    state = run(cfg, src)
    assert state["last_success"]["host"] == "192.168.1.50"  # fell back to Wi-Fi
    assert "alphacanary" in all_text(notes(cfg))
    commands = {c[-1] for c in fake.calls}
    allowed = {"true", metadata_command()} | {doc_command(u) for u in
                                              [p.stem for p in lib.glob("*.metadata")]}
    assert commands <= allowed
    assert all("BatchMode=yes" in c for c in fake.calls)
    assert not (cfg.cache_dir / "metadata-scratch").exists()
    assert not (cfg.cache_dir / "raw").exists() or not any((cfg.cache_dir / "raw").iterdir())


def test_ssh_offline_and_injection(env):
    cfg, lib, _ = env
    src = SshSource(["10.11.99.1"], Path("/k"), runner=FakeSsh(lib, reachable=()))
    with pytest.raises(Offline):
        src.connect()
    with pytest.raises(DeviceError):
        doc_command("x; rm -rf /")
    with pytest.raises(DeviceError):
        doc_command("../" + "0" * 36)


def test_ssh_auth_failure_is_error_not_offline(env):
    cfg, lib, _ = env

    def runner(args, timeout, stdout=None):
        return 255, b"", b"root@10.11.99.1: Permission denied (publickey)."
    src = SshSource(["10.11.99.1"], Path("/k"), runner=runner)
    with pytest.raises(DeviceError):
        src.connect()


@pytest.mark.skipif(not MAC, reason="Apple Vision only on macOS")
def test_handwriting_ocr_end_to_end(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib), ocr=True)
    md = next(p for p in notes(cfg).rglob("note.md") if ids["Meeting"] in p.read_text()).read_text()
    page2 = md.split("## Page 2")[1].split("## Page 3")[0]
    assert "Handwriting (OCR" in page2 and "Nina" in page2
    assert "pages/0002.png" in page2
    # typed text not duplicated as OCR
    assert "Handwriting" not in md.split("## Page 1")[1].split("## Page 2")[0]


def test_legacy_v5_page_renders(env):
    cfg, lib, ids = env
    u = fixtures.Library(lib).notebook("Legacy", ids["Work"], [{"v5": "Call Lena Monday"}, {"typed": "newer page"}])
    state = run(cfg, LocalSource(lib), ocr=MAC)
    assert state["last_attempt"]["result"] == "ok", state
    md = (notes(cfg) / "Work" / "Legacy" / "note.md").read_text()
    assert "could not render" not in md and "newer page" in md
    from PIL import Image
    img = Image.open(notes(cfg) / "Work" / "Legacy" / "pages" / "0001.png")
    assert img.size == (1404, 1872) and img.getextrema()[0] < 50  # has dark ink
    if MAC:
        assert "Lena" in md.split("## Page 1")[1].split("## Page 2")[0]
        from penside.convert import Derived
        status = sync._ocr_status(Derived.load(cfg.cache_dir / "derived" / u / "derived.json"), True)
        assert status.startswith("OCR ") and "chars on 1/2 pages" in status, status


def test_pixel_eraser_page_renders(env):
    """rmc crashes on pixel-eraser strokes ("'int' object is not iterable"); penside works around it."""
    cfg, lib, ids = env
    fixtures.Library(lib).notebook("Erased", ids["Work"], [{"ink": "Ask Nina Friday", "eraser": True}, {"eraser": True}])
    state = run(cfg, LocalSource(lib))
    assert state["last_attempt"]["result"] == "ok", state
    md = (notes(cfg) / "Work" / "Erased" / "note.md").read_text()
    assert "could not render" not in md, md
    from PIL import Image
    pages = notes(cfg) / "Work" / "Erased" / "pages"
    assert Image.open(pages / "0001.png").convert("L").getextrema()[0] < 50  # ink survives
    assert Image.open(pages / "0002.png").convert("L").getextrema()[0] > 200  # eraser alone draws nothing dark


def test_verbose_prints_one_line_per_doc(env, capsys):
    cfg, lib, _ = env
    from penside import cli
    toml = cfg.output_dir.parent / "cfg.toml"
    toml.write_text(f'folders = ["Work"]\noutput_dir = "{cfg.output_dir}"\ncache_dir = "{cfg.cache_dir}"\n')
    from penside import config as config_mod
    old = config_mod.CONFIG_PATH
    config_mod.CONFIG_PATH = toml
    try:
        assert cli.main(["sync", "-v", "--no-ocr", "--from-dir", str(lib)]) == 0
        first = capsys.readouterr().out.splitlines()
        assert cli.main(["sync", "-v", "--no-ocr", "--from-dir", str(lib)]) == 0
        second = capsys.readouterr().out.splitlines()
    finally:
        config_mod.CONFIG_PATH = old
        import logging
        rm_log = logging.getLogger("penside")
        rm_log.handlers.clear()
        rm_log.setLevel(logging.NOTSET)
    docs = [l for l in first if l.startswith("[")]
    assert len(docs) == 4 and all(" new " in l for l in docs)
    assert any("Work / Projects / Alpha plan" in l and "1 page," in l for l in docs)
    assert all("OCR off" in l for l in docs)
    assert sum(" cached " in l for l in second) == 4


def test_reader_warnings_name_doc_and_mark_page(env, monkeypatch, caplog):
    cfg, lib, ids = env
    import logging
    import rmscene
    real = rmscene.read_tree

    def noisy(f):
        logging.getLogger("rmscene.tagged_block_reader").warning("Some data has not been read.")
        return real(f)
    monkeypatch.setattr(rmscene, "read_tree", noisy)
    with caplog.at_level(logging.WARNING):
        run(cfg, LocalSource(lib))
    md = (notes(cfg) / "Work" / "Projects" / "Alpha plan" / "note.md").read_text()
    assert "Reader warning: Some data has not been read." in md and "alphacanary" in md
    msgs = [r.getMessage() for r in caplog.records if r.name == "penside.convert"]
    assert any(m.startswith("Work / Projects / Alpha plan [") and "page 1: Some data" in m for m in msgs)
    assert not any(r.name.startswith("rmscene") for r in caplog.records)  # no context-free duplicate


def test_render_error_says_where(env):
    cfg, lib, ids = env
    pages = page_ids(json.loads((lib / f"{ids['Alpha']}.content").read_text()))
    (lib / ids["Alpha"] / f"{pages[0]}.rm").write_bytes(b"garbage, not a scene file")
    run(cfg, LocalSource(lib))
    md = (notes(cfg) / "Work" / "Projects" / "Alpha plan" / "note.md").read_text()
    assert "could not render (" in md and ".py:" in md and " in " in md


def test_unmarked_cache_is_preserved(env):
    cfg, lib, _ = env
    scratch = cfg.cache_dir / "metadata-scratch"
    scratch.mkdir(parents=True)
    (scratch / "keep").write_text("private")
    assert run(cfg, LocalSource(lib))["last_attempt"]["result"] == "error"
    assert (scratch / "keep").read_text() == "private"
    assert list(cfg.cache_dir.iterdir()) == [scratch]


def test_config_ocr_engine(tmp_path):
    from penside import config as config_mod
    toml = tmp_path / "c.toml"
    toml.write_text('folders = []\n')
    assert config_mod.load(toml).ocr_engine == "livetext"
    toml.write_text('folders = []\nocr_engine = "Vision"\n')
    assert config_mod.load(toml).ocr_engine == "vision"
    toml.write_text('folders = []\nocr_engine = "tesseract"\n')
    with pytest.raises(ValueError, match="ocr_engine"):
        config_mod.load(toml)


def test_ocr_falls_back_to_vision_without_live_text(tmp_path, monkeypatch):
    from PIL import Image, ImageDraw
    from penside import convert
    png = tmp_path / "p.png"
    img = Image.new("L", (400, 300), 255)
    ImageDraw.Draw(img).line((50, 150, 350, 150), fill=0, width=4)
    img.save(png)
    calls = []

    def fake(image, languages, engine):
        calls.append(engine)
        if engine == "livetext":
            raise ImportError("no Live Text")
        assert image.size[0] < 400  # cropped to the ink
        return ["text"]
    monkeypatch.setattr(convert, "recognize", fake)
    monkeypatch.setattr(convert, "_livetext_ok", None)
    assert convert.ocr(png, ["en-US"]) == ["text"]
    assert convert.ocr(png, ["en-US"]) == ["text"]
    assert calls == ["livetext", "vision", "vision"]  # Live Text is not retried on every page
    assert convert.ocr(png, ["en-US"], engine="vision") == ["text"]


def test_ocr_skips_blank_page(tmp_path):
    from PIL import Image
    from penside import convert
    png = tmp_path / "blank.png"
    Image.new("L", (100, 100), 255).save(png)
    assert convert.ocr(png, []) == []


# --- one failing document must not block the mirror ---

class FailingSource(LocalSource):
    def __init__(self, root: Path, failing=()):
        super().__init__(root)
        self.failing = set(failing)

    def fetch_doc(self, uuid: str, dest: Path) -> None:
        if uuid in self.failing:
            self.fetched.append(uuid)
            raise DeviceError("transfer timed out")
        super().fetch_doc(uuid, dest)


def alpha_md(cfg) -> str:
    return (notes(cfg) / "Work" / "Projects" / "Alpha plan" / "note.md").read_text()


def bump(lib: Path, uuid: str, last_modified: str) -> None:
    m = json.loads((lib / f"{uuid}.metadata").read_text())
    m["lastModified"] = last_modified
    (lib / f"{uuid}.metadata").write_text(json.dumps(m))


def test_failing_document_publishes_the_rest(env):
    cfg, lib, ids = env
    state = run(cfg, FailingSource(lib, [ids["Alpha"]]))
    a = state["last_attempt"]
    assert a["result"] == "partial" and "Alpha plan" in a["message"] and "transfer timed out" in a["message"]
    assert state["last_success"]["failed"] == 1
    text = all_text(notes(cfg))
    assert "Drawing review" in text and "alphacanary" not in text
    assert "Alpha plan" in (notes(cfg) / "INDEX.md").read_text()
    assert "Could not fetch this document" in alpha_md(cfg)
    assert ids["Alpha"] in state["failed"]
    assert "partial" in (cfg.output_dir / "STATUS.md").read_text()


def test_failing_update_keeps_last_good_version(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    old = json.loads((lib / f"{ids['Alpha']}.metadata").read_text())["lastModified"]
    bump(lib, ids["Alpha"], "1800000000000")
    state = run(cfg, FailingSource(lib, [ids["Alpha"]]))
    assert state["last_attempt"]["result"] == "partial"
    md = alpha_md(cfg)
    assert "alphacanary" in md and "Could not update this document" in md and "may be out of date" in md
    assert f"Tablet lastModified: {old}" in md


def test_failed_document_retried_with_backoff(env):
    cfg, lib, ids = env
    run(cfg, FailingSource(lib, [ids["Alpha"]]))
    src = FailingSource(lib, [ids["Alpha"]])
    state = run(cfg, src)
    assert src.fetched == [] and state["last_attempt"]["result"] == "partial"  # still backing off
    assert state["failed"][ids["Alpha"]]["attempts"] == 1

    state["failed"][ids["Alpha"]]["next_try"] = 0
    sync.save_state(cfg, state, write_status=False)
    src = FailingSource(lib, [ids["Alpha"]])
    state = run(cfg, src)
    assert src.fetched == [ids["Alpha"]] and state["failed"][ids["Alpha"]]["attempts"] == 2

    state["failed"][ids["Alpha"]]["next_try"] = 0
    sync.save_state(cfg, state, write_status=False)
    src = LocalSource(lib)
    state = run(cfg, src)
    assert src.fetched == [ids["Alpha"]]
    assert state["last_attempt"]["result"] == "ok" and state["failed"] == {}
    assert "alphacanary" in alpha_md(cfg) and "Could not" not in alpha_md(cfg)


def test_changed_document_is_retried_at_once(env):
    cfg, lib, ids = env
    run(cfg, FailingSource(lib, [ids["Alpha"]]))
    bump(lib, ids["Alpha"], "1800000000000")
    src = LocalSource(lib)
    state = run(cfg, src)
    assert src.fetched == [ids["Alpha"]] and state["last_attempt"]["result"] == "ok"


def test_converter_crash_publishes_the_rest(env, monkeypatch):
    from penside import convert
    cfg, lib, ids = env
    real = convert.convert

    def crash(raw, uuid, *args, **kwargs):
        if uuid == ids["Alpha"]:
            raise OSError("disk full")
        return real(raw, uuid, *args, **kwargs)
    monkeypatch.setattr(convert, "convert", crash)
    state = run(cfg, LocalSource(lib))
    assert state["last_attempt"]["result"] == "partial" and "disk full" in state["last_attempt"]["message"]
    assert "Drawing review" in all_text(notes(cfg))
    assert not (cfg.cache_dir / "derived" / f".{ids['Alpha']}.tmp").exists()


def test_connection_lost_mid_sync_is_offline(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    before = all_text(notes(cfg))
    bump(lib, ids["Alpha"], "1800000000000")
    fake = FakeSsh(lib)

    def dropping(args, timeout, stdout=None):
        if args[-1] == doc_command(ids["Alpha"]):
            return 255, b"", b"client_loop: send disconnect: Broken pipe"
        return fake(args, timeout, stdout)
    state = run(cfg, SshSource(["10.11.99.1"], Path("/k"), runner=dropping))
    assert state["last_attempt"]["result"] == "offline" and "connection lost" in state["last_attempt"]["message"]
    assert all_text(notes(cfg)) == before


# --- the notes tree is only rebuilt when something changed ---

def test_unchanged_sync_does_not_rebuild(env):
    cfg, lib, ids = env
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["rebuilt"] is True
    inode = notes(cfg).stat().st_ino
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["rebuilt"] is False and state["last_success"]["documents"] > 0
    assert notes(cfg).stat().st_ino == inode

    bump(lib, ids["Alpha"], "1800000000000")  # a real change rebuilds
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["rebuilt"] is True and notes(cfg).stat().st_ino != inode


def test_rename_and_scope_change_rebuild(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    m = json.loads((lib / f"{ids['Alpha']}.metadata").read_text())
    m["visibleName"] = "Beta plan"  # metadata only: no re-render, but a new path
    (lib / f"{ids['Alpha']}.metadata").write_text(json.dumps(m))
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["rebuilt"] is True
    assert (notes(cfg) / "Work" / "Projects" / "Beta plan" / "note.md").is_file()
    cfg.folders = []
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["rebuilt"] is True and "personalcanary" in all_text(notes(cfg))


def test_missing_mirror_is_rebuilt(env):
    import shutil
    cfg, lib, _ = env
    run(cfg, LocalSource(lib))
    shutil.rmtree(notes(cfg))
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["rebuilt"] is True and (notes(cfg) / "INDEX.md").is_file()


def test_files_carry_tablet_mtime(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    alpha = notes(cfg) / "Work" / "Projects" / "Alpha plan"
    for p in [alpha, alpha / "note.md", *alpha.rglob("*.png")]:
        assert p.stat().st_mtime == 1700000000, p
    assert not (alpha / "stamp.json").exists() and not (alpha / "derived.json").exists()


def test_mirror_is_independent_of_cache(env):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    png = next((notes(cfg) / "Work" / "Projects" / "Alpha plan" / "pages").glob("*.png"))
    cached = cfg.cache_dir / "derived" / ids["Alpha"] / "pages" / png.name
    before = cached.read_bytes()
    png.write_bytes(b"edited")
    assert cached.read_bytes() == before


def test_copy_fallback_without_clonefile(env, monkeypatch):
    cfg, lib, _ = env

    def no_clone(src, dst):
        raise OSError(45, "Operation not supported")
    monkeypatch.setattr(sync, "_clonefile", no_clone)
    run(cfg, LocalSource(lib))
    assert "alphacanary" in all_text(notes(cfg))
    assert list(notes(cfg).rglob("*.png"))
    assert not list(notes(cfg).rglob("stamp.json"))


def test_finder_metadata_does_not_force_rebuild(env):
    cfg, lib, _ = env
    run(cfg, LocalSource(lib))
    (notes(cfg) / "Work" / ".DS_Store").write_bytes(b"finder")
    assert run(cfg, LocalSource(lib))["last_success"]["rebuilt"] is False


# --- transfers: streamed to disk, only the files conversion reads ---

def test_transfers_stream_to_files(env):
    cfg, lib, _ = env
    fake = FakeSsh(lib)
    run(cfg, SshSource(["10.11.99.1"], Path("/k"), runner=fake))
    tars = [out for args, out in zip(fake.calls, fake.stdouts) if args[-1] != "true"]
    assert tars and all(out is not None and not isinstance(out, int) for out in tars)  # never piped into memory
    assert not list(cfg.cache_dir.rglob("*.tar"))


def test_fetch_skips_thumbnails_and_caches(env, tmp_path):
    cfg, lib, ids = env
    u = ids["Spec"]
    for junk in (f"{u}.thumbnails", f"{u}.cache", f"{u}.highlights", f"{u}.textconversion"):
        (lib / junk).mkdir()
        (lib / junk / "x.png").write_bytes(b"junk")
    (lib / f"{u}.pagedata").write_text("Blank")
    src = SshSource(["10.11.99.1"], Path("/k"), runner=FakeSsh(lib))
    src.connect()
    dest = tmp_path / "raw"
    src.fetch_doc(u, dest)
    assert sorted(p.name for p in dest.iterdir()) == [u, f"{u}.content", f"{u}.pdf"]
    local = tmp_path / "local"
    LocalSource(lib).fetch_doc(u, local)
    assert sorted(p.name for p in local.iterdir()) == [u, f"{u}.content", f"{u}.pdf"]


# --- OCR sees only handwriting; typed text comes from the file ---

def test_ink_image_leaves_out_typed_text(tmp_path):
    from penside import convert
    typed_only, mixed, ink_only = tmp_path / "t.rm", tmp_path / "m.rm", tmp_path / "i.rm"
    fixtures.write_rm(typed_only, typed="Typed agenda for the quarterly review")
    fixtures.write_rm(mixed, typed="Typed agenda", ink="Ask Nina")
    fixtures.write_rm(ink_only, ink="Ask Nina")

    assert convert.render_page(typed_only, tmp_path / "t.png", tmp_path / "t-ink.png")
    assert convert.prepare_for_ocr(tmp_path / "t.png") is not None       # page image shows the text
    assert convert.prepare_for_ocr(tmp_path / "t-ink.png") is None       # ink image doesn't

    convert.render_page(mixed, tmp_path / "m.png", tmp_path / "m-ink.png")
    convert.render_page(ink_only, tmp_path / "i.png")
    from PIL import Image, ImageChops
    # same handwriting, same place, nothing else
    assert ImageChops.difference(Image.open(tmp_path / "m-ink.png").convert("L"),
                                 Image.open(tmp_path / "i.png").convert("L")).getbbox() is None

    convert.render_page(ink_only, tmp_path / "i2.png", tmp_path / "i2-ink.png")
    assert not (tmp_path / "i2-ink.png").exists()  # no typed text: the page image is used for OCR


def test_ocr_runs_on_ink_image(env, monkeypatch):
    from penside import convert
    cfg, lib, ids = env
    seen = []

    def fake_ocr(path, languages, engine="livetext"):
        seen.append((path.name, path.exists()))
        return ["Drawing review"] if path.name == "0001.png" else []
    monkeypatch.setattr(convert, "ocr", fake_ocr)
    run(cfg, LocalSource(lib), ocr=True)
    assert (".0001-ink.png", True) in seen   # Meeting page 1 has typed text
    assert ("0002.png", True) in seen        # page 2 is ink only
    assert not list(cfg.cache_dir.rglob(".*-ink.png")) and not list(notes(cfg).rglob(".*-ink.png"))


def test_older_renderings_kept_when_still_valid(env, monkeypatch):
    from penside import convert
    cfg, lib, ids = env
    sketch = fixtures.Library(lib).notebook("Sketch", ids["Work"], [{"ink": "Ask Nina"}])
    monkeypatch.setattr(convert, "CONVERTER_VERSION", 5)
    run(cfg, LocalSource(lib))
    monkeypatch.setattr(convert, "CONVERTER_VERSION", 7)
    src = LocalSource(lib)
    run(cfg, src)
    # redone: notebooks with typed text (v5 OCR'd it) and PDFs (now drawn on the page, with text);
    # kept: notebooks with handwriting only
    assert ids["Meeting"] in src.fetched and ids["Spec"] in src.fetched and sketch not in src.fetched
    stamp = json.loads((cfg.cache_dir / "derived" / sketch / "stamp.json").read_text())
    assert stamp["converter"] == 7
    src = LocalSource(lib)
    run(cfg, src)
    assert src.fetched == []


@pytest.mark.skipif(not MAC, reason="Apple Vision only on macOS")
@pytest.mark.parametrize("typed", [
    "Q3 budget: 12,500 EUR (approx.) - see O'Neil's mail",  # OCR drops the apostrophe: no exact match
    "Ideas for the offsite in Lisbon, including a long sentence that runs well past the width "
    "of the page so that it has to wrap onto another line",  # wrapped: OCR returns part of it
])
def test_typed_text_not_repeated_by_ocr(env, typed):
    cfg, lib, ids = env
    fixtures.Library(lib).notebook("Mixed", ids["Work"], [{"typed": typed, "ink": "Ask Nina"}])
    run(cfg, LocalSource(lib), ocr=True)
    md = (notes(cfg) / "Work" / "Mixed" / "note.md").read_text()
    ocr = md.split("Handwriting (OCR")[1]
    assert "Nina" in ocr
    assert typed.split()[1].casefold() not in ocr.casefold()  # "budget" / "for"


# --- PDFs: ink on the page, PDF text, original page numbers ---

def test_page_entries_map_to_original_pages():
    from penside.convert import page_entries
    cpages = {"cPages": {"pages": [
        {"id": "a", "idx": {"value": "ba"}, "redir": {"value": 0}},
        {"id": "new", "idx": {"value": "bb"}},                       # added on the tablet
        {"id": "b", "idx": {"value": "bc"}, "redir": {"value": 1}},
    ]}}
    assert page_entries(cpages) == [("a", 0), ("new", None), ("b", 1)]
    no_map = {"cPages": {"pages": [{"id": "a", "idx": {"value": "ba"}}, {"id": "b", "idx": {"value": "bb"}}]}}
    assert page_entries(no_map) == [("a", 0), ("b", 1)]
    legacy = {"pages": ["a", "new", "b"], "redirectionPageMap": [0, -1, 1]}
    assert page_entries(legacy) == [("a", 0), ("new", None), ("b", 1)]
    assert page_entries({"pages": ["a", "b"], "redirectionPageMap": []}) == [("a", 0), ("b", 1)]


def pdf_notes(cfg, name="Paper"):
    return (notes(cfg) / "Work" / name / "note.md").read_text()


@pytest.mark.parametrize("legacy", [False, True])
def test_pdf_text_and_original_pages(env, legacy):
    cfg, lib, ids = env
    fixtures.Library(lib).pdf_doc("Paper", ids["Work"], [["Introduction zebrafish"], ["## Page 9 trap", "Results"]],
                                  [(0, {}), (None, {"v5": "Ask Nina"}), (1, {})], legacy=legacy)
    run(cfg, LocalSource(lib))
    md = pdf_notes(cfg)
    page1, page2, page3 = md.split("## Page 1\n")[1].split("## Page 2\n")[0], *md.split("## Page 2\n")[1].split("## Page 3\n")
    assert "_Original page 1_" in page1 and "### PDF text" in page1 and "Introduction zebrafish" in page1
    assert "added on the tablet" in page2 and "PDF text" not in page2
    assert "_Original page 2_" in page3 and "\\## Page 9 trap" in page3 and "Results" in page3
    assert len(re.findall(r"^## Page \d+$", md, re.MULTILINE)) == 3  # the PDF line didn't become a page


def test_legacy_ink_drawn_on_pdf_page(env, monkeypatch):
    from PIL import Image
    from penside import convert
    cfg, lib, ids = env
    seen = []
    monkeypatch.setattr(convert, "ocr", lambda path, languages, engine="livetext": seen.append(path) or [])
    u = fixtures.Library(lib).pdf_doc("Paper", ids["Work"], [["Printed heading on the page"]], [(0, {"v5": "Ask Nina"})])
    run(cfg, LocalSource(lib), ocr=True)
    img = Image.open(notes(cfg) / "Work" / "Paper" / "pages" / "0001.png").convert("L")
    assert img.size == (1404, 1872)
    # A4 is fit to the screen height and centered: PDF text at (60pt, 100pt) lands near (173, 222) px
    assert img.crop((160, 180, 500, 230)).getextrema()[0] < 100     # printed text is there
    assert img.crop((50, 410, 460, 500)).getextrema()[0] < 100      # so is the ink
    assert img.crop((0, 0, 30, 1872)).getextrema() == (255, 255)    # margin left of the centered page
    assert [p.name for p in seen if u in str(p)] == [".0001-ink.png"]  # OCR read the ink alone
    assert "ink only" not in pdf_notes(cfg)


def test_current_format_ink_drawn_on_pdf_page(env, monkeypatch):
    from PIL import Image
    from penside import convert
    cfg, lib, ids = env
    seen = []
    monkeypatch.setattr(convert, "ocr", lambda path, languages, engine="livetext": seen.append(path) or [])
    u = fixtures.Library(lib).pdf_doc("Paper", ids["Work"], [["Printed heading on the page"]], [(0, {"ink": "Ask Nina"})])
    run(cfg, LocalSource(lib), ocr=True)
    img = Image.open(notes(cfg) / "Work" / "Paper" / "pages" / "0001.png").convert("L")
    # A4 at 226 dpi; ink in tablet pixels from the top of the page's center line
    assert img.size == (round(595 * 226 / 72), round(842 * 226 / 72))
    assert img.crop((180, 270, 600, 320)).getextrema()[0] < 100   # PDF text at (60pt, 100pt)
    # "Ask Nina" is at x -643..-256 from the center line, y 422..490: page pixels 291..678 across
    assert img.crop((300, 425, 670, 490)).getextrema()[0] < 100
    assert img.crop((700, 420, 1860, 500)).getextrema()[0] > 200   # and not shifted right of it
    assert [p.name for p in seen if u in str(p)] == [".0001-ink.png"]
    assert "ink only" not in pdf_notes(cfg)


def test_landscape_pdf_ink_shown_alone(env):
    cfg, lib, ids = env
    fixtures.Library(lib).pdf_doc("Paper", ids["Work"], [["Wide"]], [(0, {"v5": "Ask Nina"})], orientation="landscape")
    run(cfg, LocalSource(lib))
    assert "ink only, without the PDF page under it" in pdf_notes(cfg)


def test_unreadable_pdf_keeps_ink(env):
    cfg, lib, ids = env
    u = fixtures.Library(lib).pdf_doc("Paper", ids["Work"], [["x"]], [(0, {"v5": "Ask Nina"})])
    (lib / f"{u}.pdf").write_bytes(b"not a pdf")
    state = run(cfg, LocalSource(lib))
    assert state["last_attempt"]["result"] == "ok"
    md = pdf_notes(cfg)
    assert "pages/0001.png" in md and "PDF text" not in md


# --- atomic swap, dropped documents, readable dates, USB-first host key ---

def test_swap_dirs_exchanges_in_one_step(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(); b.mkdir()
    (a / "A").touch(); (b / "B").touch()
    assert sync._swap_dirs(a, b) is MAC
    if MAC:
        assert [p.name for p in a.iterdir()] == ["B"] and [p.name for p in b.iterdir()] == ["A"]


def test_rebuild_swaps_without_notes_ever_missing(env, monkeypatch):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    swapped = []
    real = sync._swap_dirs

    def spy(a, b):
        ok = real(a, b)
        swapped.append(ok)
        assert notes(cfg).is_dir()  # still there right after the swap
        return ok
    monkeypatch.setattr(sync, "_swap_dirs", spy)
    bump(lib, ids["Alpha"], "1800000000000")
    run(cfg, LocalSource(lib))
    assert swapped == [MAC]
    assert "alphacanary" in alpha_md(cfg)
    assert not (cfg.output_dir / ".notes.building").exists() and not (cfg.output_dir / ".notes.old").exists()


def test_rebuild_without_atomic_swap(env, monkeypatch):
    cfg, lib, ids = env
    run(cfg, LocalSource(lib))
    monkeypatch.setattr(sync, "_swap_dirs", lambda a, b: False)
    bump(lib, ids["Alpha"], "1800000000000")
    assert run(cfg, LocalSource(lib))["last_attempt"]["result"] == "ok"
    assert "alphacanary" in alpha_md(cfg)
    assert not (cfg.output_dir / ".notes.building").exists() and not (cfg.output_dir / ".notes.old").exists()


def test_documents_under_missing_folder_are_reported(env, caplog):
    import logging
    cfg, lib, ids = env
    cfg.folders = []
    lib_ = fixtures.Library(lib)
    lib_.notebook("Orphan", "0" * 8 + "-0000-0000-0000-" + "0" * 12, [{"typed": "orphancanary"}])
    gone = lib_.folder("Old stuff", "trash")
    lib_.notebook("In trashed folder", gone, [{"typed": "trashfoldercanary"}])
    with caplog.at_level(logging.WARNING):
        state = run(cfg, LocalSource(lib))
    assert state["last_success"]["skipped"] == 1  # the orphan, not the trashed folder's document
    assert any("Orphan" in r.getMessage() and "not mirrored" in r.getMessage() for r in caplog.records)
    assert "1 document(s) not mirrored" in (cfg.output_dir / "STATUS.md").read_text()
    text = all_text(notes(cfg))
    assert "orphancanary" not in text and "trashfoldercanary" not in text


def test_no_skipped_line_when_nothing_dropped(env):
    cfg, lib, _ = env
    state = run(cfg, LocalSource(lib))
    assert state["last_success"]["skipped"] == 0
    assert "not mirrored" not in (cfg.output_dir / "STATUS.md").read_text()


def test_note_has_readable_date(env):
    from datetime import datetime
    cfg, lib, _ = env
    run(cfg, LocalSource(lib))
    expected = datetime.fromtimestamp(1700000000).astimezone().isoformat(timespec="seconds")
    md = alpha_md(cfg)
    assert f"- Last modified: {expected}" in md and "- Tablet lastModified: 1700000000000" in md


def test_mcp_summary_still_reads_dates(env):
    from penside.mcp_server import Notes, _summary
    cfg, lib, _ = env
    run(cfg, LocalSource(lib))
    n = Notes(cfg.output_dir)
    s = _summary(n, notes(cfg) / "Work" / "Projects" / "Alpha plan")
    assert s["modified"].startswith("2023-11-14T22:13:20") and s["title"] == "Alpha plan"


def test_wifi_refused_until_host_key_pinned(env, monkeypatch):
    cfg, lib, _ = env
    fake = FakeSsh(lib, reachable=("192.168.1.50",))  # USB unplugged, Wi-Fi up
    src = SshSource(["10.11.99.1", "192.168.1.50"], Path("/k"), runner=fake, pin_host="10.11.99.1")
    monkeypatch.setattr(SshSource, "host_key_pinned", staticmethod(lambda: False))
    with pytest.raises(DeviceError, match="first sync over USB"):
        src.connect()
    assert not any("192.168.1.50" in a[-2] for a in fake.calls)  # never even tried
    monkeypatch.setattr(SshSource, "host_key_pinned", staticmethod(lambda: True))
    assert src.connect() == "192.168.1.50"


def test_usb_may_pin_the_first_time(env, monkeypatch):
    cfg, lib, _ = env
    monkeypatch.setattr(SshSource, "host_key_pinned", staticmethod(lambda: False))
    src = SshSource(["10.11.99.1", "192.168.1.50"], Path("/k"), runner=FakeSsh(lib), pin_host="10.11.99.1")
    assert src.connect() == "10.11.99.1"
