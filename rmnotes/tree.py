"""Turn xochitl metadata into the set of documents under the selected folder."""

from __future__ import annotations

from dataclasses import dataclass


class ScopeError(Exception):
    pass


@dataclass
class Doc:
    uuid: str
    name: str
    folder: list[str]        # path relative to the selected folder
    last_modified: str


def _alive(meta: dict) -> bool:
    return not meta.get("deleted") and meta.get("parent") != "trash"


def resolve(metadata: dict[str, dict], folder_path: list[str]) -> tuple[str, list[Doc], list[list[str]]]:
    """Return (root_uuid, docs, empty_folder_paths) for the subtree at folder_path."""
    folders = {u: m for u, m in metadata.items() if m.get("type") == "CollectionType" and _alive(m)}

    # Find the selected folder by walking name segments from the library root.
    parent = ""
    for seg in folder_path:
        matches = [u for u, m in folders.items() if m.get("parent", "") == parent and m.get("visibleName") == seg]
        if not matches:
            raise ScopeError(f"folder {'/'.join(folder_path)!r} not found on tablet (stopped at {seg!r})")
        if len(matches) > 1:
            raise ScopeError(f"folder name {seg!r} is ambiguous ({len(matches)} folders with that name)")
        parent = matches[0]
    root = parent

    # Collect descendants. Walk each item's parent chain up to root; detect cycles.
    def rel_path(uuid: str) -> list[str] | None:
        path, seen, cur = [], set(), metadata[uuid].get("parent", "")
        while cur != root:
            if cur in seen or cur not in folders:
                return None  # outside scope, trashed ancestor, orphan or cycle
            seen.add(cur)
            path.append(folders[cur]["visibleName"])
            cur = folders[cur].get("parent", "")
        return list(reversed(path))

    docs, folder_paths, nonempty = [], [], set()
    for uuid, meta in metadata.items():
        if uuid == root or not _alive(meta):
            continue
        rel = rel_path(uuid)
        if rel is None:
            continue
        if meta.get("type") == "DocumentType":
            docs.append(Doc(uuid, meta.get("visibleName") or uuid, rel, str(meta.get("lastModified", ""))))
            for i in range(len(rel) + 1):
                nonempty.add(tuple(rel[:i]))
        elif meta.get("type") == "CollectionType":
            folder_paths.append(rel + [meta.get("visibleName", uuid)])
    empty = [p for p in folder_paths if tuple(p) not in nonempty]
    docs.sort(key=lambda d: (d.folder, d.name.lower()))
    return root, docs, empty
