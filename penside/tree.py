"""Turn xochitl metadata into the set of documents in scope (whole library or selected folders, minus excluded ones)."""

from __future__ import annotations

from dataclasses import dataclass


class ScopeError(Exception):
    pass


@dataclass
class Doc:
    uuid: str
    name: str
    folder: list[str]        # folder path from the library root ([] = top level)
    last_modified: str


def _alive(meta: dict) -> bool:
    return not meta.get("deleted") and meta.get("parent") != "trash"


def resolve(metadata: dict[str, dict], folders: list[list[str]] | None,
            skipped: list[Doc] | None = None, exclude: list[list[str]] | None = None,
            unmatched: list[list[str]] | None = None) -> tuple[list[Doc], list[list[str]]]:
    """Return (docs, empty_folder_paths), all with full paths from the library root.

    folders=None mirrors the whole library; otherwise only the subtrees of the given folder paths.
    Live documents left out because a folder above them is missing or loops are added to `skipped`
    (whole library only: with folders set, such a document can't be placed in or out of scope).
    Documents in a trashed or deleted folder are left out silently, as on the tablet.

    Folders in `exclude` are left out with everything below them, even inside `folders`. If several
    folders have an excluded path, all of them are; paths that match none are added to `unmatched`.
    """
    coll = {u: m for u, m in metadata.items() if m.get("type") == "CollectionType" and _alive(m)}

    selected: set[str] | None = None
    if folders is not None:
        selected = set()
        for folder_path in folders:
            parent = ""
            for seg in folder_path:
                matches = [u for u, m in coll.items() if m.get("parent", "") == parent and m.get("visibleName") == seg]
                if not matches:
                    raise ScopeError(f"folder {'/'.join(folder_path)!r} not found on tablet (stopped at {seg!r})")
                if len(matches) > 1:
                    raise ScopeError(f"folder name {seg!r} is ambiguous ({len(matches)} folders with that name)")
                parent = matches[0]
            selected.add(parent)

    excluded: set[str] = set()
    for folder_path in exclude or []:
        found = {""}
        for seg in folder_path:
            found = {u for u, m in coll.items() if m.get("parent", "") in found and m.get("visibleName") == seg}
        if not found and unmatched is not None:
            unmatched.append(folder_path)
        excluded |= found

    def meta_type(uuid: str) -> str:
        return metadata[uuid].get("type", "")

    def chain(uuid: str) -> tuple[list[str], set[str]] | None:
        """Folder names from the library root down to uuid's parent, plus those folders' uuids."""
        path, seen, cur = [], set(), metadata[uuid].get("parent", "")
        while cur != "":
            if cur in seen or cur not in coll:
                if skipped is not None and folders is None and meta_type(uuid) == "DocumentType" and (
                        cur in seen or cur not in metadata):
                    skipped.append(Doc(uuid, metadata[uuid].get("visibleName") or uuid, [],
                                       str(metadata[uuid].get("lastModified", ""))))
                return None  # trashed ancestor (silent), or missing folder / cycle (reported)
            seen.add(cur)
            path.append(coll[cur]["visibleName"])
            cur = coll[cur].get("parent", "")
        return list(reversed(path)), seen

    docs, folder_paths, nonempty = [], [], set()
    for uuid, meta in metadata.items():
        if not _alive(meta):
            continue
        c = chain(uuid)
        if c is None:
            continue
        path, ancestors = c
        if selected is not None and not (ancestors & selected or uuid in selected):
            continue
        if uuid in excluded or ancestors & excluded:
            for i in range(len(path) + 1):
                nonempty.add(tuple(path[:i]))  # don't call the folders above it empty
            continue
        if meta.get("type") == "DocumentType":
            if selected is not None and not ancestors & selected:
                continue
            docs.append(Doc(uuid, meta.get("visibleName") or uuid, path, str(meta.get("lastModified", ""))))
            for i in range(len(path) + 1):
                nonempty.add(tuple(path[:i]))
        elif meta.get("type") == "CollectionType":
            folder_paths.append(path + [meta.get("visibleName", uuid)])
    empty = sorted(p for p in folder_paths if tuple(p) not in nonempty)
    docs.sort(key=lambda d: (d.folder, d.name.lower()))
    return docs, empty
