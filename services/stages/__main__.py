"""Headless entry point for the extracted stages.

    python -m services.stages fal-generate img.png --model fal-ai/... [--arg K=V]
    python -m services.stages comfyui     img.png --workflow w.json [--url URL]
                                                  [--views a.jpg b.jpg c.jpg d.jpg]
    python -m services.stages comfyui-serve       [--port N] [--cpu] [--wait S]
                                                  [--root DIR] [--stop]
    python -m services.stages retopo      in.glb  [--algo auto] [--target N]
                                                  [--plan] [--blender PATH]
    python -m services.stages split       sheet.jpg [--out DIR]
    python -m services.stages fetch       URL     [--dest FILE | --out DIR] [--ext glb]
    python -m services.stages glb-to-fbx  in.glb  [--out DIR] [--blender PATH]
    python -m services.stages usd-package in.fbx  [--out DIR] [--name N]
                                                  [--variant V] [--version V]
                                                  [--flat] [--tool PATH]
    python -m services.stages chain       in.glb  [--out DIR] [--name N] [--flat]
    python -m services.stages library-push master.usda --title T [--tags a,b]

Progress goes to stderr, the result path to stdout — so a shell or a farm task
can capture the output with `$(...)` without filtering log lines out of it.
Exit codes: 0 ok, 1 an expected failure (StageError), 2 bad usage.

Every command takes --json, which prints one object on stdout instead of a bare
path. That is the form a caller that is not a shell should use — the Blender
addon reads it — because a stage with more than one output (comfyui returns a
textured, refined and white mesh; retopo returns what it chose and why) cannot
say all of it in one line of text.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from services import comfy_server
from services.stages import (comfyui_run, fal_generate, fetch, glb_to_fbx,
                             retopo_run, turnaround, usd_packager)
from services.stages.base import StageError


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _kv(pairs: list[str]) -> dict:
    """--arg seed=42 --arg enable_pbr=true  ->  {"seed": 42, "enable_pbr": True}

    Values are parsed as JSON when possible so numbers and booleans arrive as the
    types the fal model expects, and fall back to the raw string otherwise.
    """
    out = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise SystemExit(f"--arg expects key=value, got {pair!r}")
        k, v = pair.split("=", 1)
        try:
            out[k] = json.loads(v)
        except ValueError:
            out[k] = v
    return out


def _cmd_fal_generate(args) -> int:
    gen = fal_generate.run(args.input, model_id=args.model,
                           api_key=args.key, extra_args=_kv(args.arg),
                           log=_say)
    if args.json:
        print(json.dumps({"model_url": gen.model_url, "format": gen.fmt,
                          "maps": gen.maps}))
    else:
        print(gen.model_url)
    return 0


def _node_overrides(pairs: list[str]) -> dict:
    """--node 12=image=front.jpg  ->  {12: {"image": "front.jpg"}}

    The escape hatch for a graph whose inputs cannot be inferred. Values go
    through the same JSON-then-string parsing as --arg, so numbers and booleans
    arrive as the types the node declared.
    """
    out: dict[int, dict] = {}
    for pair in pairs or []:
        bits = pair.split("=", 2)
        if len(bits) != 3:
            raise SystemExit(f"--node expects id=input=value, got {pair!r}")
        nid, field, raw = bits
        if not nid.strip().isdigit():
            raise SystemExit(f"--node id must be a number, got {nid!r}")
        try:
            val = json.loads(raw)
        except ValueError:
            val = raw
        out.setdefault(int(nid), {})[field] = val
    return out


def _cmd_comfyui(args) -> int:
    res = comfyui_run.run(
        args.workflow, image=args.input, views=tuple(args.views or ()),
        url=args.url, out_dir=args.out, name=args.name,
        overrides=_node_overrides(args.node), timeout=args.timeout,
        log=_say)
    if args.json:
        print(json.dumps({"meshes": res.meshes, "best": res.best,
                          "prompt_id": res.prompt_id,
                          "seconds": round(res.seconds, 1)}))
    else:
        print(res.best)
    return 0


def _cmd_serve_web(args) -> int:
    """Start the local job service and open the tray.

    Imported here rather than at module scope: FastAPI is only needed by this
    one command, and a build without it should still run every other stage
    instead of failing at `--help`.
    """
    try:
        from services.web import serve
    except ImportError as exc:
        raise StageError(
            f"The job service needs FastAPI and uvicorn, which are not "
            f"installed in this Python ({exc}). Install them with:\n"
            f"    pip install \"fastapi>=0.111\" \"uvicorn[standard]>=0.29\"")
    return serve(host=args.host, port=args.port,
                 open_browser=not args.no_browser, db_path=args.db or None)


def _cmd_comfyui_serve(args) -> int:
    """Start (or stop) the bundled ComfyUI server and return, leaving it running.

    Not a stage: it produces no asset and it is the one command here whose whole
    point is a process that outlives it. It exists because a ComfyUI run only ever
    submits to a URL — nothing in the stage path spawns a server — so the Blender
    addon, which has no other way in, had no way to start one at all.
    """
    port = args.port
    if args.stop:
        # By pid, from a previous start. Nothing here hunts for a server it did
        # not start: killing a ComfyUI somebody else is using, because it happens
        # to hold the port, is worse than declining to stop anything.
        if not args.pid:
            raise StageError("--stop needs --pid, from the start that returned it.")
        stopped = comfy_server.stop_pid(args.pid)
        if args.json:
            print(json.dumps({"stopped": stopped, "pid": args.pid}))
        else:
            print("stopped" if stopped else "not running")
        return 0

    if comfy_server.port_bound(port=port):
        # Someone is already there — the app, or an earlier start. Saying so and
        # exiting 0 is right: the caller wanted a server at this port and there
        # is one, and spawning a second onto a taken port only produces a crash.
        _say(f"ComfyUI already listening on port {port}")
        if args.json:
            print(json.dumps({"already": True, "port": port,
                              "url": f"http://127.0.0.1:{port}"}))
        else:
            print(f"http://127.0.0.1:{port}")
        return 0

    install = comfy_server.find_install(args.root)
    if install is None:
        # Two different failures, and telling someone to pass --root when they
        # just passed it is the kind of message that wastes an afternoon.
        if args.root:
            raise StageError(
                f"--root {args.root} is not a ComfyUI install: it needs to hold "
                f"both ComfyUI/main.py and python_embeded/. Name the folder that "
                f"contains those two, not one of them.")
        from services.user_paths import comfyui_root
        raise StageError(
            f"No ComfyUI install found. Looked at $COMFYUI_CUSTOM_PATH, "
            f"{comfyui_root()}, the folder beside this exe, $BUNDLE_ROOT and "
            f"vendor/ComfyUI for one holding both ComfyUI/main.py and "
            f"python_embeded/. The first of those is where an installed build "
            f"keeps it, and launching the app once puts it there. Pass --root "
            f"to name a different one.")

    _say(f"Starting ComfyUI from {install.root}")
    proc = comfy_server.start_detached(install, port=port,
                                       cpu=True if args.cpu else None, say=_say)
    _say(f"pid {proc.pid} — log: {install.log_path}")

    # Waiting for the port, not for readiness: a bound port may still be loading
    # weights, which on a cold Trellis2 start is minutes. The caller's own probe
    # decides when it can submit; what this waits for is "did it survive startup".
    bound = comfy_server.wait_for_port(port=port, timeout=args.wait,
                                       proc=proc, say=_say)
    if not bound:
        code = proc.poll()
        if code is not None:
            raise StageError(
                f"ComfyUI exited with code {code} before binding port {port}. "
                f"Its output is in {install.log_path}.")
        _say(f"still starting after {args.wait:g}s — it may just be slow")
    if args.json:
        print(json.dumps({"pid": proc.pid, "port": port,
                          "url": f"http://127.0.0.1:{port}",
                          "listening": bound, "log": str(install.log_path),
                          "root": str(install.root)}))
    else:
        print(f"http://127.0.0.1:{port}")
    return 0


def _cmd_retopo(args) -> int:
    if args.plan:
        # Route and explain, run nothing. The point of a router that gives its
        # reasons is being able to read them before a minutes-long remesh.
        feats, choice = retopo_run.plan(args.input, blender=args.blender,
                                        target_faces=args.target, log=_say)
        if args.json:
            print(json.dumps({
                "algo": choice.algo, "target_faces": choice.target_faces,
                "reason": choice.reason,
                "passed_over": [list(p) for p in choice.passed_over],
                "faces": feats.faces,
            }))
        else:
            for line in choice.lines():
                print(line)
        return 0

    res = retopo_run.run(args.input, algo=args.algo, target_faces=args.target,
                         blender=args.blender, out=args.out, log=_say)
    if args.json:
        print(json.dumps({"path": res.path, "algo": res.algo,
                          "target_faces": res.target_faces,
                          "reason": res.reason,
                          "passed_over": [list(p) for p in res.passed_over]}))
    else:
        print(res.path)
    return 0


def _cmd_split(args) -> int:
    panels = turnaround.analyse(args.input, out_dir=args.out, log=_say)
    if args.json:
        print(json.dumps({"paths": panels.paths, "cuts": panels.cuts,
                          "detected": panels.detected, "width": panels.width,
                          "summary": panels.summary()}))
    else:
        for p in panels.paths:
            print(p)
    return 0


def _cmd_library_push(args) -> int:
    from api import asset_library
    zip_path = asset_library.zip_package(args.input, log=_say)
    tags = ([t.strip() for t in args.tags.split(",") if t.strip()]
            if args.tags else ())
    asset = asset_library.ingest_package(
        zip_path, title=args.title or asset_library.package_name(args.input),
        description=args.description, tags=tags, visibility=args.visibility,
        product_type=args.product_type, log=_say)
    if args.json:
        print(json.dumps(asset))
    else:
        print(asset.get("id") or asset.get("asset_id") or "")
    return 0


def _cmd_fetch(args) -> int:
    print(fetch.run(args.input, dest=args.dest, dest_dir=args.out,
                    ext=args.ext, log=_say))
    return 0


def _cmd_glb_to_fbx(args) -> int:
    src = fetch.run(args.input, ext="glb", log=_say)
    print(glb_to_fbx.run(src, blender=args.blender, out_dir=args.out, log=_say))
    return 0


def _cmd_usd_package(args) -> int:
    pkg = usd_packager.run(
        args.input, output_dir=args.out, name=args.name, variant=args.variant,
        version=args.version, flat=args.flat, tool=args.tool, log=_say)
    _print_package(args, pkg)
    return 0


def _print_package(args, pkg, **extra) -> None:
    """The master layer, and under --json the directory that *is* the package.

    output_dir is the useful half for anything that has to move a package around:
    a USD package is a tree — the master layer references sibling layers and
    textures by relative path — and every consumer here already agrees the
    package is the master's own folder (api.asset_library.zip_package uploads
    exactly that). Returning it means a caller does not have to infer it.
    """
    if getattr(args, "json", False):
        print(json.dumps({"path": pkg.master, "output_dir": pkg.output_dir,
                          "name": Path(pkg.master).stem, **extra}))
    else:
        print(pkg.master)


def _cmd_chain(args) -> int:
    """GLB → FBX → USD package: the stages a batch would run back to back.

    The input may be a URL — a generation stage's output goes straight in.
    """
    src = fetch.run(args.input, ext="glb", log=_say)
    fbx = glb_to_fbx.run(src, blender=args.blender, log=_say)
    _say(f"[chain] fbx = {fbx}")
    pkg = usd_packager.run(fbx, output_dir=args.out, name=args.name,
                           variant=args.variant, version=args.version,
                           flat=args.flat, tool=args.tool, log=_say)
    _print_package(args, pkg, fbx=fbx)
    return 0


def main(argv: list[str] | None = None) -> int:
    # Force UTF-8 on both streams before argparse can print anything. The help
    # text and the progress lines are full of → and …, and a console whose code
    # page is cp1252 — the Windows default — raises UnicodeEncodeError on the
    # first one: `--help` died in charmap_encode on the arrow in "GLB → FBX → USD
    # package", so the CLI could not even describe itself. cli.py does this at
    # import time for the frozen build; here it covers `python -m services.stages`,
    # which is the route the Blender addon takes from a source checkout.
    #
    # In main() rather than at module scope because importing this module should
    # not reconfigure a caller's streams — only running it as a command should.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    # The frozen build is reached as aigenesis-cli.exe, and usage text that told
    # the reader to run `python -m services.stages` would be advice they cannot
    # follow — there is no python on that machine.
    prog = ("aigenesis-cli" if getattr(sys, "frozen", False)
            else "python -m services.stages")
    ap = argparse.ArgumentParser(prog=prog,
                                 description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="stage", required=True)

    p = sub.add_parser("fal-generate", help="image → 3D model via a fal.ai model")
    p.add_argument("input", help="local image path or an image URL")
    p.add_argument("--model", required=True,
                   help="fal model id, e.g. fal-ai/hunyuan3d-v3/image-to-3d")
    p.add_argument("--key", default="", help="FAL key (default: $FAL_KEY)")
    p.add_argument("--arg", action="append", default=[], metavar="K=V",
                   help="extra model argument; repeatable")
    p.add_argument("--json", action="store_true",
                   help="print {model_url, format, maps} instead of just the URL")
    p.set_defaults(fn=_cmd_fal_generate)

    p = sub.add_parser("comfyui", help="run a ComfyUI workflow (local Trellis2)")
    p.add_argument("input", nargs="?", default="",
                   help="image for every image input the graph has; omit with --views")
    p.add_argument("--workflow", required=True, help="workflow .json (editor or API format)")
    p.add_argument("--views", nargs="*", default=[], metavar="IMG",
                   help="up to four images assigned to the graph's image inputs "
                        "in id order — front back left right for the bundled graphs")
    p.add_argument("--url", default=comfyui_run.DEFAULT_URL,
                   help=f"ComfyUI server (default: {comfyui_run.DEFAULT_URL})")
    p.add_argument("--out", default="", help="where to put the meshes")
    p.add_argument("--name", default="", help="asset name, used in output filenames")
    p.add_argument("--node", action="append", default=[], metavar="ID=INPUT=VALUE",
                   help="override one node input; repeatable")
    p.add_argument("--timeout", type=float, default=3600.0,
                   help="seconds to wait for the job (default: 3600)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=_cmd_comfyui)

    p = sub.add_parser("serve-web",
                       help="start the job service and open the tray in a browser")
    p.add_argument("--port", type=int, default=8190,
                   help="port to bind (default: 8190; ComfyUI holds 8188)")
    p.add_argument("--host", default="127.0.0.1",
                   help="address to bind (default: 127.0.0.1 — see the note in "
                        "services/web/app.py before changing this)")
    p.add_argument("--no-browser", action="store_true",
                   help="bind the port but do not open a browser")
    p.add_argument("--db", default="",
                   help="job database to use (default: the per-user one)")
    p.set_defaults(fn=_cmd_serve_web)

    p = sub.add_parser("comfyui-serve",
                       help="start the bundled ComfyUI server and leave it running")
    p.add_argument("--port", type=int, default=comfy_server.DEFAULT_PORT,
                   help=f"port to bind (default: {comfy_server.DEFAULT_PORT})")
    p.add_argument("--cpu", action="store_true",
                   help="force CPU mode instead of deciding from the machine")
    p.add_argument("--root", default="",
                   help="the ComfyUI install (the folder holding ComfyUI/ and "
                        "python_embeded/); found automatically when omitted")
    p.add_argument("--wait", type=float, default=25.0, metavar="S",
                   help="seconds to wait for the port to bind (default: 25)")
    p.add_argument("--stop", action="store_true",
                   help="stop a server started earlier; needs --pid")
    p.add_argument("--pid", type=int, default=0,
                   help="the pid a previous --json start reported")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=_cmd_comfyui_serve)

    p = sub.add_parser("retopo", help="retopologise a mesh, routing the algorithm")
    p.add_argument("input", help="local mesh or a URL to fetch first")
    p.add_argument("--algo", default="auto",
                   help="auto (default) routes from the mesh; or name a Blender mode")
    p.add_argument("--target", type=int, default=0, metavar="FACES",
                   help="target face count (default: the router's suggestion)")
    p.add_argument("--plan", action="store_true",
                   help="print what it would run, and why, without running it")
    p.add_argument("--blender", default="", help="path to blender.exe")
    p.add_argument("--out", default="", help="output file path")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=_cmd_retopo)

    p = sub.add_parser("split", help="cut a turnaround sheet into panels")
    p.add_argument("input", help="local image or a URL to fetch first")
    p.add_argument("--out", default="", help="output dir (default: temp dir)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=_cmd_split)

    p = sub.add_parser("library-push", help="publish a USD package to the Asset Library")
    p.add_argument("input", help="the package's master .usda")
    p.add_argument("--title", default="", help="asset title (default: the layer stem)")
    p.add_argument("--description", default="")
    p.add_argument("--tags", default="", help="comma-separated")
    p.add_argument("--visibility", default="public", choices=["public", "private"])
    p.add_argument("--product-type", dest="product_type", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=_cmd_library_push)

    p = sub.add_parser("fetch", help="download a URL to disk (local paths pass through)")
    p.add_argument("input", help="http(s) URL, file:// URL, or a local path")
    p.add_argument("--dest", default="", help="exact output file")
    p.add_argument("--out", default="", help="output dir (default: temp dir)")
    p.add_argument("--ext", default="", help="extension to use when the URL has none")
    p.set_defaults(fn=_cmd_fetch)

    p = sub.add_parser("glb-to-fbx", help="convert a GLB to FBX via Blender")
    p.add_argument("input", help="local .glb or a URL to fetch first")
    p.add_argument("--out", default="", help="output dir (default: temp dir)")
    p.add_argument("--blender", default="", help="path to blender.exe")
    p.set_defaults(fn=_cmd_glb_to_fbx)

    def _pkg_args(parser):
        parser.add_argument("--out", default="", help="output dir (default: temp dir)")
        parser.add_argument("--name", default="", help="asset name (default: FBX stem)")
        parser.add_argument("--variant", default="base")
        parser.add_argument("--version", default="v001")
        parser.add_argument("--flat", action="store_true",
                            help="also write a flattened USD (Unreal)")
        parser.add_argument("--tool", default="", help="path to usd-packager")
        parser.add_argument("--json", action="store_true")

    p = sub.add_parser("usd-package", help="package an FBX into a USD asset")
    p.add_argument("input")
    _pkg_args(p)
    p.set_defaults(fn=_cmd_usd_package)

    p = sub.add_parser("chain", help="GLB → FBX → USD package in one go")
    p.add_argument("input", help="local .glb or a URL to fetch first")
    p.add_argument("--blender", default="", help="path to blender.exe")
    _pkg_args(p)
    p.set_defaults(fn=_cmd_chain)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except StageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
