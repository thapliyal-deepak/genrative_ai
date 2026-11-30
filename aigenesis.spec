# -*- mode: python ; coding: utf-8 -*-
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

HERE = Path(SPEC).parent  # noqa: F821

# The exe and dist-folder names come from the same constant the UI uses, so a
# rename is one edit. build.py imports it too and checks for the exe by that
# name, so the two can't drift apart silently.
sys.path.insert(0, str(HERE))
from app_version import APP_NAME

block_cipher = None

def _try_collect(fn, *args, **kwargs):
    """Silently skip if a package isn't installed in the build Python."""
    try:
        return list(fn(*args, **kwargs))
    except Exception:
        return []


def _qt_webengine_binaries():
    """Explicitly collect QtWebEngineProcess.exe and the two WebEngine DLLs.

    All three go into the PySide6/ subfolder of _internal so Qt's internal
    path resolution finds them without needing QTWEBENGINEPROCESS_PATH in
    simple cases.  The rthook_webengine runtime hook covers the remaining gap.
    """
    try:
        import PySide6
        pyside6_dir = Path(PySide6.__file__).parent
        result = []

        # QtWebEngineProcess.exe — the Chromium renderer subprocess
        for c in [
            pyside6_dir / "QtWebEngineProcess.exe",
            pyside6_dir / "Qt" / "bin" / "QtWebEngineProcess.exe",
        ]:
            if c.exists():
                result.append((str(c), "PySide6"))
                break

        # Core WebEngine DLLs — loaded via LoadLibrary at runtime, not via import
        for dll in ("Qt6WebEngineCore.dll", "Qt6WebEngineWidgets.dll"):
            p = pyside6_dir / dll
            if p.exists():
                result.append((str(p), "PySide6"))

        return result
    except Exception:
        pass
    return []


def _qt_webengine_runtime_dlls():
    """Collect DLLs that QtWebEngine loads at runtime (not via import) so PyInstaller
    misses them in its dependency scan.  Most critical:
      opengl32sw.dll  — software OpenGL fallback; needed on machines without a GPU
                        or with broken/missing GPU drivers (VMs, locked-down corporate PCs).
      msvcp140*.dll / vcruntime140*.dll — VC++ 2019 runtime bundled with PySide6;
                        machines that never had a C++ app installed may lack these.
    """
    result = []
    try:
        import PySide6
        pyside6_dir = Path(PySide6.__file__).parent
        _runtime_dlls = [
            # Software OpenGL — Qt falls back here when GPU is unavailable/blocked
            "opengl32sw.dll",
            # VC++ 2019 runtime (PySide6 ships its own copies)
            "msvcp140.dll",
            "msvcp140_1.dll",
            "msvcp140_2.dll",
            "vcruntime140.dll",
            "vcruntime140_1.dll",
            # ANGLE / D3D (present in some PySide6 builds)
            "libEGL.dll",
            "libGLESv2.dll",
            "d3dcompiler_47.dll",
        ]
        for dll in _runtime_dlls:
            p = pyside6_dir / dll
            if p.exists():
                result.append((str(p), "."))
    except Exception:
        pass
    return result


def _qt_webengine_datas():
    """Collect WebEngine PAK resources and locales — handles both flat and Qt/ layouts."""
    result = []
    try:
        import PySide6
        pyside6_dir = Path(PySide6.__file__).parent

        # PAK files + icudtl.dat — flat layout: PySide6/resources/
        for res_src, res_dst in [
            (pyside6_dir / "resources",         "resources"),
            (pyside6_dir / "Qt" / "resources",  "resources"),
        ]:
            if res_src.is_dir():
                result.append((str(res_src), res_dst))
                break

        # Chromium locale PAK files — flat layout: PySide6/translations/qtwebengine_locales/
        for loc_src, loc_dst in [
            (pyside6_dir / "translations" / "qtwebengine_locales", "qtwebengine_locales"),
            (pyside6_dir / "Qt" / "translations" / "qtwebengine_locales", "qtwebengine_locales"),
        ]:
            if loc_src.is_dir():
                result.append((str(loc_src), loc_dst))
                break

    except Exception:
        pass
    return result


