import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

from rmnotes import sync
from rmnotes.config import Config, parse_folder
from rmnotes.convert import page_ids
from rmnotes.device import DeviceError, LocalSource, Offline, SshSource, doc_command, metadata_command
from rmnotes.tree import ScopeError, resolve

sys.path.insert(0, str(Path(__file__).parent))
import fixtures  # noqa: E402

MAC = sys.platform == "darwin"


@pytest.fixture
def env(tmp_path):
    lib = tmp_path / "xochitl"
    ids = fixtures.build(lib)
    cfg = Config(folder=["Work"], output_dir=tmp_path / "out", cache_dir=tmp_path / "cache")
    return cfg, lib, ids


def all_text(root: Path) -> str:
    return "\n".join(p.read_text() for p in root.rglob("*.md"))


def notes(cfg) -> Path:
    return cfg.output_dir / "notes"


def run(cfg, source, ocr=False):
    state = sync.run(cfg, source, do_ocr=ocr)
    return state


def test_scope_only_selected_folder(env):
    cfg, lib, ids = env
    src = LocalSource(lib)
    state = run(cfg, src)
    assert state["last_attempt"]["result"] == "ok", state
    text = all_text(notes(cfg))
    for canary in ("alphacanary", "zebracanary", "Drawing review"):
        assert canary in text
    for canary in ("personalcanary", "decoycanary", "trashedcanary", "deletedcanary"):
        assert canary not in text
    # Never even fetched out-of-scope bodies.
    assert set(src.fetched) == {ids["Meeting"], ids["Meeting2"], ids["Alpha"], ids["Spec"]}
    assert (notes(cfg) / "Projects" / "Spec" / "original.pdf").exists()
    assert "Empty (empty folder)" in (notes(cfg) / "INDEX.md").read_text()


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
    assert not (notes(cfg) / "Projects" / "Alpha plan").exists()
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
    assert [p.name for p in notes(cfg).iterdir()] == ["INDEX.md"]


def test_render_failure_still_lists_page(env):
    cfg, lib, ids = env
    pages = page_ids(json.loads((lib / f"{ids['Alpha']}.content").read_text()))
    (lib / ids["Alpha"] / f"{pages[0]}.rm").write_bytes(b"garbage, not a scene file")
    state = run(cfg, LocalSource(lib))
    assert state["last_attempt"]["result"] == "ok"
    md = (notes(cfg) / "Projects" / "Alpha plan" / "note.md").read_text()
    assert "## Page 1" in md and "could not render" in md


def test_local_edits_are_overwritten(env):
    cfg, lib, _ = env
    run(cfg, LocalSource(lib))
    f = notes(cfg) / "Projects" / "Alpha plan" / "note.md"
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
    _, docs, _ = resolve(md, ["Work"])
    assert docs == []
    with pytest.raises(ScopeError):
        resolve(md, ["Nope"])


# --- ssh transport, with a fake ssh that serves tar output from the fixture dir ---

class FakeSsh:
    def __init__(self, lib: Path, reachable=("10.11.99.1",)):
        self.lib, self.reachable, self.calls = lib, reachable, []

    def __call__(self, args, timeout):
        self.calls.append(args)
        host, command = args[-2].split("@")[1], args[-1]
        if host not in self.reachable:
            return 255, b"", b"ssh: connect to host port 22: Operation timed out"
        if command == "true":
            return 0, b"", b""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            pattern = "*.metadata" if command == metadata_command() else command.split("-- ")[1]
            for p in sorted(self.lib.glob(pattern)):
                tf.add(p, arcname=p.name)
        return 0, buf.getvalue(), b""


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

    def runner(args, timeout):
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
