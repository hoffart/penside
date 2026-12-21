"""Read-only access to the tablet's xochitl directory.

Only two fixed commands ever run on the tablet, both read-only:
  1. tar all *.metadata files
  2. tar the files of one document (UUID validated by regex)
"""

from __future__ import annotations

import io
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


def doc_command(uuid: str) -> str:
    return f"cd {XOCHITL} && tar -cf - -- {check_uuid(uuid)}*"


def _safe_extract(data: bytes, dest: Path, prefix: str | None = None) -> list[str]:
    names = []
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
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


class SshSource:
    def __init__(self, hosts: list[str], identity_file: Path, user: str = "root", runner=None):
        self.hosts = hosts
        self.identity_file = identity_file
        self.user = user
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
            "-o", "HostKeyAlias=rmnotes-tablet",  # USB and Wi-Fi share one pinned host key (old name kept so existing pins stay valid)
            f"{self.user}@{host}", command,
        ]

    @staticmethod
    def _subprocess_run(args: list[str], timeout: int) -> tuple[int, bytes, bytes]:
        p = subprocess.run(args, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr

    def connect(self) -> str:
        """Pick the first reachable host (USB first, then Wi-Fi)."""
        errors = []
        for host in self.hosts:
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
        raise Offline("; ".join(errors) or "no hosts configured")

    def _tar(self, command: str, timeout: int) -> bytes:
        assert self.host, "connect() first"
        try:
            code, out, err = self._run(self.ssh_args(self.host, command), timeout)
        except subprocess.TimeoutExpired as e:
            raise DeviceError("transfer timed out") from e
        if code == 255:  # ssh's own error (connection dropped); auth was checked in connect()
            msg = err.decode(errors="replace").strip().splitlines()[-1:] or ["exit 255"]
            raise Offline(f"{self.host}: connection lost: {msg[0][:200]}")
        if code != 0:
            raise DeviceError(f"remote command failed (exit {code}): {err.decode(errors='replace').strip()[:200]}")
        return out

    def list_metadata(self, scratch: Path) -> dict[str, dict]:
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True)
        names = _safe_extract(self._tar(metadata_command(), 120), scratch)
        return _parse_metadata_dir(names, scratch)

    def fetch_doc(self, uuid: str, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        _safe_extract(self._tar(doc_command(uuid), 600), dest, prefix=check_uuid(uuid))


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
        for p in self.root.glob(f"{uuid}*"):
            if p.is_dir():
                shutil.copytree(p, dest / p.name, dirs_exist_ok=True)
            else:
                shutil.copy2(p, dest / p.name)