# Shared across both entry points — main.py (fast runtime) imports the same
# ui.nodes.* / services.* tree that launcher.py does when it hands off to
# MainWindow, so there's no meaningful dependency difference between them.
_COMMON_BINARIES = [
    # 7-Zip CLI — needed to extract BCJ2-compressed .7z (py7zr doesn't support BCJ2)
    (str(HERE / "vendor" / "7z.exe"), "."),
    (str(HERE / "vendor" / "7z.dll"), "."),
    # QtWebEngine renderer process — explicitly included because PyInstaller's
    # PySide6 hook sometimes fails to collect it, leaving a blank web view.
    *_qt_webengine_binaries(),
    # Runtime-loaded DLLs that PyInstaller's dependency scanner misses because
    # Qt loads them via dlopen/LoadLibrary at runtime, not via import:
    #   opengl32sw.dll  — software OpenGL fallback for machines with no/broken GPU
    #   msvcp140/vcruntime — VC++ runtime; missing on fresh/clean-install Windows
    *_qt_webengine_runtime_dlls(),
]

_COMMON_DATAS = [
    (str(HERE / "styles"),            "styles"),
    (str(HERE / "workflows"),         "workflows"),
    # The web tray's page, stylesheet, viewer module and its vendored three.js.
    # PyInstaller compiles the .py files and would otherwise leave the folder
    # behind entirely — and its absence is silent: services/web/app.py simply
    # registers no /ui routes, so the exe serves a working API and no page.
    # The destination must mirror the package path, because that is where
    # _static_dir() looks under _MEIPASS.
    (str(HERE / "services" / "web" / "static"), "services/web/static"),
    (str(HERE / "test_images"),       "test_images"),
    (str(HERE / "custom_nodes.json"), "."),
    (str(HERE / "models_manifest.json"), "."),
    (str(HERE / "comfyui_extra_requirements.txt"), "."),
    # AutoRemesher tool (exe + its Qt runtime DLLs) for the Retopo node — bundled
    # as a self-contained folder into _internal/autoremesher/ so the exe's DLLs
    # stay beside it.  Guarded: builds without the binary still succeed.
    *([(str(HERE / "vendor" / "autoremesher"), "autoremesher")]
      if (HERE / "vendor" / "autoremesher" / "autoremesher.exe").exists() else []),
    # setuptools/jaraco.text reads this file at import time
    *collect_data_files("setuptools"),
    *collect_data_files("pkg_resources"),
    # botocore carries all AWS service JSON definitions at runtime
    *_try_collect(collect_data_files, "botocore"),
    *_try_collect(copy_metadata,      "botocore"),
    # requests needs certifi's SSL cert bundle at runtime
    *collect_data_files("certifi"),
    # trimesh loads GLSL shaders and format templates at runtime
    *collect_data_files("trimesh"),
    # Pillow image format plugins
    *collect_data_files("PIL"),
    # fal_client data files
    *collect_data_files("fal_client"),
    # QtWebEngine PAK resources (icudtl.dat, *.pak, v8_context_snapshot.bin)
    # and translations — explicitly collected because the PyInstaller PySide6
    # hook sometimes misses them, causing a blank or broken web view.
    *_qt_webengine_datas(),
]

