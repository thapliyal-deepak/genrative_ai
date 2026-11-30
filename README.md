# AIGenesis — Asset 3D Generator

A node-graph desktop app for generating and retopologizing 3D assets from images. Built with PySide6. Powered by ComfyUI (Trellis2).

> 📋 See [CHANGELOG.md](CHANGELOG.md) for itemized changes per version, and
> [RELEASE_NOTES.md](RELEASE_NOTES.md) for narrative release highlights.

---

## What it does

Wire nodes on a canvas to build a 3D asset pipeline:

```
Asset Picker ──► Turnaround Split ──► ComfyUI 3D ──► Houdini Retopo ──► 3D Viewer
      ▲                                                                        │
 image / folder                                                    download GLB / OBJ / source format
```

> Auto-Rig (UniRig), KIMODO Motion, and Apply BVH nodes exist in the codebase but are disabled in the current version.

---

## Quick Start

### 1. Clone

```bash
git clone --recurse-submodules https://github.com/mihira-studios/AIGenesis.git
cd AIGenesis
```

> `--recurse-submodules` pulls ComfyUI, UniRig and usd-packager automatically.

### 2. Install everything

```bash
python setup.py
```

This runs automatically:

| Step | What it does |
|---|---|
| 1 | Downloads ComfyUI Easy-Install (includes Python + CUDA runtime) |
| 2 | Clones all ComfyUI custom nodes at pinned commits |
| 3 | Downloads models from HuggingFace (~19 GB — Trellis2 + RMBG + DINOv3; see [Models](#models-required-for-the-workflow)) |
| 4 | Installs Qt app dependencies |
| 5 | Writes `launch.bat` |

### 3. Configure

Copy `.env.example` to `.env` and fill in your keys:

```env
# From https://fal.ai/dashboard/keys — the whole "<key_id>:<key_secret>" pair,
# unquoted. Placeholder values are rejected rather than sent, so a key you never
# filled in fails as "No FAL_KEY set" instead of a 401 from fal.
FAL_KEY=key_id:key_secret

# Optional — AWS asset DB / Cognito auth
AWS_API_URL=
COGNITO_REGION=
COGNITO_CLIENT_ID=
```

The Generate node's key field does the same job: paste a key there and it is
saved to `.env`, so it survives restarts and the batch queue picks it up.

### 4. Run

```bash
# Windows
launch.bat

# or directly
python launcher.py
```

---

## Requirements

- Python 3.11+ (dev only — the shipped app bundles its own runtime)
- Windows 10/11 (primary)
- **NVIDIA GPU with a CUDA 13 driver** (required for Trellis2) — see [External dependencies](#external-dependencies)
- Internet access on first run (~23 GB download: ComfyUI portable ~2 GB + PyTorch ~2 GB + models ~19 GB)
- ~35 GB free disk space (a measured install is ~8 GB before models)
- **Blender 4.x** for GLB → FBX and the Blender retopo backends

For the requirements of the *packaged* app — what a user needs on the target
machine, feature by feature — see [SYSTEM_REQUIREMENTS.md](SYSTEM_REQUIREMENTS.md),
which is shipped alongside the exe.

---

## Node Reference

### Sources

| Node | Description |
|---|---|
| **File** | Browse any local file and emit its path |
| **Test Asset** | Pre-built sample images — no DB needed |
| **Asset Picker** | Browse assets from the AWS asset DB, or a local image folder |

### Generation

| Node | Description |
|---|---|
| **3D Generator** | Image → 3D via fal.ai (Meshy, Rodin, Tripo, etc.) |
| **ComfyUI 3D** | Turnaround → 3D via local ComfyUI + Trellis2 workflow |
| **Turnaround Split** | Splits a horizontal 4-view turnaround strip into individual views |

### Processing

| Node | Description |
|---|---|
| **Retopo** | Reduce poly count — PyMeshLab, QuadriFlow, or Instant Meshes |
| **Houdini Retopo** | Quad Remesh via `hython` — supports custom `.hip` workflows |
| **GLB → FBX** | Convert GLB to FBX via headless Blender (bridges ComfyUI's GLB output to the USD Packager) |
| **USD Packager** | FBX → structured, department-layered USD asset package via the standalone `usd-packager` tool |

### Output

| Node | Description |
|---|---|
| **3D Viewer** | In-app `<model-viewer>` preview (glTF/GLB), with download as GLB / OBJ — plus the result's own format, whatever it is. Saving in the source format is a copy; anything else is a trimesh conversion, and trimesh cannot write `usdz` or `fbx`, so those are offered only when the mesh already is one |

---

## Asset Picker Node

Two source modes selectable via radio buttons:

| Mode | Description |
|---|---|
| **AWS** | Browse assets from AWS API — requires Cognito sign-in |
| **Local** | Pick a local image folder and browse images directly from disk |

---

## ComfyUI 3D Node

The **ComfyUI 3D** node connects to a running ComfyUI instance and submits a Trellis2 workflow.

| Feature | Detail |
|---|---|
| ▶ / ■ button | Start or stop the bundled ComfyUI server (`vendor/ComfyUI`) |
| Workflow dropdown | Pick any `.json` from the bundled `workflows/` folder |
| Live log | ComfyUI stdout streams in real-time — import errors visible immediately |
| ⬇ Log button | Save full log to a `.txt` file |
| Missing node detection | Fast-fail with clear fix instructions if custom nodes failed to import |
| Job error details | Shows failing node type + exception message + traceback tail |
| View fallback | Missing right/left view automatically falls back to front image |

ComfyUI runs on `http://localhost:8188` by default. The ▶ button spawns the bundled server; if you start ComfyUI externally, just click **Generate**.

### Use your own ComfyUI (custom install path)

By default the app runs the bundled ComfyUI (CUDA 13 / torch 2.10 + cu130). If you'd rather **launch a ComfyUI you already have on disk** — for example one built for your current GPU drivers (CUDA 12), so you don't have to update drivers — set its root folder:

- **In the app:** ComfyUI 3D node → **ComfyUI:** field → 📂 browse to the folder, or type/paste the path and press Enter.
- **Via `.env`:** `COMFYUI_CUSTOM_PATH=C:\path\to\ComfyUI_windows_portable`

The folder must be a portable-style ComfyUI root containing both `ComfyUI/` (with `main.py`) and `python_embeded/python.exe`. The app starts it **as-is** — it never downloads to, installs into, or modifies that folder. The path is saved to `.env`, so it persists across restarts. A restart is the reliable way to switch, since the app auto-starts a server at launch; changing the path then stopping/starting picks up the new install.

### Where ComfyUI lives, and where renders go

**The engine is installed per user**, not into Program Files:

```
%LOCALAPPDATA%\AIGenesis\comfyui\        the ComfyUI tree (~23 GB with models)
%USERPROFILE%\Documents\AIGenesis\output  finished renders
```

ComfyUI only looks like a program directory. pip installs into `python_embeded`,
ComfyUI-Manager clones into `custom_nodes`, the models are downloaded rather than
shipped, and the server writes its temp folder, database and settings inside the
same tree. It is a mutable working tree that happens to contain executables, and
Program Files is precisely where Windows does not let a program modify itself —
an install there could not create its own `temp/` and died with `WinError 5`
before binding a port.

Renders go to Documents because they are the user's work, not the app's, and
because the batch runner already wrote there: one folder, one answer to "where
did my render go".

| Override in `.env` | Effect |
|---|---|
| `COMFYUI_INSTALL_DIR=D:\comfyui` | Put the engine on another disk — for a machine whose profile drive is too small for 23 GB |
| `AIGENESIS_OUTPUT_DIR=P:\project\renders` | Send finished work to a project drive |
| `COMFYUI_CUSTOM_PATH=...` | Use a ComfyUI somebody else installed, **read-only** — setup will not download to, install into, or modify it |

Everything else the app writes moved with it, since all of it was landing in
Program Files and being silently dropped: `crash.log`, `metrics.jsonl`,
`setup.log` and `fal_debug.log` are now in `%LOCALAPPDATA%\AIGenesis`.

**Upgrading a machine that has the old layout** keeps its existing engine: if
`<install>\comfyui\python_embeded\python.exe` is there, the app goes on using
it rather than stranding 23 GB and downloading again. Those installs still can't
write inside themselves, so the app redirects just their scratch — `temp/`,
`input/`, `user/` and the database — to `%LOCALAPPDATA%\AIGenesis\comfyui-state`
(`COMFYUI_STATE_DIR` overrides it), and their ComfyUI log with it.

What that redirect does *not* buy a legacy engine is a writable tree: ComfyUI-
Manager still cannot install a node into it, pip cannot add a wheel, and no new
model can be downloaded beside the old ones. Point `COMFYUI_INSTALL_DIR` at a
writable location, or remove `<install>\comfyui` and let the app fetch a
per-user engine, if that machine needs to install anything new.

---

## Typical Pipelines

### Quick check
```
Test Asset → 3D Generator → 3D Viewer
```

### ComfyUI + Trellis2
```
Asset Picker → Turnaround Split → ComfyUI 3D → 3D Viewer
```

### With retopo
```
Asset Picker → Turnaround Split → ComfyUI 3D → Houdini Retopo → 3D Viewer
```

### To a USD asset package
```
ComfyUI 3D (.glb) → GLB → FBX → USD Packager → (structured USD package)
```

---

## GLB → FBX → USD packaging

ComfyUI / Trellis emits **GLB**, but the USD Packager reads **FBX** — so a
converter node sits in between:

```
ComfyUI 3D  ──(.glb)──►  GLB → FBX  ──(.fbx)──►  USD Packager  ──►  <name>.usda (+ layers)
```

### GLB → FBX node

Converts GLB to FBX using **headless Blender** (`blender -b --python …`), which
gives the best material/normal/UV fidelity. trimesh (the app's built-in mesh
lib) can read GLB but cannot write FBX, hence Blender.

- Auto-detects `blender.exe`; override with the 🟠 picker (persisted to `.env` as `BLENDER_EXE`).
- Requires Blender installed on the machine.

### USD Packager node

Invokes the standalone **`usd-packager`** tool (its own self-contained exe with
a bundled Python + USD libraries — built from `vendor/usd_packager`, a submodule)
as a subprocess:

```
usd-packager.exe <fbx> <output_dir> --name <n> --variant <v> --version <ver> [--flat]
```

- Point the 📦 picker at `usd-packager.exe` (or `run.bat` / `cli.py`); persisted to `.env` as `USD_PACKAGER_EXE`.
- Fields for **name / variant / version**, a **flattened-USD (Unreal)** toggle, and an output-folder picker (defaults to a temp folder).
- Emits the master `<output_dir>/<name>.usda`; **Open output folder** reveals the full layered package.

**Building `usd-packager.exe`.** `build.py` does it for you — see
[usd-packager](#usd-packager) under the distribution build. To build it by hand
from the submodule instead:

```bash
cd vendor/usd_packager
python build.py --freeze                 # standalone exe (bundles Python + USD)
python build.py --freeze --skip-native   # skip the native FBX reader (ufbx fallback)
```

Produces `dist/usd-packager/usd-packager.exe`. It is fully independent of this
app's runtime — the node just needs its path.

### Running these two stages without the GUI

Both stages are plain functions in `services/stages/`, so they run outside the
canvas — for batch work, a farm task, or a quick check from a shell:

```bash
python -m services.stages fal-generate ref.png --model fal-ai/hunyuan3d-v3/image-to-3d
python -m services.stages fetch       https://host/mesh.glb --out downloads/
python -m services.stages glb-to-fbx  mesh.glb  --out out/
python -m services.stages usd-package mesh.fbx  --out pkg/ --name hero_prop --flat
python -m services.stages chain       https://host/mesh.glb --out pkg/ --name hero_prop
python -m services.stages comfyui-serve --json          # start ComfyUI, leave it up
python -m services.stages comfyui-serve --stop --pid N  # stop that one again
```

`comfyui-serve` is the odd one out: it produces no asset, and it is the only
command here whose point is a process that outlives it. It exists because a
`comfyui` run only submits to a URL, so the Blender addon — which has no other
way in — could not start a server at all. The command line it uses is shared with
the app's ComfyUI node and the launcher's service manager (`services/comfy_server.py`),
so all three start the same server the same way.

`glb-to-fbx` and `chain` accept a URL as well as a path — they fetch first — so a
generation stage's output goes straight in.

`fal-generate` takes a local image or a URL (local files are uploaded first),
needs `FAL_KEY` in `.env` or `--key`, and passes extra model arguments through
with repeatable `--arg k=v` (values parsed as JSON, so `--arg seed=42` and
`--arg enable_pbr=true` arrive as a number and a bool). `--json` prints the PBR
map URLs alongside the mesh URL instead of just the mesh.

Progress goes to stderr and the result path to stdout, so `MASTER=$(python -m
services.stages chain mesh.glb)` captures just the path. Tool paths resolve the
same way as in the nodes (explicit argument → `BLENDER_EXE` / `USD_PACKAGER_EXE`
→ the usual install locations), and `--blender` / `--tool` override them.

From Python:

```python
from services.stages import fal_generate, fetch, glb_to_fbx, usd_packager

gen = fal_generate.run("ref.png", model_id="fal-ai/hunyuan3d-v3/image-to-3d", log=print)
print(gen.model_url, gen.fmt, gen.maps)

# Generation stages return hosted URLs and processing stages read local files;
# fetch bridges them. A path or file:// URL passes through untouched, so this is
# safe to call on whatever you happen to have.
mesh = fetch.run(gen.model_url, ext=gen.fmt, log=print)

fbx = glb_to_fbx.run(mesh, log=print)
pkg = usd_packager.run(fbx, name="hero_prop", flat=True, log=print)
print(pkg.master, pkg.output_dir)
```

Failures raise `services.stages.StageError` with the message the node would have
shown in its status line.

---

## Blender addon

`aigenesis_bridge.py` drives the pipeline from inside Blender — install it with
**Preferences → Add-ons → Install from Disk**. A build ships it in the output root,
next to `AIGenesis.exe`; from a checkout it is `blender_addon/aigenesis_bridge.py`.
Panels appear in the 3D viewport sidebar under **AIGenesis**, and in the **USD
Stage editor** sidebar on builds that have one.

| Button | What runs |
|---|---|
| Generate (fal.ai) | each queued image → `fal-generate` → `fetch` → imports the GLB |
| Run Graph (node editor) | the whole wired chain, once per queued image |
| Generate (ComfyUI) | each queued image → `comfyui` against a running server → imports the best mesh |
| Start / Stop ComfyUI | `comfyui-serve` — starts the bundled server, or stops the one this addon started |
| Add Images | queues images to generate from — multi-select for a batch |
| Explain Retopo Choice | `retopo --plan` — what the router would pick, and why |
| Retopologise Selection | selection → GLB → `retopo` → imports the result |
| Package to USD | selection → `chain` (FBX → USD) → adds it to the open stage |
| Push to Asset Library | `library-push` on a package's master `.usda` |

Nothing runs in Blender's Python. Every button shells out to
`python -m services.stages` (or `aigenesis-cli.exe`), because Trellis2 needs
ComfyUI's own interpreter and a CUDA 13 driver either way, and because installing
Pillow/trimesh/fal into Blender's site-packages would break on the next upgrade.
Operators are modal — a two-minute remesh does not freeze the window, and Esc
cancels — and only one stage runs at a time, so the buttons grey out while one is
working.

A ComfyUI run only ever submits to a URL; nothing in the stage path spawns a
server. The panel says so before it costs you anything — "ComfyUI not running",
with **Start ComfyUI** underneath it and Generate greyed out — and Start shells
out to `comfyui-serve` like every other button. The server is detached, so it
outlives both the command and Blender: Esc stops waiting for it, not the server
itself. **Stop ComfyUI** appears only for a server this addon started, since one
started by the app is not the addon's to kill.

### The node graph

The sidebar's buttons each run one stage. For a chain of them there is a node
tree: set a node editor to **AIGenesis** (or hit **New AIGenesis Graph** in the
sidebar, which makes one already wired), and **Run Graph** walks it downstream
from the Image node — once per queued image, so a graph and a batch are the same
run.

| Node | Stage |
|---|---|
| Image | the queue, or one file — where a run starts |
| Model Selector | which fal model, and extra `--arg` pairs |
| 3D Generator (fal.ai) | `fal-generate` → `fetch` |
| ComfyUI | `comfyui`, on an image or on four split views |
| Turnaround Split | `split` — a sheet into panels |
| Retopologise | `retopo`, in this Blender |
| GLB → FBX | `glb-to-fbx` |
| USD Packager | `usd-package` |
| Asset Library Push | `library-push` |
| Import to Scene | brings the mesh into the open scene |
| Write | copies what reaches it into a folder |

The sidebar in the node editor lists what will run, in order, with the running
node marked — and the node itself says `running…` while it is. What each node
produced stays on it, so a graph you come back to still says what came out.

Nodes that are **not wired to the Image node** do not run, and are counted as
skipped rather than ignored quietly; a muted node passes its input through, as
elsewhere in Blender. Before anything starts, the graph is checked and the
problems are named: a required input left unconnected, two Image nodes, a cycle,
or a wire Blender allowed but the pipeline cannot use (an image into an FBX
input) — because the alternative is a stage failing four minutes later and
complaining about a file rather than a wire.

The app's canvas is the richer editor and stays the authority: nodes that are
mostly Qt do not exist here — the Asset Picker's AWS browser, the Viewer (the
scene is the viewer), Houdini retopo, and the rig nodes the app keeps out of its
own catalogue. A node here is a stage in `services/stages`, spelled the way the
CLI spells it; where the two ever disagree, `aigenesis-cli --help` is the
arbiter, because it is what runs.

### The image queue, and batches

Generation works off a **queue of images**, drawn in the panel as thumbnails with
a status each: waiting, running, imported, failed. Hitting **Generate** with an
empty queue opens the file browser and runs what you pick, so one image is still
one click; picking several — or adding more with **+** — makes it a batch, and the
button says how many (*Generate 12 Images*). Items run one after another, one
subprocess at a time, because ComfyUI has one GPU and fal charges per call: a
batch is meant to be left running rather than to be fast.

A failure does not stop the batch. The image that failed keeps the reason on its
thumbnail (`402: out of credit`), the rest carry on, and running again re-sends
only what has not been imported — so two failures out of twenty cost two calls,
not twenty. Imported objects are named after the image they came from.

Progress is drawn **in the panel** as well as printed to the system console: the
stage's own log lines, the elapsed time, and which image of how many is in flight.
The console is still there for a developer who has one open, but on Windows it is
a window nobody has open, which is why a five-minute generation used to look like
nothing happening at all. **Copy** puts the whole log on the clipboard — more than
the dozen lines on screen — for a bug report. Thumbnail size and how many log
lines to keep are in the addon preferences.

### What the build stamps

Two things are written into the shipped copy of the addon, because the addon may
not import the app and Blender's Install from Disk copies the file away from
everything that could have told it: the **CLI path** below, and the **fal model
list**, read from `ui/nodes/model_node.py` so the two UIs offer the same models
under the same names. A hand-maintained copy of that list drifted far enough to
offer a Meshy endpoint that answers 404. A source checkout uses the addon's
built-in fallback list instead.

### Finding the CLI

The copy shipped in a build is stamped with that build's `aigenesis-cli.exe` path,
so it needs no configuring — Blender's Install from Disk copies the file into its
own addons folder, where nothing else would survive to say where it came from. The
addon preferences show which candidate won. In order:

1. the **aigenesis-cli.exe** preference — the exe or the folder holding it
2. **`$AIGENESIS_CLI`** — same, exe or folder; the one to set when deploying
3. the build this copy of the addon shipped with
4. the folder the addon is loaded from, for a distribution registered as a
   Blender **Scripts** path rather than installed
5. **`PATH`**

Failing all five it runs from source, which needs **Repo** plus an interpreter that
can import the repo's dependencies — not Blender's, which has no Pillow, trimesh or
fal client. Retopo is always run with `--blender bpy.app.binary_path`, so the remesh
happens in the Blender you are running rather than whichever install the app would
find.

---

## Batch Mode

Toggle **◫ Batch Mode** in the header. The canvas stays the editor; the queue
holds the work — one card per asset, reorderable by drag, retryable per item.

**What it runs.** Not just the generator: the pipeline is read off the canvas by
walking the wires downstream from the ComfyUI or fal Generate node, so the
selected workflow's whole chain runs for every item (e.g. ComfyUI → Retopo →
GLB→FBX → USD Packager). A graph you have rewired works the same way — whatever
is connected is what runs. Stage nodes that a missing wire has cut off from the
generator are named in the strip as *skipped*, and nodes batch cannot run yet
(Asset Library Push) say so.

**Where items come from**

| Button | Adds |
|---|---|
| `+ Folder` / `+ Files` | Local images |
| `+ AWS assets` | Multi-select over the AWS asset DB — project + type pickers, name/code filter, ctrl/shift or *Select all*. Each item's input is the asset's **turnaround** URL (never its concept art), so assets without one are listed but not selectable. Only thumbnails are downloaded |

Files named `<asset>_front` / `_back` / `_left` / `_right` (also `-`/space, plus
`rear` and `f`/`b`/`l`/`r`) collapse into **one** item carrying four poses. The same
applies to AWS turnarounds whose filenames name views. When an asset has several
unlabelled turnarounds the locked one is used, unless you tick *Queue every
turnaround separately*.

**Rearranging the views.** Select a card, press **Split turnaround into panels**
(the same detection the Turnaround Split node uses), and the four slots — front ·
right · back · left — each pick which panel they take. The splitter's assumption
(panels are front, back, left, right) is applied for you, so you only fix what is
wrong; *Browse…* in any slot takes an image from disk instead. **Apply this order
to all pending** copies the mapping to every other pending item, splitting each in
its own right — one decision for a batch of identically-laid-out sheets. Left
empty, the item's single input is used as-is. The card shows **F R B L** badges for
what is assigned.

**Telling ComfyUI what one image is.** The ComfyUI node's **Input** selector:
*Turnaround sheet (4 strips)* splits it into front|back|left|right; *Single pose
(front only)* uses it whole as the front view. A batch has one image per item and
cannot guess, so this is how you say which.

**Publishing.** Wire an **Asset Library Push** node after the USD Packager and the
batch publishes each item too. It needs a Mihira (Cognito) session: one sign-in
covers the AWS asset browser and publishing alike, and the batch asks for it
**once before starting** — a running job never prompts. The queue's strip shows
who results will be published as while there is still time to sign in.

**Results** land in the first output folder the chain names (normally the ComfyUI
node's), or one temp folder per batch. Every intermediate is kept on the item, and
**Show in viewer** previews the most processed *mesh* — the viewer renders
glTF/GLB, so a USD package is the item's result but not what is displayed.

---

## What's in the repo vs. downloaded by setup.py

| Path | In git | How |
|---|---|---|
| App code (`ui/`, `api/`, etc.) | ✅ | `git clone` |
| Workflows (`workflows/*.json`) | ✅ | `git clone` |
| ComfyUI core (`vendor/ComfyUI/ComfyUI`) | ✅ submodule | `git clone --recurse-submodules` |
| UniRig (`vendor/UniRig`) | ✅ submodule | `git clone --recurse-submodules` |
| usd-packager (`vendor/usd_packager`) | ✅ submodule | `git clone --recurse-submodules` |
| ComfyUI Python runtime (`vendor/ComfyUI/python_embeded`) | ❌ | `setup.py` step 1 |
| Custom nodes (`vendor/ComfyUI/ComfyUI/custom_nodes/`) | ❌ | `setup.py` step 2 |
| Models (Trellis2, RMBG, DINOv3) | ❌ | `setup.py` step 3 (~19 GB) |

---

## Build for distribution

Build a shippable folder with `build.py`. **The recommended build skips ComfyUI** — the app downloads a clean ComfyUI portable + PyTorch + models on first run (~23 GB), so the shipped folder stays tiny (~60 MB) and you never drag your bloated dev `vendor/ComfyUI` (100 GB+ of caches and models) into the release.

```bash
# ── Recommended: no ComfyUI, no models — downloaded on first run ──
python build.py --output C:\Releases\AIGenesis-v1 --skip-comfyui

# Force rebuild even if sources unchanged
python build.py --output C:\Releases\AIGenesis-v1 --skip-comfyui --force

# Full clean rebuild
python build.py --output C:\Releases\AIGenesis-v1 --skip-comfyui --clean
```

| Flag | Description |
|---|---|
| `--output PATH` | Destination folder (default: `../AIGenesis-dist`) |
| `--skip-comfyui` | **Recommended.** Don't copy ComfyUI — app downloads a clean portable + models on first run |
| `--comfyui-src PATH` | ComfyUI source to copy when *not* skipping (default: `vendor/ComfyUI`) |
| `--unirig-src PATH` | UniRig source dir (default: `vendor/UniRig`) |
| `--include-models` | Bundle ComfyUI models into the output (offline installs only — large) |
| `--include-unirig` | Bundle UniRig into the output (skipped by default) |
| `--usd-packager-ref REF` | Branch, tag or commit of usd-packager to build (default: the branch `.gitmodules` pins — `main`) |
| `--usd-packager-sdk-root PATH` | Autodesk FBX SDK root, for usd-packager's native FBX reader |
| `--require-usd-native` | Fail rather than freeze usd-packager with the ufbx fallback — **use this for a release** |
| `--usd-packager-bundle PATH` | Copy an already-frozen bundle instead of building one |
| `--skip-usd-packager` | Don't bundle usd-packager at all |
| `--clean` | Wipe PyInstaller cache before building |
| `--force` | Rebuild even if sources are unchanged |
| `--launcher-only` | Patch `launcher.py` into an existing build without re-running PyInstaller |
| `--jobs N` | Parallel file-copy threads (default: `cpu_count × 2`) |

**Incremental builds**: `build.py` fingerprints all `.py` sources + spec files (MD5). If nothing changed since the last build, PyInstaller is skipped automatically. Use `--force` to override or `--clean` for a full rebuild.

**Prerequisite**: `boto3` must be installed in the build Python (`pip install boto3`).

### usd-packager

`build.py` freezes usd-packager from `vendor/usd_packager` into
`<output>/usd-packager/`, where the USD Packager node finds it with no
configuring. Three things about that step are worth knowing:

- **It builds from a branch, not from the submodule pointer.** The default is
  whatever branch `.gitmodules` pins (`main`); `--usd-packager-ref dev` builds
  from `dev` instead. Either way the *remote tip* of that branch is used, so a
  build picks up work merged since the pointer was last bumped. A checkout with
  uncommitted changes is built as it stands and left alone.
- **It uses its own venv** (`build/usd-packager-venv`), created once and reused.
  usd-packager carries the USD (`pxr`) libraries into its bundle, and those have
  no business in the interpreter that builds AIGenesis.
- **The FBX SDK decides the fidelity.** With an Autodesk FBX SDK present
  (auto-detected from `$FBX_SDK_ROOT` and the usual install paths, or named with
  `--usd-packager-sdk-root`) the native C++ reader is compiled in and skin
  weights survive. Without it, usd-packager falls back to `ufbx` — geometry and
  skeletons, **no skin weights** — which the build warns about twice and
  `--require-usd-native` refuses outright.

Every build ends by making the frozen tool package a real FBX (the rooster
fixture in usd-packager's own repo) with its backend pinned. A freeze can
otherwise succeed and produce a tool that starts, prints its banner and reads
nothing, and the folder looks identical either way. `<output>/usd-packager/.source`
records the commit and backend the shipped bundle came from.

### Using the build outputs

The build produces **two executables that share one `_internal/` runtime**:

```
<output>/
├── AIGenesis.exe          ← the app. Users double-click THIS.
├── comfyui-installer.exe  ← one-time setup/download helper (auto-launched)
├── _internal/             ← shared PyInstaller runtime (Python + PySide6, etc.)
│                            also holds custom_nodes.json, models_manifest.json,
│                            comfyui_extra_requirements.txt (from spec datas)
└── comfyui/               ← created on first run (or bundled if not --skip-comfyui):
                             comfyui/ComfyUI/ + comfyui/python_embeded/ + models
```

**How the two exes cooperate** (automatic — no manual step):

1. The user runs **`AIGenesis.exe`**.
2. It checks for `comfyui/ComfyUI/main.py`. If ComfyUI is installed, the app opens.
3. If ComfyUI is **not** set up yet, it hands off to **`comfyui-installer.exe`**, which:
   - downloads the ComfyUI Windows portable (~2 GB, Python 3.13),
   - clones the pinned custom nodes (`custom_nodes.json`),
   - installs **PyTorch 2.10.0 + cu130 (CUDA 13)** and node requirements into `python_embeded`,
   - downloads the workflow models (`models_manifest.json`, ~19 GB).
4. The user relaunches `AIGenesis.exe` and the app opens.

> Ship the **whole `<output>/` folder** — both exes plus `_internal/`. `AIGenesis.exe` alone won't run; it needs its sibling `_internal/` and `comfyui-installer.exe`. No Python, pip, or `setup.py` is needed on the target — but the [External dependencies](#external-dependencies) (GPU driver, disk, first-run internet) still apply.

### Offline / air-gapped builds

To ship a machine with **no first-run download**, bundle a *clean* ComfyUI (never the 100 GB dev `vendor/ComfyUI`):

```bash
python build.py --output C:\Releases\AIGenesis-v1 \
  --comfyui-src C:\path\to\clean-comfyui --include-models
```

`--comfyui-src` must point at a clean portable whose `python_embeded/` already has `torch 2.10 + cu130` installed and only the `models_manifest.json` models present (~27 GB). Bundling the dev tree instead produces a bloated, possibly broken release.

---

## Models required for the workflow

The default Trellis2 image→3D workflow (`workflows/image23d_fixed.json`) needs the models in `models_manifest.json`. `comfyui-installer.exe` (or `setup.py` in dev) downloads them from HuggingFace into `comfyui/ComfyUI/models/` on first run.

| Model | Path (under `comfyui/ComfyUI/`) | Source (HF) | Size |
|---|---|---|---|
| **Trellis2 pipeline (full repo)** | `models/microsoft/TRELLIS.2-4B/` | `microsoft/TRELLIS.2-4B` | **15.1 GB** |
| Trellis2 shape encoder | `models/Trellis2/encoders/shape_enc_next_dc_f16c32_fp16.safetensors` | `microsoft/TRELLIS.2-4B` | 676 MB |
| Trellis2 Stage-1 decoder | `models/Trellis2/decoders/Stage1/ss_dec_conv3d_16l8_fp16.safetensors` | `microsoft/TRELLIS-image-large` | 140 MB |
| Trellis2 Stage-2 shape decoder | `models/Trellis2/decoders/Stage2/shape_dec_next_dc_f16c32_fp16.safetensors` | `visualbruno/TRELLIS.2-4B-FP8` | 452 MB |
| Trellis2 Stage-2 texture decoder | `models/Trellis2/decoders/Stage2/tex_dec_next_dc_f16c32_fp16.safetensors` | `visualbruno/TRELLIS.2-4B-FP8` | 452 MB |
| RMBG 2.0 (background removal) | `models/RMBG/RMBG-2.0/model.safetensors` | `briaai/RMBG-2.0` | 843 MB |
| DINOv3 ViT-L/16 (image features) | `models/facebook/dinov3-vitl16-pretrain-lvd1689m/` | `facebook/dinov3-vitl16-pretrain-lvd1689m` | ~1.2 GB |

**Total ≈ 19 GB.** Most of it is the `microsoft/TRELLIS.2-4B` repo, which
`Trellis2LoadModel` loads whole: it resolves `models/<repo_id>` and, finding
nothing, would call `snapshot_download` itself — which `COMFYUI_NETWORK_MODE`
(offline by default) forbids.

The pinned custom nodes that consume them (Trellis2, Trellis2-GGUF, GGUF, RMBG, GeometryPack, …) are listed in `custom_nodes.json` and installed automatically.

---

## External dependencies

Not bundled into the exe — required on the machine running the app:

| Dependency | Detail |
|---|---|
| **NVIDIA GPU + CUDA 13 driver** | Trellis2 runs on CUDA. On first run the installer detects a CUDA GPU via `nvidia-smi` and installs **PyTorch 2.10.0 + torchvision 0.25.0 + torchaudio 2.10.0** from `download.pytorch.org/whl/cu130`, plus a matching `pytorch-triton-windows`. Your NVIDIA driver must support **CUDA 13.0** (driver ≥ ~580.xx). No CUDA GPU → falls back to CPU-only torch (very slow). |
| **ComfyUI portable (Python 3.13)** | Downloaded on first run (~2 GB) into `comfyui/python_embeded/`. Ships its own Python — no system Python needed on the target. |
| **Internet access** | Needed on first run to pull the ComfyUI portable, custom nodes, PyTorch wheels, and ~19 GB of models. |
| **Disk space** | ~35 GB free (portable runtime + PyTorch ≈ 8 GB, models ≈ 19 GB after first run). |
| **fal.ai API key** | `FAL_KEY` in `.env` — only for the cloud **3D Generator** node, not the local ComfyUI path. |
| **Blender 4.x** | Required by **GLB → FBX** and by the **Blender — QuadriFlow / Voxel remesh** retopo backends. Auto-detected under `C:\Program Files\Blender Foundation\Blender*` (highest version wins); override with `BLENDER_EXE` or the node's picker. Run headless in a subprocess, not via `bpy`. |
| **Houdini** *(optional)* | Licensed install for the **Houdini Retopo** node; point it at `hython.exe`. Not bundled. |
| **VC++ / OpenGL** | The VC++ 2019 runtime and a software-OpenGL fallback (`opengl32sw.dll`) are bundled in `_internal/`, so the app runs on clean Windows / GPU-less VMs. |

> `flash-attn` and `torch-scatter` are intentionally **not** installed — no Python 3.13 Windows wheels, and building them needs the full CUDA Toolkit (`nvcc`). The workflow doesn't depend on them.

---

## Optional retopo backends

| Backend | Install |
|---|---|
| PyMeshLab | `pip install pymeshlab` |
| QuadriFlow | Binary from [github.com/hjwdzh/QuadriFlow/releases](https://github.com/hjwdzh/QuadriFlow/releases) |
| Instant Meshes | Binary from [github.com/wjakob/instant-meshes](https://github.com/wjakob/instant-meshes) |
| Houdini | Licensed install — set `hython.exe` path in the Houdini Retopo node |

---

## Troubleshooting

**`No FAL_KEY set` / a 401 from fal.** The key is the whole `key_id:key_secret`
pair from [fal.ai/dashboard/keys](https://fal.ai/dashboard/keys), unquoted, in
`.env` or the Generate node's key field. An unedited `.env` placeholder is
treated as unset. Note that a real environment variable wins over `.env`, so
`echo $env:FAL_KEY` is worth checking before anything else. Upload failures also
land in `fal_debug.log` beside the exe (project root in dev), which is where to
look when a frozen build fails with no console.

**The app disappears with no traceback.** Look in `crash.log` next to the exe. It
carries three things: `faulthandler`'s native stack for a segfault, Qt's own
fatal message (`QThread: Destroyed while thread is still running`, and similar,
which `faulthandler` cannot see), and any note the app logged on the way down. A
Windows Event Viewer entry naming `0xc0000409` in `Qt6Core.dll` is the Qt case —
`crash.log` has the reason.

**Batch says "Nothing to run".** The queue runs the graph, so it needs a
generator node — ComfyUI or fal Generate — on the canvas. If it starts but names
stages as *skipped*, those nodes are not reachable from the generator along the
wires: reconnect them and restart the queue, since the plan is snapshotted when
you press Start.

**"ComfyUI never became reachable."** The queue waits up to 6 minutes for the
server to answer before giving up, starting it once if it can. A cold server
loading ~8GB of weights can exceed that on a slow disk — start ComfyUI first and
press Start once it responds.

---

## Project structure

```
AIGenesis/
├── launcher.py            # entry point — setup + launch
├── config.py
├── app_version.py         # app name + version — single source of truth
├── setup.py               # one-command installer
├── build.py               # PyInstaller distribution builder
├── aigenesis.spec         # PyInstaller spec
├── hooks/
│   └── rthook_botocore.py # runtime hook — sets AWS_CA_BUNDLE before user code
├── custom_nodes.json      # pinned custom node repos (installed by setup.py)
├── models_manifest.json   # model download URLs (downloaded by setup.py)
├── requirements.txt
├── .env.example
├── crashlog.py            # crash.log — faulthandler + Qt's own fatal messages
├── workflows/             # ComfyUI workflow JSONs (bundled into exe)
├── styles/                # dark.qss — generated from ui/theme.py, bundled into exe
├── tools/                 # dev utilities (obs_record.py — demo capture over OBS)
├── services/              # background service manager
│   └── stages/            # pipeline stages as plain functions (headless, no Qt)
│                         #   fal_generate · fetch · glb_to_fbx · usd_packager
│                         #   turnaround · asset_library
├── api/
│   ├── auth.py            # Cognito auth via boto3
│   ├── aws_api.py         # AWS API Gateway client
│   ├── aws_db.py          # direct Postgres access to the asset DB
│   └── asset_library.py   # Mihira Asset Library ingest client
├── ui/
│   ├── main_window.py
│   ├── canvas.py
│   ├── node.py
│   ├── theme.py           # design tokens — the source of truth for the styling
│   ├── pipeline.py        # reads the canvas as a list of steps; runs one item
│   ├── batch_queue.py     # the queue panel, its runner and per-item threads
│   ├── auth_gate.py       # the one sign-in check, shared by every AWS feature
│   └── nodes/
│       ├── asset_node.py
│       ├── comfyui_node.py
│       ├── turnaround_split_node.py
│       ├── generate_node.py
│       ├── retopo_node.py
│       ├── houdini_retopo_node.py
│       ├── viewer_node.py
│       ├── file_node.py
│       └── test_asset_node.py
└── vendor/                # gitignored runtime (populated by setup.py)
    ├── ComfyUI/
    └── UniRig/
```
