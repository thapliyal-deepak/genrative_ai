# AIGenesis — System Requirements

For the packaged app (`AIGenesis.exe`). Nothing here needs Python or a developer
setup — the app ships its own runtime.

---

## Minimum, to run the app at all

| | |
|---|---|
| **OS** | Windows 10 or 11, 64-bit |
| **Disk** | ~1 GB for the app itself |
| **Display** | The window opens at 1600×900; smaller screens work but the graph, queue and properties column get cramped |
| **Internet** | Only if you use cloud generation or the local ComfyUI setup |

At this level you can run the **cloud** path — fal.ai generation, the viewer,
the results window, Write — and any retopo backend you have a binary for. You
cannot run the local ComfyUI/Trellis2 path.

---

## To run local generation (ComfyUI + Trellis2)

This is the demanding half, and all of it is first-run setup.

| | |
|---|---|
| **GPU** | **NVIDIA with a CUDA 13.0-capable driver** (driver ≈ 580.xx or newer). Setup detects the GPU with `nvidia-smi` and installs PyTorch 2.10.0 + torchvision 0.25.0 + torchaudio 2.10.0 from the `cu130` wheel index. No CUDA GPU falls back to CPU-only torch, which works but is slow enough not to be worth it. |
| **Disk** | **~35 GB free** — ~8 GB for the ComfyUI runtime and PyTorch (measured), ~19 GB for models, plus headroom for output |
| **Download on first run** | **~23 GB** — ComfyUI portable ~2 GB, PyTorch ~2 GB, models ~19 GB |
| **Install location** | **A local disk.** Setup refuses to install ComfyUI onto a mapped network drive or UNC path: extracting ~15 GB over SMB was measured at ~59 minutes against a NAS share. An existing ComfyUI that already lives on a share can still be *used* — only creating one there is blocked. |
| **Python** | None needed. ComfyUI portable brings its own Python 3.13. |

Most of the 19 GB is the `microsoft/TRELLIS.2-4B` repo (15.1 GB), which the
Trellis2 loader node loads whole.

> **Not yet measured: RAM and VRAM.** We have no verified figures for how much
> system memory or GPU memory a Trellis2 run needs, so this sheet deliberately
> does not quote any. Treat a machine that meets everything else as *likely*
> rather than *known* until we measure it on target hardware.

---

## Per-feature dependencies

Install only what you use. Everything here is external to the app.

| Feature | Needs | Notes |
|---|---|---|
| **3D Generator** (fal.ai) | A fal.ai API key | The whole `key_id:key_secret` pair. Cloud only — no GPU needed locally. |
| **ComfyUI 3D** | The local ComfyUI install above | Or point the app at an existing ComfyUI anywhere on the machine. |
| **GLB → FBX** | **Blender 4.x** | Auto-detected under `C:\Program Files\Blender Foundation\Blender*`; otherwise pick `blender.exe` in the node. Runs headless. |
| **Retopo — Blender QuadriFlow / Voxel** | **Blender 4.x** | Same install as above; nothing extra to find. |
| **Retopo — QuadriFlow / Instant Meshes / AutoRemesher** | The respective binary | Downloaded separately and pointed at once in the node. |
| **Retopo — PyMeshLab modes** | **Not available in the packaged app** | pymeshlab is not bundled. Use a Blender mode instead — the router will not recommend the PyMeshLab entries in a packaged build. |
| **Houdini Retopo** | A licensed Houdini install | Point the node at `hython.exe`. |
| **USD Packager** | Nothing | The frozen `usd-packager` bundle ships beside the exe. |
| **Asset Library Push** | Network access to the Asset Library API | Plus credentials. |

---

## What ships with the app

You do **not** need to install these — they are inside the bundle:

- The Python runtime and Qt (PySide6), including the embedded 3D viewer
- The Visual C++ 2019 runtime and a software OpenGL fallback (`opengl32sw.dll`),
  so the app starts on a clean Windows install or a GPU-less VM
- `usd-packager`, as its own self-contained bundle

---

## Where files go

- **Results** default to `Documents\AIGenesis\output`. Change it on the **Write**
  node, or per-batch with **Destination…**.
- The app does not write into its own install folder for output, so it is safe to
  install under `Program Files`.