_COMMON_HIDDENIMPORTS = [
    "config",
    "crashlog",
    "app_version",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebChannel",
    "ui.nodes.asset_node",
    "ui.nodes.comfyui_node",
    "ui.nodes.unirig_node",
    "ui.nodes.retopo_node",
    "ui.nodes.houdini_retopo_node",
    "ui.nodes.turnaround_split_node",
    "ui.nodes.viewer_node",
    "ui.nodes.test_asset_node",
    "ui.nodes.glb_to_fbx_node",
    "ui.nodes.usd_packager_node",
    "ui.nodes.bvh_node",
    "ui.nodes.kimodo_node",
    "services.service_manager",
    # All three exes reach this: the app starts ComfyUI through it, and the CLI's
    # comfyui-serve is how the Blender addon starts one.
    "services.comfy_server",
    "services.user_paths",
    "services.jobs",
    "services.jobs.store",
    "services.jobs.runner",
    "services.jobs.recover",
    "services.web",
    "services.web.app",
    "services.web.identity",
    "services.web.serve",
    # uvicorn picks its loop, protocol and lifespan implementations by *string*
    # at startup — none of them are reachable by following imports, so without
    # this the frozen tray dies on "Could not import module" the moment it is
    # asked to serve. Everything else here is imported normally, but a missed
    # one is the same failure, so they are collected wholesale.
    *_try_collect(collect_submodules, "uvicorn"),
    "fastapi",
    "starlette",
    "starlette.background",
    "anyio",
    "h11",
    # FastAPI defers this until the first multipart request, which is the image
    # upload — so the page loads and only picking a file fails.
    "python_multipart",
    "multipart",
    # PyJWT, for verifying a Cognito token. identity.py imports it inside the
    # function that needs it, which keeps it off the CLI's import path and out
    # of PyInstaller's sight at the same time.
    "jwt",
    *_try_collect(collect_submodules, "jwt"),
    "services.stages",
    "services.stages.asset_library",
    "services.stages.fal_generate",
    "services.stages.fetch",
    "services.stages.glb_to_fbx",
    "services.stages.turnaround",
    "services.stages.usd_packager",
    "requests",
    "certifi",
    "boto3",
    "botocore",
    *_try_collect(collect_submodules, "boto3"),
    *_try_collect(collect_submodules, "botocore"),
    "jmespath",
    "dateutil", "dateutil.parser", "dateutil.tz",
    "s3transfer", "s3transfer.utils", "s3transfer.futures",
    "s3transfer.bandwidth", "s3transfer.tasks", "s3transfer.manager",
    "urllib3", "urllib3.util", "urllib3.util.ssl_",
    "psycopg2",
    "psycopg2.extras",
    "trimesh",
    "pygltflib",
    "numpy",
    "PIL",
    "PIL.Image",
    "fal_client",
    *collect_submodules("fal_client"),
    # fal-client 1.0.0 new deps (were absent in 0.5.9)
    "websockets", *_try_collect(collect_submodules, "websockets"),
    "msgpack",
    "aiofiles",
    "asyncstdlib",
    "psutil",
    *_try_collect(collect_submodules, "Crypto"),        # pycryptodomex
    "ui.nodes.file_node",
    "ui.nodes.model_node",
    "ui.nodes.generate_node",
]

_COMMON_HOOKSPATH = [str(HERE / "hooks")]
_COMMON_RUNTIME_HOOKS = [
    str(HERE / "hooks" / "rthook_botocore.py"),
    str(HERE / "hooks" / "rthook_webengine.py"),
]
_COMMON_EXCLUDES = [
    # ML / scientific — not used at runtime
    "torch", "torchvision", "transformers", "matplotlib", "IPython",
    "scipy", "pandas", "sklearn", "sklearn",
    "jupyter", "notebook", "ipykernel", "ipywidgets",
    # DCC tools — imported lazily inside functions, never bundled
    "hou",          # Houdini
    "pymeshlab",    # MeshLab, lazy import in retopo_node
    # GUI toolkits not needed alongside Qt
    "tkinter", "_tkinter", "wx",
    # Heavy stdlib not needed in frozen app
    "test", "unittest", "doctest", "pydoc", "xmlrpc",
    "distutils",
    # Other large packages unlikely to be needed
    "PIL.ImageQt",  # avoid double-bundling Qt via Pillow
    "cv2",          # OpenCV — not imported anywhere
    "jinja2",       # not used
    "pygments",     # not used
]

# ── AIGenesis.exe — fast runtime entry (main.py) ───────────────────────────────
# Checks for an existing ComfyUI install and either starts it directly or hands
# off to comfyui-installer.exe.  No setup/download logic runs in this process.
a_main = Analysis(
    [str(HERE / "main.py")],
    pathex=[str(HERE)],
    binaries=_COMMON_BINARIES,
    datas=_COMMON_DATAS,
    hiddenimports=_COMMON_HIDDENIMPORTS,
    hookspath=_COMMON_HOOKSPATH,
    runtime_hooks=_COMMON_RUNTIME_HOOKS,
    excludes=_COMMON_EXCLUDES,
    cipher=block_cipher,
    noarchive=False,
)

