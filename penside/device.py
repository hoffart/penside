"""Read-only access to the tablet's xochitl directory.

Only two fixed commands ever run on the tablet, both read-only:
  1. tar all *.metadata files
  2. tar the files of one document that penside reads (UUID validated by regex)
Archives are streamed to a file on disk, never held in memory.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

XOCHITL = "/home/root/.local/share/remarkable/xochitl"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class Offline(Exception):
    """No route to the tablet (asleep, unplugged, Wi-Fi off)."""


class DeviceError(Exception):
    """Connected, but a command failed. Never treated as 'empty'."""


def check_uuid(uuid: str) -> str:
    if not UUID_RE.match(uuid):
        raise DeviceError(f"refusing invalid document id {uuid!r}")
    return uuid


def metadata_command() -> str:
    return f"cd {XOCHITL} && tar -cf - -- *.metadata"


def doc_parts(uuid: str) -> list[str]:
    """The files of one document that conversion reads: structure, original PDF/EPUB, pages.
    Not thumbnails, caches, highlights or text conversions."""
    u = check_uuid(uuid)
    return [f"{u}.content", f"{u}.pdf", f"{u}.epub", u]


def doc_command(uuid: str) -> str:
    parts = " ".join(doc_parts(uuid))
    return f"cd {XOCHITL} && tar -cf - -- $(for f in {parts}; do [ -e $f ] && echo $f; done)"


def _safe_extract(archive: Path, dest: Path, prefix: str | None = None) -> list[str]:
    names = []
    with tarfile.open(archive) as tf:
        for m in tf.getmembers():
            if not (m.isfile() or m.isdir()):
                continue  # no symlinks, devices, etc.
            if m.name.startswith("/") or ".." in Path(m.name).parts:
                raise DeviceError(f"unsafe path in archive: {m.name!r}")
            if prefix and not m.name.startswith(prefix):
                raise DeviceError(f"unexpected file in archive: {m.name!r}")
            tf.extract(m, dest, filter="data")
            names.append(m.name)
    return names


def _parse_metadata_dir(names: list[str], root: Path) -> dict[str, dict]:
    out = {}
    for name in names:
        if not name.endswith(".metadata"):
            continue
        uuid = name[: -len(".metadata")]
        try:
            out[uuid] = json.loads((root / name).read_text())
        except (OSError, json.JSONDecodeError) as e:
            raise DeviceError(f"unreadable metadata {uuid}: {e}") from e
    return out


HOST_KEY_ALIAS = "rmnotes-tablet"  # USB and Wi-Fi share one pinned host key (old name kept so existing pins stay valid)


class SshSource:
    def __init__(self, hosts: list[str], identity_file: Path, user: str = "root", runner=None,
                 pin_host: str | None = None):
        """pin_host: the only host over which the tablet's host key may be pinned the first time
        (USB, a direct cable); other hosts are used only once a key is pinned."""
        self.hosts = hosts
        self.identity_file = identity_file
        self.user = user
        self.pin_host = pin_host
        self.host: str | None = None
        self._run = runner or self._subprocess_run

    def ssh_args(self, host: str, command: str) -> list[str]:
        return [
            "ssh", "-i", str(self.identity_file),
            "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes",
            "-o", "ConnectTimeout=3",
            "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"HostKeyAlias={HOST_KEY_ALIAS}",
            f"{self.user}@{host}", command,
        ]

    @staticmethod
    def _subprocess_run(args: list[str], timeout: int, stdout=None) -> tuple[int, bytes, bytes]:
        """Run ssh; its output goes to the open file `stdout` if given, else is returned."""
        p = subprocess.run(args, stdout=stdout or subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout or b"", p.stderr

    @staticmethod
    def host_key_pinned() -> bool:
        """Whether known_hosts already holds the tablet's key (under the shared alias)."""
        try:
            return subprocess.run(["ssh-keygen", "-F", HOST_KEY_ALIAS], capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def connect(self) -> str:
        """Pick the first reachable host (USB first, then Wi-Fi)."""
        errors = []
        unpinned = False
        for host in self.hosts:
            if self.pin_host and host != self.pin_host and not self.host_key_pinned():
                unpinned = True  # never trust whatever key answers on the network the first time
                continue
            try:
                code, _, err = self._run(self.ssh_args(host, "true"), 15)
            except subprocess.TimeoutExpired:
                errors.append(f"{host}: timeout")
                continue
            if code == 0:
                self.host = host
                return host
            msg = err.decode(errors="replace").strip().splitlines()[-1:] or [f"exit {code}"]
            if "Permission denied" in msg[0] or "Host key verification failed" in msg[0]:
                raise DeviceError(f"{host}: {msg[0]} (check key setup / host key)")
            errors.append(f"{host}: {msg[0]}")
        if unpinned:
            raise DeviceError("the tablet's host key is not pinned yet: run the first sync over USB "
                              f"({self.pin_host}); Wi-Fi is used after that" + (f" ({'; '.join(errors)})" if errors else ""))
        raise Offline("; ".join(errors) or "no hosts configured")

    def _tar(self, command: str, timeout: int, archive: Path) -> None:
        """Run a tar command on the tablet, streaming the archive into the file `archive`."""
        assert self.host, "connect() first"
        try:
            with archive.open("wb") as out:
                code, _, err = self._run(self.ssh_args(self.host, command), timeout, out)
        except subprocess.TimeoutExpired as e:
            raise DeviceError("transfer timed out") from e
        if code == 255:  # ssh's own error (connection dropped); auth was checked in connect()
            msg = err.decode(errors="replace").strip().splitlines()[-1:] or ["exit 255"]
            raise Offline(f"{self.host}: connection lost: {msg[0][:200]}")
        if code != 0:
            raise DeviceError(f"remote command failed (exit {code}): {err.decode(errors='replace').strip()[:200]}")

    def list_metadata(self, scratch: Path) -> dict[str, dict]:
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True)
        archive = scratch / ".metadata.tar"
        try:
            self._tar(metadata_command(), 120, archive)
            names = _safe_extract(archive, scratch)
        finally:
            archive.unlink(missing_ok=True)
        return _parse_metadata_dir(names, scratch)

    def fetch_doc(self, uuid: str, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        archive = dest / f".{check_uuid(uuid)}.tar"  # the prefix check below keeps it out of the extraction
        try:
            self._tar(doc_command(uuid), 600, archive)
            _safe_extract(archive, dest, prefix=uuid)
        finally:
            archive.unlink(missing_ok=True)


class LocalSource:
    """Reads a xochitl-layout directory on disk (tests, or a manual copy)."""

    def __init__(self, root: Path):
        self.root = root
        self.host = "local"
        self.fetched: list[str] = []

    def connect(self) -> str:
        if not self.root.is_dir():
            raise Offline(f"{self.root} not found")
        return "local"

    def list_metadata(self, scratch: Path) -> dict[str, dict]:
        names = [p.name for p in self.root.glob("*.metadata")]
        return _parse_metadata_dir(names, self.root)

    def fetch_doc(self, uuid: str, dest: Path) -> None:
        check_uuid(uuid)
        self.fetched.append(uuid)
        dest.mkdir(parents=True, exist_ok=True)
        for p in (self.root / name for name in doc_parts(uuid)):
            if not p.exists():
                continue
            if p.is_dir():
                shutil.copytree(p, dest / p.name, dirs_exist_ok=True)
            else:
                shutil.copy2(p, dest / p.name)
