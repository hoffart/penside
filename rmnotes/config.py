"""Load ~/.config/rmnotes/config.toml."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("RMNOTES_CONFIG", "~/.config/rmnotes/config.toml")).expanduser()

EXAMPLE = """\
# rmnotes configuration
folder = "Work"                 # tablet folder to mirror; use "Work/Projects" or ["Work", "Projects"] for nested
usb_host = "10.11.99.1"
wifi_host = ""                  # e.g. "192.168.1.50" (fixed IP); empty = USB only
identity_file = "~/.ssh/rmnotes"
output_dir = "~/RMNotes"
languages = ["en-US", "de-DE"]  # Apple Vision OCR languages
"""


@dataclass
class Config:
    folder: list[str]
    usb_host: str = "10.11.99.1"
    wifi_host: str = ""
    identity_file: Path = Path("~/.ssh/rmnotes").expanduser()
    output_dir: Path = Path("~/RMNotes").expanduser()
    languages: list[str] = field(default_factory=lambda: ["en-US", "de-DE"])
    cache_dir: Path = Path("~/Library/Caches/rmnotes").expanduser()

    @property
    def hosts(self) -> list[str]:
        return [h for h in (self.usb_host, self.wifi_host) if h]


def parse_folder(value) -> list[str]:
    parts = value.split("/") if isinstance(value, str) else list(value)
    parts = [p.strip() for p in parts if isinstance(p, str) and p.strip()]
    if not parts:
        raise ValueError("config: 'folder' must name a tablet folder (syncing the whole device is not supported)")
    return parts


def load(path: Path = CONFIG_PATH) -> Config:
    if not path.exists():
        raise FileNotFoundError(f"No config at {path}. Run `rmnotes init` to create one.")
    data = tomllib.loads(path.read_text())
    cfg = Config(folder=parse_folder(data.get("folder", "")))
    for key in ("usb_host", "wifi_host"):
        if key in data:
            setattr(cfg, key, str(data[key]).strip())
    for key in ("identity_file", "output_dir", "cache_dir"):
        if key in data:
            setattr(cfg, key, Path(data[key]).expanduser())
    if "languages" in data:
        cfg.languages = list(data["languages"])
    return cfg
