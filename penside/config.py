"""Load ~/.config/penside/config.toml."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("PENSIDE_CONFIG", "~/.config/penside/config.toml")).expanduser()
LEGACY_CONFIG_PATH = Path("~/.config/remarkdown/config.toml").expanduser()  # before the rename to penside

EXAMPLE = """\
# penside configuration
folders = ["Work"]              # tablet folders to mirror ("Work/Projects" for nested); [] or omit = whole library
usb_host = "10.11.99.1"
wifi_host = ""                  # e.g. "192.168.1.50" (fixed IP); empty = USB only
identity_file = "~/.ssh/penside"
output_dir = "~/Penside"
languages = ["en-US", "de-DE"]  # OCR languages
ocr_engine = "livetext"         # "livetext" (Apple Live Text, better on handwriting) or "vision"
"""


@dataclass
class Config:
    folders: list[list[str]] = field(default_factory=list)  # tablet paths; [] = whole library
    usb_host: str = "10.11.99.1"
    wifi_host: str = ""
    identity_file: Path = Path("~/.ssh/penside").expanduser()
    output_dir: Path = Path("~/Penside").expanduser()
    languages: list[str] = field(default_factory=lambda: ["en-US", "de-DE"])
    cache_dir: Path = Path("~/Library/Caches/penside").expanduser()
    ocr_engine: str = "livetext"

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
        if path == CONFIG_PATH and LEGACY_CONFIG_PATH.exists():
            raise FileNotFoundError(f"No config at {path}, but found {LEGACY_CONFIG_PATH} from before remarkdown "
                                    f"was renamed to penside. Move it to {path}.")
        raise FileNotFoundError(f"No config at {path}. Run `penside init` to create one.")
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
    if "ocr_engine" in data:
        engine = str(data["ocr_engine"]).strip().lower()
        if engine not in ("livetext", "vision"):
            raise ValueError(f"config: ocr_engine must be \"livetext\" or \"vision\", not {data['ocr_engine']!r}")
        cfg.ocr_engine = engine
    return cfg