# ── comfyui-installer.exe — setup/download entry (launcher.py) ────────────────────
# Only ever launched by AIGenesis.exe when ComfyUI isn't found yet.
a_installer = Analysis(
    [str(HERE / "launcher.py")],
    pathex=[str(HERE)],
    binaries=_COMMON_BINARIES,
    datas=_COMMON_DATAS,
    hiddenimports=_COMMON_HIDDENIMPORTS,
    hookspath=_COMMON_HOOKSPATH,
    runtime_hooks=_COMMON_RUNTIME_HOOKS,
    excludes=_COMMON_EXCLUDES,
    cipher=block_cipher,
    noarchive=False,
)

# ── aigenesis-cli.exe — the stages, without a GUI (cli.py) ────────────────────
# What the Blender addon and a farm task call. A console exe on purpose: its
# contract is progress on stderr and a result on stdout, which needs a console to
# be worth anything. Shares _internal/ with the other two rather than bundling a
# third copy of Python and Qt for the sake of an argparse front end.
a_cli = Analysis(
    [str(HERE / "cli.py")],
    pathex=[str(HERE)],
    binaries=_COMMON_BINARIES,
    datas=_COMMON_DATAS,
    hiddenimports=_COMMON_HIDDENIMPORTS,
    hookspath=_COMMON_HOOKSPATH,
    runtime_hooks=_COMMON_RUNTIME_HOOKS,
    excludes=_COMMON_EXCLUDES,
    cipher=block_cipher,
    noarchive=False,
)

# The web tray. A program in the program folder, because that is where people
# look for one — a shortcut carrying "aigenesis-cli.exe serve-web" is
# discoverable only by whoever wrote the shortcut. Shares _internal/ with the
# rest, so it costs an exe stub rather than another copy of Python.
a_web = Analysis(
    [str(HERE / "serve_web_app.py")],
    pathex=[str(HERE)],
    binaries=_COMMON_BINARIES,
    datas=_COMMON_DATAS,
    hiddenimports=_COMMON_HIDDENIMPORTS,
    hookspath=_COMMON_HOOKSPATH,
    runtime_hooks=_COMMON_RUNTIME_HOOKS,
    excludes=_COMMON_EXCLUDES,
    cipher=block_cipher,
    noarchive=False,
)

# Dedupe binaries/data shared between the Analyses so COLLECT below writes one
# _internal/ folder instead of three — MERGE mutates the Analysis objects in
# place, dropping duplicate TOC entries from the second onward. Order matters:
# the first listed keeps a shared dependency, so a_main stays first.
MERGE(  # noqa: F821
    (a_main,      "main",     APP_NAME),
    (a_installer, "launcher", "comfyui-installer"),
    (a_cli,       "cli",      "aigenesis-cli"),
    (a_web,       "web",      "AIGenesis-Web"),
)

pyz_main = PYZ(a_main.pure, a_main.zipped_data, cipher=block_cipher)  # noqa: F821
exe_main = EXE(  # noqa: F821
    pyz_main,
    a_main.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    strip=False,
    upx=False,
    console=False,
    icon=None,
)

pyz_installer = PYZ(a_installer.pure, a_installer.zipped_data, cipher=block_cipher)  # noqa: F821
exe_installer = EXE(  # noqa: F821
    pyz_installer,
    a_installer.scripts,
    [],
    exclude_binaries=True,
    name="comfyui-installer",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    icon=None,
)

pyz_cli = PYZ(a_cli.pure, a_cli.zipped_data, cipher=block_cipher)  # noqa: F821
exe_cli = EXE(  # noqa: F821
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="aigenesis-cli",
    debug=False,
    strip=False,
    upx=False,
    console=True,          # the whole point — stdout is the result
    icon=None,
)

pyz_web = PYZ(a_web.pure, a_web.zipped_data, cipher=block_cipher)  # noqa: F821
exe_web = EXE(  # noqa: F821
    pyz_web,
    a_web.scripts,
    [],
    exclude_binaries=True,
    name="AIGenesis-Web",
    debug=False,
    strip=False,
    upx=False,
    console=True,          # the window is the log, and closing it stops it
    icon=None,
)

coll = COLLECT(  # noqa: F821
    exe_main,
    a_main.binaries,
    a_main.zipfiles,
    a_main.datas,
    exe_installer,
    a_installer.binaries,
    a_installer.zipfiles,
    a_installer.datas,
    exe_cli,
    a_cli.binaries,
    a_cli.zipfiles,
    a_cli.datas,
    exe_web,
    a_web.binaries,
    a_web.zipfiles,
    a_web.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)
