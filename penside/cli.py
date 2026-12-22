"""penside command line."""

from __future__ import annotations

import argparse
import logging
import os
import plistlib
import subprocess
import sys
from pathlib import Path

from . import config as config_mod
from . import sync
from .device import LocalSource, SshSource

LABEL = "org.penside.sync"
PLIST = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
LOG = Path("~/Library/Logs/penside.log").expanduser()
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"


def cmd_init(args) -> int:
    path = config_mod.CONFIG_PATH
    if path.exists():
        print(f"Config already exists: {path}")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(config_mod.EXAMPLE)
    print(f"Wrote {path} — edit 'folders' (and 'wifi_host' if you use Wi-Fi).")
    return 0


def _print_result(message: str, level: int = logging.INFO, file=None) -> None:
    """Print a sync result; with a timestamp, like log messages, unless it goes to a terminal
    (the scheduled job's output is the log file)."""
    file = file or sys.stdout
    if not file.isatty():
        record = logging.LogRecord(__name__, level, __file__, 0, message, None, None)
        message = logging.Formatter(LOG_FORMAT).format(record)
    print(message, file=file)


def cmd_sync(args) -> int:
    cfg = config_mod.load()
    source = LocalSource(Path(args.from_dir)) if args.from_dir else SshSource(cfg.hosts, cfg.identity_file, pin_host=cfg.usb_host)
    state = sync.run(cfg, source, do_ocr=not args.no_ocr)
    a, s = state.get("last_attempt", {}), state.get("last_success", {})
    if a.get("result") in ("ok", "partial"):
        failed = f", {s['failed']} failed" if s.get("failed") else ""
        unchanged = " (unchanged)" if s.get("rebuilt") is False else ""
        _print_result(f"{a['result']} via {s['host']}: {s['documents']} docs, {s['pages']} pages, "
                      f"{s['changed']} changed, {s['removed']} removed{failed}, {s['seconds']}s → "
                      f"{cfg.output_dir / 'notes'}{unchanged}")
        if a["result"] == "partial":
            _print_result(f"partial: {a.get('message', '')}", logging.WARNING, sys.stderr)
        return 0
    offline = a.get("result") == "offline"
    _print_result(f"{a.get('result')}: {a.get('message', '')}", logging.INFO if offline else logging.ERROR, sys.stderr)
    return 0 if offline else 1


def cmd_status(args) -> int:
    cfg = config_mod.load()
    status = cfg.output_dir / "STATUS.md"
    print(status.read_text() if status.exists() else "No sync has run yet.")
    return 0


def cmd_schedule(args) -> int:
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    if args.action == "remove":
        PLIST.unlink(missing_ok=True)
        print("Scheduled sync removed.")
        return 0
    config_mod.load()  # fail early on a bad config
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    if "PENSIDE_CONFIG" in os.environ:
        env["PENSIDE_CONFIG"] = os.environ["PENSIDE_CONFIG"]
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "penside", "sync"],
        "StartInterval": args.interval,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "EnvironmentVariables": env,
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    }))
    r = subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"launchctl bootstrap failed: {r.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"Scheduled every {args.interval}s ({PLIST}); log: {LOG}")
    return 0


def cmd_ocr_test(args) -> int:
    """Compare OCR engines, with and without preprocessing, on page PNGs."""
    from . import convert

    try:
        languages = config_mod.load().languages
    except (FileNotFoundError, ValueError):
        languages = config_mod.Config().languages
    for png in args.images:
        path = Path(png).expanduser()
        if not path.is_file():
            print(f"not a file: {path}", file=sys.stderr)
            return 2
        print(f"=== {path}")
        prepared = convert.prepare_for_ocr(path)
        for engine in convert.OCR_ENGINES:
            for label, image in (("raw", path), ("prepared", prepared)):
                print(f"--- {engine}, {label}")
                if image is None:
                    print("(no ink)")
                    continue
                try:
                    lines = convert.recognize(image, languages, engine)
                except Exception as e:
                    print(f"(failed: {type(e).__name__}: {e})")
                    continue
                print("\n".join(lines) if lines else "(no text)")
        print()
    return 0


def cmd_mcp(args) -> int:
    from . import mcp_server  # imported here: the MCP SDK is only needed for this command

    mcp_server.run(config_mod.load().output_dir)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="penside", description="Mirror reMarkable notes to the Mac (read-only).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create a config file").set_defaults(func=cmd_init)
    s = sub.add_parser("sync", help="sync once")
    s.add_argument("--no-ocr", action="store_true", help="skip handwriting recognition")
    s.add_argument("-v", "--verbose", action="store_true", help="print progress, one line per document")
    s.add_argument("--from-dir", help=argparse.SUPPRESS)  # local xochitl copy, for testing
    s.set_defaults(func=cmd_sync)
    sub.add_parser("status", help="show last sync status").set_defaults(func=cmd_status)
    sc = sub.add_parser("schedule", help="install/remove the background job")
    sc.add_argument("action", choices=["install", "remove"])
    sc.add_argument("--interval", type=int, default=300, help="seconds between syncs (default 300)")
    sc.set_defaults(func=cmd_schedule)
    o = sub.add_parser("ocr-test", help="compare OCR engines on page PNGs")
    o.add_argument("images", nargs="+", help="page PNGs, e.g. ~/Penside/notes/.../pages/0001.png")
    o.set_defaults(func=cmd_ocr_test)
    sub.add_parser("mcp", help="run a read-only MCP server (stdio) for agents").set_defaults(func=cmd_mcp)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format=LOG_FORMAT)
    for h in logging.getLogger().handlers:
        h.setLevel(logging.WARNING)  # progress lines go only to the -v handler below
    if getattr(args, "verbose", False):
        logging.raiseExceptions = False  # e.g. `penside sync -v | head` closing the pipe
        rm_log = logging.getLogger("penside")
        rm_log.setLevel(logging.INFO)
        if not any(h.get_name() == "progress" for h in rm_log.handlers):
            progress = logging.StreamHandler(sys.stdout)
            progress.set_name("progress")
            progress.setFormatter(logging.Formatter("%(message)s"))
            progress.addFilter(lambda r: r.levelno == logging.INFO)
            rm_log.addHandler(progress)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError) as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
