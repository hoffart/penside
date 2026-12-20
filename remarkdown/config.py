"""Load ~/.config/remarkdown/config.toml."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("REMARKDOWN_CONFIG", "~/.config/remarkdown/config.toml")).expanduser()

EXAMPLE = """\
# remarkdown configuration
folders = ["Work"]              # tablet folders to mirror ("Work/Projects" for nested); [] or omit = whole library
usb_host = "10.11.99.1"
wifi_host = ""                  # e.g. "192.168.1.50" (fixed IP); empty = USB only
identity_file = "~/.ssh/remarkdown"
output_dir = "~/Remarkdown"
languages = ["en-US", "de-DE"]  # Apple Vision OCR languages
"""


@dataclass
class Config:
    folders: list[list[str]] = field(default_factory=list)  # tablet paths; [] = whole library
    usb_host: str = "10.11.99.1"
    wifi_host: str = ""
    identity_file: Path = Path("~/.ssh/remarkdown").expanduser()
    output_dir: Path = Path("~/Remarkdown").expanduser()
    languages: list[str] = field(default_factory=lambda: ["en-US", "de-DE"])
    cache_dir: Path = Path("~/Library/Caches/remarkdown").expanduser()

    @property
    def hosts(self) -> list[str]:
        return [h for h in (self.usb_host, self.wifi_host) if h]


def parse_folder(value) -> list[str]:
    parts = value.split("/") if isinstance(value, str) else list(value)
    parts = [p.strip() for p in parts if isinstance(p, str) and p.strip()]
    if not parts:
        raise ValueError("config: 'folders' entries must name a tablet folder (use an empty list for the whole library)")
    return parts


def parse_folders(data: dict) -> list[list[str]]:
    """Tablet folders to mirror; [] means the whole library."""
    if "folder" in data:
        raise ValueError("config: 'folder' was replaced by folders = [\"X\"] (empty list or omitted = whole library)")
    if "mode" in data:
        raise ValueError("config: 'mode' is gone; list folders in 'folders', or leave it empty/omit it for the whole library")
    raw = data.get("folders", [])
    if isinstance(raw, str):
        raw = [raw]
    return [parse_folder(f) for f in raw]


def load(path: Path | None = None) -> Config:
    path = path or CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(f"No config at {path}. Run `remarkdown init` to create one.")
    data = tomllib.loads(path.read_text())
    cfg = Config(folders=parse_folders(data))
    for key in ("usb_host", "wifi_host"):
        if key in data:
            setattr(cfg, key, str(data[key]).strip())
    for key in ("identity_file", "output_dir", "cache_dir"):
        if key in data:
            setattr(cfg, key, Path(data[key]).expanduser())
    if "languages" in data:
        cfg.languages = list(data["languages"])
    return cfg
