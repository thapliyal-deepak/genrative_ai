"""Console entry point for the web tray — AIGenesis-Web.exe.

Double-click and the browser opens on the job service. Its own executable
rather than a shortcut carrying `aigenesis-cli.exe serve-web`, because people
look for a program in the program folder: a parameter on another exe is
discoverable only by whoever wrote the shortcut.

Console on purpose. The window is the service's log, and closing it stops the
service — which is what anyone expects of a server they started themselves. The
Start Menu entry launches it minimised, so the browser is what you see.

Import-light for the same reason cli.py is: argparse and the whole FastAPI
stack should not load before --help can answer.
"""
from __future__ import annotations

import sys

# A console whose code page is cp1252 — the default a double-clicked exe gets —
# raises UnicodeEncodeError on the first arrow or ellipsis in a log line. Same
# three lines as cli.py, for the same reason.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    import argparse

    p = argparse.ArgumentParser(
        prog="AIGenesis-Web",
        description="Generate in your browser, on this machine.")
    p.add_argument("--port", type=int, default=8190,
                   help="port to bind (default: 8190; ComfyUI holds 8188)")
    p.add_argument("--host", default="127.0.0.1",
                   help="address to bind (default: 127.0.0.1; use 0.0.0.0 to "
                        "let other machines reach it)")
    p.add_argument("--no-browser", action="store_true",
                   help="bind the port but do not open a browser")
    p.add_argument("--db", default="", help="job database (default: per-user)")
    args = p.parse_args()

    try:
        from services.web import serve
    except ImportError as exc:
        print(f"This build is missing the web service ({exc}).", file=sys.stderr)
        return 2
    return serve(host=args.host, port=args.port,
                 open_browser=not args.no_browser, db_path=args.db or None)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # Ctrl+C in the window it lives in is how this is meant to end, not a
        # traceback the user has to read past.
        print("\nStopped.")
        sys.exit(0)
