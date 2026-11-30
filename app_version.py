"""Application identity — the name and version, in one place.

Imported by the app (main.py, ui/), the first-run installer (launcher.py) and
the standalone setup script, so a release touches one file instead of a dozen
string literals. Deliberately import-free: it must be safe to read before Qt,
config, or anything else is loaded, and PyInstaller picks it up from whichever
entry point pulls it in. Named app_version, not version: PyInstaller flattens
every bundled package into one module namespace, where a plain `version` is the
kind of name a dependency can quietly shadow.

Bumping a release: change VERSION here, add the matching section to
CHANGELOG.md + RELEASE_NOTES.md, then tag the commit vX.Y.Z.

Test builds carry the *upcoming* version with a -beta suffix (0.3.4-beta) and
stay on it across rebuilds — the suffix is dropped and the tag cut only when
that version actually ships, so testing does not mint a tag per build.
"""
from __future__ import annotations

APP_NAME = "AIGenesis"
VERSION  = "0.3.4-beta"

# Packaging convention — same value, the name tools look for.
__version__ = VERSION

# What the UI shows: "v0.3.4-beta".
VERSION_LABEL = f"v{VERSION}"
