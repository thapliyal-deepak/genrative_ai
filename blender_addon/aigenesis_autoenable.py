"""Enable the AIGenesis Bridge addon, so a deployment needs no per-user click.

Dropped into a Blender "scripts/startup" folder by the installer. Three things
here are not optional:

  * register(), because Blender 4.5 refuses a startup script without one
    ("has no register function, this is now a requirement").

  * putting the addons directory on sys.path first. addon_utils.modules() finds
    the addon by scanning directories, but enable() imports it by name, and at
    startup that directory is not importable yet — enable() fails with
    "No module named 'aigenesis_bridge'" and returns None, silently.

  * scanning *every* script path rather than only the user one. The installer
    places the addon machine-wide, in the folder named by BLENDER_SYSTEM_SCRIPTS,
    so that one copy serves every user of the machine. Looking only at
    bpy.utils.user_resource() — as the per-user PowerShell deployment did — finds
    nothing there, and the failure is the silent kind described above.

default_set=True writes the addon into the user's preferences, so after the
first launch it is enabled the ordinary way and this script is only a safety
net. It is idempotent: enabling an enabled addon does nothing.
"""
import os
import sys

import addon_utils
import bpy

ADDON = "aigenesis_bridge"


def _addon_dirs():
    """Every "addons" directory Blender scans — user, system and bundled."""
    for base in bpy.utils.script_paths():
        got = os.path.join(base, "addons")
        if os.path.isdir(got):
            yield got


def register():
    for got in _addon_dirs():
        if got not in sys.path:
            sys.path.append(got)
    if ADDON in {m.__name__ for m in addon_utils.modules()}:
        addon_utils.enable(ADDON, default_set=True, persistent=True)


def unregister():
    pass
