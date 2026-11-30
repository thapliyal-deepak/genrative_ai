# Unreleased — targeting v0.3.4

Releases are weekly, so this section accumulates for the week and becomes the
v0.3.4 notes when it is cut.

The pipeline runs from inside Blender now. A **Blender addon** ships in the build
next to the exe: generate with fal.ai or ComfyUI from a queue of images, retopo a
selection, convert, package to USD and push to the Asset Library — from a panel in
the 3D viewport, with the result landing in the scene you are already working in
rather than in a folder you then go and import from. On the Mihira USD Stage build
the same panel also appears in the stage editor; stock Blender has no such editor,
so there the addon loads everything except that one panel and says so.

What makes that possible without installing anything into Blender's Python is
**`aigenesis-cli.exe`**, the same stages without a GUI. Every button in the addon
shells out to the code the app and the batch runner already use, so there is one
implementation of a stage and no second one to drift.

The addon also carries **a node graph of its own**, in Blender's node editor: a
node per stage, wired image to mesh to package, run once per queued image — so a
graph and a batch are one run. The app's canvas stays the richer editor and the
authority; what crosses over is the half of a node that is stage arguments.

## ✨ New (Added)

* **A Blender addon, `blender_addon/aigenesis_bridge.py`.** Generate, split a
  turnaround sheet, retopologise the selection, GLB → FBX, package to USD and
  push to the Asset Library, from a panel in the 3D viewport and one in the USD
  Stage editor. Operators are modal, so a two-minute remesh does not freeze the
  window and Esc cancels it. Retopo is invoked with `--blender
  bpy.app.binary_path` — the remesh happens in the Blender you are running, not
  in whichever install the app's resolver would have picked.
* **Nothing runs in Blender's Python, deliberately.** Trellis2 needs ComfyUI's
  own interpreter and a CUDA 13 driver regardless, and dropping Pillow, trimesh
  and fal into Blender's site-packages would break on the next Blender upgrade.
  The addon is UI over a subprocess.
* **The addon finds the CLI itself.** The build ships it in the output root next
  to the exe, stamped with that build's `aigenesis-cli.exe` path — the only clue
  that survives Blender's Install from Disk, which copies the file into its own
  addons folder. Where the stamp is absent or stale it falls back through
  `$AIGENESIS_CLI`, its own folder (for a distribution registered as a Scripts
  path) and `PATH`, before the source-checkout route. The preferences name
  whichever won, so a stale env var pointing at last month's build is visible
  rather than a mystery two stages later.
* **A queue of images, drawn in the panel as thumbnails with a status each**, so
  what is about to be sent is on screen instead of a filename that vanished with
  the file browser. A queue of one and a queue of twenty are the same thing to
  the runner, so **batch generation is the same button**: pick several images and
  they run one after another, one subprocess at a time — ComfyUI has one GPU and
  fal charges per call. One failure does not end the batch; that image keeps the
  reason on its thumbnail, and running again re-sends only what has not been
  imported, so two failures out of twenty cost two calls rather than twenty.
* **Progress is drawn in the panel** — the stage's log lines, elapsed time, and
  which image of how many is in flight. It is printed to the console too, but on
  Windows that is a window nobody has open: a five-minute generation used to look
  like nothing happening at all. Copy puts the whole log on the clipboard for a
  bug report. Only one stage runs at a time, and the buttons say so by greying
  out.
* **The backend is a radio, and each one shows only its own settings** — the FAL
  key where it is needed and nowhere else, and the workflows found in the build
  offered as a list rather than a file path to go hunting for.
* **A node graph in Blender's node editor.** A node per stage — image, model,
  fal, ComfyUI, turnaround split, retopo, GLB→FBX, USD packager, library push,
  import, write — wired image to mesh to package and run downstream from the
  Image node once per queued image. It is checked before it runs and its problems
  are named: a required input unconnected, two Image nodes, a cycle, or a wire
  Blender allowed but the pipeline cannot use, such as an image into an FBX
  input. The alternative is a stage failing minutes later and complaining about a
  file rather than about a wire. Nodes not wired to the Image node are reported
  as skipped rather than quietly dropped, a muted node passes its input through,
  and the node that is running says so on itself while the sidebar lists the
  chain in the order it will run.
* **`aigenesis-cli.exe` — the stages without a GUI.** It shares `_internal/`
  with the other two exes rather than bundling a third copy of Python and Qt,
  and it is a console app because its contract is progress on stderr and a
  result on stdout. **Four new headless stages** bring it level with what the GUI
  does: `comfyui` (submit a workflow, wait, collect the meshes), `retopo` (route
  the algorithm from the mesh, or `--plan` to print the reasoning and run
  nothing), `split` and `library-push`. Every command takes `--json`, which is
  the form a caller that is not a shell should read — a stage with several
  outputs cannot say all of it in one line.
* **The ComfyUI submit and the "which output is the mesh" reading moved into
  `services/`**, with the GUI node calling the same functions the CLI does. A
  headless run that disagreed with the GUI about either would be worse than no
  headless run at all.
* **A system requirements sheet, shipped next to the exe.**
  `SYSTEM_REQUIREMENTS.md` answers "will this machine run it" without launching
  anything, split by what you actually use: the app alone needs little, the local
  ComfyUI path needs a CUDA 13 driver, ~35 GB of disk and a local — never network
  — install location. It says outright that RAM and VRAM are unmeasured rather
  than quoting a guess. `README.md` and `RELEASE_NOTES.md` are copied into the
  output root beside it.

## 🐛 Bug Fixes (Fixed)

* **A fresh install could not generate with Trellis2 at all.** The first
  sparse-conv kernel makes Triton JIT-build a CUDA shim, that compile includes
  `Python.h` and links `pythonXY.lib`, and the *embeddable* Python the ComfyUI
  portable is built on ships neither. Triton's `find_python()` only warns when
  the import library is missing, so the link failed on unresolved symbols and
  surfaced as a C compiler exiting non-zero — ~80 seconds into a run, after a
  ~23 GB download. Setup fetches the version-matched dev files from NuGet
  (13.7 MB) on every launch rather than only after extraction, since the
  installs already in the field are the ones missing them. Dev machines hid
  this: the files had been copied in there by hand.
* **The Meshy entry in the addon was dead.** The hand-written model list shipped
  with a guessed `fal-ai/meshy/image-to-3d`, which fal answers with a 404. The
  build now stamps the list from the app's own `FAL_MODELS` — parsed rather than
  imported — so the two cannot disagree again.
* **Imported objects are named after where they came from.** Not after whatever
  the generator called its mesh node, which for several of them is "material".
* **The sidebar no longer warns that it is unconfigured while holding a working
  CLI.** It reported on the saved preference rather than the path it had actually
  resolved, so a build that had found its own exe still greeted you with a
  warning.
* **`--help` could not print itself.** The help text and the progress lines are
  full of `→` and `…`, and a console on cp1252 — what a double-clicked exe or a
  service account gets on Windows — raises `UnicodeEncodeError` on the first one:
  argparse died in `charmap_encode` on the arrow in "GLB → FBX → USD package".
  Both streams are UTF-8 with `errors="replace"` before anything can print, and
  the frozen build names itself `aigenesis-cli` in its usage text instead of
  telling the reader to run `python -m services.stages`, which is advice they
  cannot follow — there is no python on that machine.
* **A failed turnaround split no longer costs the item, and no longer hides
  why.** The split is retried once, which is what an operator was doing by hand
  anyway, and the first failure's traceback reaches the activity log, where
  previously only the message did — and the message named neither the line nor
  the object. See the limitation below: the cause is still not established.
* **Blender was missing from the README's dependency table**, though GLB → FBX
  has always needed it and 0.3.3 added two retopo backends that do too.

## Known limitations

* **The split failure is survivable, not solved.** `'cell' object is not
  subscriptable` and `'range_iterator' object is not subscriptable` — different
  unrelated types in the same slot on different runs — is the shape of a
  use-after-free rather than a logic error, and 240 concurrent splits across 30
  processes did not reproduce it. The one closed-over list being subscripted is
  now passed as an argument, which removes the only construct in the file that
  could put a closure cell where a list belongs: a removed suspect, not a proven
  fix. The retry is what makes it survivable meanwhile.
* **Not every node has a Blender counterpart.** What crosses over is the half of
  a node that is stage arguments; the other half is Qt and cannot be imported
  there. So the Asset Picker's AWS browser, the 3D Viewer (in Blender the scene
  is the viewer), Houdini retopo and the rig nodes have no equivalent, and the
  app's canvas remains the authority for a graph.
* **The addon's CLI path is stamped per build.** Upgrading the app without
  reinstalling the addon leaves it pointing at the old exe — it still runs, and
  the preferences say which path it is using, but the stages will be the
  previous release's.
* **One stage at a time, and one subprocess at a time.** The addon does not run
  two generations in parallel even where fal would allow it; the buttons grey out
  while something is in flight.

---

# Release v0.3.3 (2026-08-17)

The window rearranged around what people actually do with it. The batch queue is
the view you land on, with the nodes and the activity log as tabs underneath —
the graph is a click away instead of a mode away. A **Write node** now owns the
one question of where output goes, replacing the ⬇ Save bar that seven separate
nodes each carried their own answer to. A **results window** gathers every mesh
a batch produced, one row per asset, instead of showing whichever one you last
clicked. Nodes are added with **Tab** at the cursor and wire themselves to the
selection, so the sidebar is gone.

Underneath the rearranging: **retopo picks its own algorithm** from the mesh and
tells you what it passed over and why, with Blender added as a backend that
needs no binary hunt; **ComfyUI names the models a workflow needs** before the
run rather than failing partway through; and the fal fixes that the 0.3.3-beta
builds have been carrying — two silent crashes, Hunyuan3D v3, remote meshes into
retopo — ship here.

## 🐛 Bug Fixes (Fixed)

* **A third silent crash: thumbnails.** A `QPixmap` is a paint device tied to
  the platform's graphics system, and building one off the GUI thread faults the
  process — intermittently, with no traceback. Loaders hand over a `QImage` and
  the conversion happens on the GUI side.
* **A crash during startup, before the window appeared.** Twelve simultaneous
  HTTPS handshakes for 48-pixel icons turned out to be dangerous rather than
  merely wasteful: the crash handler dumps *all* threads, so a benign Windows COM
  retry code during startup walked a dozen mid-handshake SSL threads and took the
  process down. Three fetches at a time, started once the window is up.
* **"Where are my results" has an answer before the first run.** Chains that
  named no folder of their own fell back to a temp directory, so a finished batch
  sat in `%TEMP%\batch_xxxxxxxx` under a random name held only in memory —
  Windows is entitled to clean that up, and closing the app lost the only record
  of where it was. Results default to `Documents\AIGenesis\output`, the button
  opens it whether or not a run has created it, and the location survives a
  restart. A fresh install no longer greets you with "No destination set", which
  read as something being misconfigured when the folder was just empty.
* **A cleanly composed turnaround sheet is no longer read as a failed split.**
  Four panels at exactly one quarter each — anything laid out by a tool — matched
  the fallback the code used to detect failure by, so a perfectly good split was
  reported as a guess.

* **Two hard crashes with no traceback to show for them.** A node kept its
  worker in `self._worker`, so a second run dropped the last reference to the
  first — and Python collecting a live `QThread` is not an exception, it is a
  qFatal: `QThread: Destroyed while thread is still running`, which Windows
  reports as `0xc0000409`. Releasing on `done`/`failed` was too early, since
  both are emitted from inside `run()`. Every worker is now held until
  `finished()` and then waited on. Seen for real after a Meshy generation
  completed *successfully* — the crash landed on the result.
* **The viewer downloaded the same mesh twice and crashed doing it.** A
  generate node announces its result on `model_ready` and again on the
  `model_url` port, so a viewer wired to both fetched one URL twice. The
  duplicate download was the harmless part; the crash was the second downloader
  overwriting the first mid-flight.
* **Retopo takes a mesh straight from the 3D Generator.** Its input carries a
  fal CDN URL, and trimesh refuses one with `unable to load URL with
  allow_remote=False` — which reads like a broken install and had you checking
  your Python environment for a problem that was not there. Remote meshes are
  downloaded first, in both Retopo and Houdini Retopo.
* **Hunyuan3D v3 generates.** It calls its input `input_image_url` rather than
  `image_url` and rejected every request with a 422. Since the rejection names
  the field it wants, the request is retried under that name — no per-model
  quirk table to go stale.
* **One flaky moment no longer costs a batch item.** Image uploads retry three
  times with backoff, but only for real network faults — timeouts, resets,
  handshake failures. A 401, 403 or 422 means fal understood you and said no,
  so resending it is pointless and it is not retried.

## ✨ New (Added)

* **The batch queue is the main view.** It used to be a mode you switched into,
  which replaced the canvas — right when the graph was the app and a batch was an
  errand, backwards once the queue became where the work happens. Nodes and the
  activity log are tabs along the bottom.
* **Tab drops a node under your cursor and wires it up.** It lands where you
  asked rather than in the middle of the view, and connects to the selected
  node's ports when the names say they belong together — the same edges the
  built-in workflows draw. A port pairing it does not recognise is left
  unconnected on purpose: a missing wire is visible on the canvas immediately,
  where a wrong one quietly feeds a stage the wrong file and shows up as a stage
  error minutes later.
* **A Write node decides where output goes.** Every mesh-producing node used to
  carry its own Save bar, so the answer to "where do my files go" depended on
  which stage you asked, and a batch had a separate global destination none of
  those bars knew about. One node holds it now, the way a compositor's Write node
  does: a folder, a format, and that is the destination for the button and for a
  batch run alike. It accepts anything the graph can hand it — FBX, BVH — and
  offers a plain copy when a conversion would be meaningless.
* **A results window for the whole batch.** Looking at your results no longer
  requires having wired a viewer into the graph, and it is no longer one mesh at
  a time. Everything under the destination folder is gathered — including an
  earlier batch that wrote to the same place — as **one row per asset**, since a
  single run writes several meshes for the same thing (WhiteMesh, Refined,
  Textured, plus retopo and FBX output) and listing each as its own row buried
  the asset you were looking for. Its variants are a dropdown above the view.
  **Browse folder…** points the window at anything, and **Send to File node**
  hands a mesh back to the graph, closing a loop that used to mean memorising a
  filename and finding it again in a file dialog.
* **Mesh stats, in the panel and burned into the picture.** Triangles, vertices,
  meshes, materials, textures, draw calls, file size — the questions you actually
  ask of a generated asset, and ones a screenshot could not answer before. Read
  from the glTF header rather than the geometry, so a 60 MB mesh costs a few
  hundred kilobytes to measure instead of being fully decoded. Because the
  numbers are written into the page, they survive a fullscreen, a screenshot for
  review, or the HTML being sent to someone.
* **A warning when a mesh is Z-up.** glTF is Y-up by spec, and a Z-up export
  arrives lying on its side everywhere downstream. Flagged only when Z is
  clearly the long axis, so cubes and flat props do not trip it.
* **Retopo picks the algorithm, and argues its case.** Six entries in a dropdown
  is six ways to be wrong unless you have memorised each remesher's failure
  modes — which are already known here: some abort on non-manifold input, the
  field-guided ones need a closed surface, QuadriFlow rounds creases unless told
  otherwise, pymeshlab must never be suggested in a packaged build, and field
  remeshing a million faces takes minutes when decimating first does not. The
  router measures the mesh, applies those rules, and returns its choice, a target
  face count, the reason, **and every alternative it passed over with why** — a
  router you cannot argue with is not one anybody would trust with a 50-item
  batch. It is thresholds, not machine learning, deliberately: the features a
  classifier would want (quad ratio, n-gon density) are constant zero on
  triangles-only glTF input.
* **Blender as a retopo backend** — QuadriFlow for quality, voxel remesh as the
  fallback that does not care how broken the input is. The only backend with no
  binary to hunt down: Blender is already required for GLB → FBX, so pointing
  that node at a build makes retopo work too.
* **ComfyUI tells you which models are missing before the run.** It asks the
  server what it can see rather than scanning a local folder, which is the only
  answer that is correct for a remote server, a custom install, or a custom
  node's own model paths. The parser is shared with the code that submits the
  job, so the check cannot pass a graph that then fails.
* **The properties column stacks what you open**, so a queue item and a couple
  of nodes can be inspected together, each closed with its own ✕.
* **Setup refuses to install ComfyUI onto a network drive.** A frozen build
  installs ComfyUI beside its own exe, so running the app from a share quietly
  targeted the share: ~15 GB extracted over SMB, measured at ~59 minutes
  against `\\nas01\devs`, with nothing on screen suggesting anything was wrong.
  Setup now stops and tells you to run from a local disk or point
  `COMFYUI_CUSTOM_PATH` at an existing install. A ComfyUI that already lives on
  a share still works — only creating one there is refused.
* **The Download format moved to the Model Selector, and follows the model.**
  It was a fixed GLB/OBJ menu on the 3D Generator that offered the same two
  options no matter what was wired to it. Each model can give you different
  things, so the menu is now built per model: Meshy offers glb, fbx, obj, usdz
  and stl; the rest offer glb and obj, which is what the local converter can
  write.
* **Meshy's OBJ is Meshy's OBJ.** A Meshy job returns the mesh in several
  formats at once and we were keeping only the GLB, so asking for OBJ ran that
  GLB back through trimesh — which flattens the scene to one mesh and drops the
  materials. The formats the model exported itself are now downloaded directly,
  at no extra cost, with the topology and UVs you asked the model for. The
  button tells you which you are getting. Verified against a live job: fbx,
  obj, stl and usdz alongside the glb, and the saved OBJ is Meshy's own export
  rather than a local conversion.
* Batch writes the chosen format alongside the GLB as `<Item_Name>.<fmt>`.

## ✨ Improvements (Changed)

* **Every node that finishes a mesh shows it.** Three did before, and each went
  looking through the scene for a viewer to hand it to — so a manual retopo
  produced a GLB that nothing displayed. The window handles it for every node
  whose output can actually be drawn.
* **One 3D view, in whichever place you are looking.** There is exactly one web
  view in the app (each is a Chromium process), and it used to live in the
  results window, so seeing a mesh meant opening a second window. It sits in the
  Write node's properties card and moves to the results window when that opens,
  still showing what it was showing.
* **Item details no longer hide the nodes.** The right column was a two-page
  stack, so an open node and a clicked queue item were mutually exclusive — the
  item's details would only appear after closing every node. Both are cards in
  one column now.
* **The graph always carries GLB.** Nothing downstream reads anything else —
  the viewer is glTF-only, GLB→FBX drives Blender's glTF importer specifically,
  and retopo and UniRig both assume it. Choosing OBJ changes what the Download
  button saves, never what flows to the next node.

## 🚨 Breaking Changes

* **The ⬇ Save bar is gone from every node.** Saving a mesh from the middle of a
  chain is no longer how output works: wire the file to the **Write** node
  instead, which takes FBX and BVH as well as meshes and is the one place that
  decides where anything lands.
* **The 3D Viewer node is gone**, along with the node sidebar and the preview
  area in the batch inspector. Meshes appear in the properties column and in the
  results window rather than needing a viewer wired into the chain; nodes are
  added with **Tab** instead of dragged from the sidebar. The workflow presets
  are renamed to match — no more "→ View".
* **Rodin's Format parameter is gone.** It was the only setting that could put
  a non-GLB mesh on the graph, where the viewer renders nothing and the FBX
  step fails inside Blender. Rodin now generates glb; usdz, fbx, obj and stl
  are on the Save Format menu and produced by conversion. A saved graph that
  set it keeps working — the value is ignored.

## Known limitations

* **A native OBJ opens without its materials.** Meshy's OBJ carries `mtllib
  model.mtl` and `usemtl`, but its `model_urls` has no MTL entry — fal does not
  return that file, so there is nothing to save beside the mesh and most
  viewers will report it missing. Geometry and UVs are intact. For a mesh that
  carries its own materials, save GLB or FBX; for the maps as separate files,
  generate with PBR enabled and take them off the map ports.
* **The crashes are fixed at the pattern, and confirmed by running it — but no
  test guards them.** Every worker the four nodes start is held to
  `finished()`, so a `QThread` created somewhere new and dropped early would
  fail the same silent way, and nothing in the suite would notice.
* **`ui.nodes` cannot be imported from a plain script on the real Qt platform.**
  `import ui.nodes.asset_node` returns in 0.2s under
  `QT_QPA_PLATFORM=offscreen` and hangs indefinitely under `windows`, so a test
  harness or CLI that pulls in a node module must run offscreen. `main.py`
  itself is unaffected. Found while testing this release; not diagnosed.
* **A native OBJ or FBX is geometry only.** Meshy returns the maps as separate
  files under `texture_urls`, which arrive on the map ports — the saved mesh
  does not carry them.

---

# Release v0.3.2 (2026-08-12)

Batch mode, corrected against a day of actually running it. Most of what follows
was found by doing a genuine cold install and a real generation rather than by
reading the code — including the fact that the bundled workflows could not load
their model at all.

## 🐛 Bug Fixes (Fixed)

* **The bundled workflows can load their model.** Both graphs drive `Trellis2LoadModel` with `modelname=microsoft/TRELLIS.2-4B`, which the node resolves to `models/<repo_id>`. The manifest never installed that repo — it fetched a hand-picked set of files to different paths — so the node fell back to downloading 15 GB itself, which `COMFYUI_NETWORK_MODE=offline` (the default) forbids. Every batch item failed with `LocalEntryNotFoundError: outgoing traffic has been disabled`, which reads like a network fault and is not one. The gap existed from the first commit; dev machines hid it because the node had already downloaded the model there before offline mode existed.
* **A batch runs what is wired up now.** The plan was read once at Start, so deleting a stage mid-queue changed nothing and the removed node kept running. It is re-read per item — never mid-item, which is what the original snapshot was protecting.
* **The viewer shows the textured mesh.** Preview picked the *most processed* mesh, which after retopo is geometry only, so a textured result sat one entry earlier while the preview looked like generation had lost its textures.
* **ComfyUI outputs are collected in any format the export node emits.** `Trellis2ExportMesh` offers glb, obj, ply, stl, 3mf and dae, and names its output `glb_path` whatever you pick — but the gather filtered on `.glb`, so a workflow set to obj ran for minutes and then failed with "no GLB found in outputs".
* **USDZ is no longer offered as a conversion.** trimesh has no usdz exporter, so the option could only ever raise. It is still offered when the mesh *already is* usdz — saving in the source format is a copy, and fal models do return usdz.

## ✨ New (Added)

* **Cancel.** The toolbar had Pause and Start but no way to stop a running job, and the runner's `stop()` was dead code nothing called. Cancel stops the queue, POSTs `/interrupt` to ComfyUI — the prompt it already accepted keeps using the GPU otherwise — and marks in-flight items cancelled. It reaches ComfyUI only: an item already in Blender or usd-packager finishes its current subprocess.
* **One folder per item.** Every artefact now lands in `<out>/<Item_Name>/` — mesh, white and refined variants, PBR maps, FBX and USD subfolders. fal's texture maps are fetched rather than left as CDN links that expire, and named after the map instead of a hash.
* **Download offers the result's own format**, alongside the GLB/OBJ conversions — so a ply or stl from a workflow, or a usdz from fal, saves as-is.

## ✨ Improvements (Changed)

* The model report counts optional models separately, says how many files were actually checksum-verified rather than implying all were, and no longer announces "all 0 required model(s) present" on a rerun with nothing to do.
* Snapshot repos are listed with `?blobs=true`, so a 15 GB download is announced as 15 GB rather than 0.9 GB.
* `COMFYUI_NETWORK_MODE` is documented. It governed the app's default behaviour and appeared in no documentation.
* The three GGUF model entries are removed (~4 GB): no bundled workflow contains a GGUF node, so nothing ever loaded them.

## 🚨 Breaking Changes

* **First-run download grows from ~9 GB to ~19 GB**, because the model the workflows actually need is now fetched. Disk ~35 GB. An existing install that already has `models/microsoft/TRELLIS.2-4B` is unaffected.

## Known limitations

* **A generation was verified for the ComfyUI path only** — one item, 433 seconds, outputs collected correctly. The Houdini → GLB→FBX → USD chain is covered by unit tests, not by a real run.
* **fal is still unverified end to end**: `FAL_KEY` was a placeholder here, so everything around the call is tested and the call itself is not.
* **Cancel does not reach Blender or usd-packager**, only ComfyUI.
* The textured/white/refined distinction relies on the workflow's export node **titles** (`Textured`, `WhiteMesh`, `Refined_…`); renaming them changes which mesh is previewed.

> **Upgrading:** replace the folder and run the installer once — it fetches
> `microsoft/TRELLIS.2-4B` (15.1 GB) into `models/microsoft/`. Nothing else
> changes; existing graphs, workflows and `.env` files are unaffected.

---

# Release v0.3.1 (2026-08-12)

A first-run and reliability release. 0.3.0 shipped batch mode; actually using it
showed that the installer was the slowest and least legible part of the product,
and that two of the model sources it depends on had quietly died. Setup now
downloads in parallel, says which phase it is in, verifies what it fetched, and
reports what it could not get rather than finishing with silent gaps. The window
also stays responsive while ComfyUI loads, and the batch view slots finally do
what they always claimed to.

Nothing here changes a workflow, a graph, or a file format. Upgrading is
replacing the folder.

## ✨ New (Added)

* **Downloads run 4 at a time** during first-run setup, overridable with `AIGENESIS_DL_JOBS` (1–8; `1` is the old behaviour). ~9 GB of independent files from one host was being pulled through a single stream, which leaves most of a studio connection idle — the limit is per-connection throughput, not bandwidth. HuggingFace snapshot repos are listed up front so their files join the same queue instead of trickling through one at a time.
* **Model files are verified against a sha256** recorded in the manifest, for 8 of the 9 entries. The digest is computed from the same chunks on the way past — no second pass over a 1.4 GB file — and checked *before* the `.part` is renamed, so a file that fails never reaches its final path and can't be mistaken for good on the next run. A mismatch reports as `CORRUPT` and says plainly that re-downloading won't help, because the source is what changed.
* **The Asset Library push can upload straight to object storage** where the server supports it: a presigned `PUT` instead of sending the package through the API, which sidesteps the proxy's 4 GB body limit and stops a slow uploader holding an API worker open. Falls back automatically on older servers, so nothing needs configuring.

## 🐛 Bug Fixes (Fixed)

* **First-run setup no longer dies while installing ComfyUI.** Moving the extracted portable into place raised `PermissionError: [WinError 5]` on `.git/objects/pack/pack-….idx`, leaving the install half-finished. Git marks pack files read-only, Windows refuses to unlink a read-only file, and `shutil.move`'s copy-then-delete fallback died partway through removing its own source. The move is now a rename (which copies nothing, so that path is never reached) and every cleanup clears the read-only bit first. This was hit on a real cold install, not found by inspection.
* **A node whose dependencies fail to install is repaired on the next run.** Requirements were installed once, at clone time, and success was inferred from the folder existing — so a pip failure was *permanent*: every later run saw the folder and moved on. Nine nodes ended up present-but-unusable in one install with no way to fix them short of deleting folders. A marker now distinguishes *installed* from *merely cloned*, and relaunching the installer repairs anything incomplete.
* **An unreadable pip cache no longer breaks a node.** pip aborts an entire requirements file when it cannot read a wheel it built earlier, even though the package is available. That specific failure is now retried once without the cache.
* **The torch probe reports why it failed instead of skipping wheels silently.** It logged `bad torch version ''` and skipped every bundled wheel. It now isolates itself from the frozen app's environment (`-E -s`), prints the real error, and no longer caches a failure — one transient miss used to poison the whole run.
* **The window stays responsive while ComfyUI loads.** The node's readiness probe called `urlopen` on the GUI thread every 3 seconds, and a loading server is its worst case: the port is open so the connection is accepted, then nothing answers until the weights are in. Measured **2031 ms held per tick, every 3000 ms** — the window was frozen through roughly two-thirds of the cold start. The poll now runs off-thread. `Start` and `Generate` did the same thing on click (2 s and 3 s); both now ask whether the *port is bound*, which is the question that actually decides anything and answers in under a millisecond.
* **Two model sources were dead, and no token could have fixed either.** `visualbruno/TRELLIS.2-4B-GGUF` has been deleted — it supplied three of the nine models — and the Stage-1 decoder was being requested from a repo that has never contained it. Repointed to `Aero-Ex/Trellis2-GGUF` (identical paths, sizes matching to the megabyte, verified to return real `GGUF` files) and to Microsoft's own `TRELLIS-image-large`. All nine entries were then re-checked end to end.
* **A gated repo says so before it fails, and one that can't be fetched is skipped.** HuggingFace serves a gated repo's *metadata* publicly, so setup used to list every file, take a 403 on each, and "finish" with the model missing. It now reads the `gated` field and distinguishes the two kinds — `auto` needs the licence accepted once, `manual` needs a human to approve the request and no token will do it — then abandons a refused repo as a unit and moves to the next model.
* **Setup ends with a per-model report** of what arrived and what did not, and is explicit that the app still starts but a workflow needing a missing model is what will fail. An incomplete install can no longer be mistaken for a complete one.
* **Splitting a turnaround in batch mode fills the four view slots.** They were left empty, so an operator faced four blank dropdowns and *Apply this order to all pending* stayed disabled — it has nothing to copy until a view is assigned. The slots now arrive mapped in the splitter's own order, and correcting a wrong guess is one dropdown.
* **Turnaround detection no longer throws away real gutters.** Gaps were located on a smoothed signal and then *measured* there too, but smoothing erodes every quiet run by up to `win` pixels a side — on a 1140 px sheet nothing under ~90 px of gutter could pass a 45 px minimum, and a genuine 60 px gutter measured 35 and was discarded. Every such sheet silently fell back to four equal strips.
* **The ComfyUI node splits the same panels you were shown.** It cut blind equal quarters while the batch queue used content detection, so for any sheet with unequal panels it generated from different images than the ones on screen — invisibly, since both produce four strips.
* **A failed download no longer leaves a `.part` file** to be mistaken for a finished one, and one failure no longer stops the rest.

## ✨ Improvements (Changed)

* Extraction reports a real percentage instead of an indeterminate bar, and download progress is aggregate — files completed and bytes across the whole set. With N files in flight, "42% of shape_dec.safetensors" describes nothing anyone can act on, and the two slowest steps of an install used to look identical while running.
* The batch inspector shows **how the sheet was read** — panel count, whether the cuts were detected or fell back to even quarters, and the widths — with a fallback called out in warning colour, since that is the one case where reassigning panels cannot help.
* `HF_TOKEN` is documented in `.env.example`, which never mentioned it, and is exported as `HUGGING_FACE_HUB_TOKEN` too so ComfyUI's own pinned `huggingface_hub` picks it up for runtime downloads.
* RMBG-2.0 is marked **optional**: it is weights for a node pack no bundled workflow uses, so an install without it is complete, not broken.

## 🚨 Breaking Changes

* **None.** No graph, workflow, node signature or file format changes. `POST /assets/ingest` still works exactly as before and remains the fallback path.

## Known limitations

* **Three models now come from a third-party re-upload** (`Aero-Ex`). The sha256 digests pin the bytes that were reviewed, but they were recorded from that repo — they do not independently attest the upload is faithful to Microsoft's original. Converting the GGUFs yourself is the only way to close that.
* **The dinov3 snapshot repo is still fetched unverified** — the manifest holds no per-file digests for it. A completed file says `(sha256 ok)` only when a check actually ran, so the two are never confused.
* **Abandoning a refused repo is bounded by concurrency, not instant.** With 4 workers, up to 4 files are already in flight when the first 403 lands, so a refused repo costs a handful of requests rather than one.
* **`briaai/RMBG-2.0` needs its licence accepted** before it will download; it is optional, so setup reports it as skipped rather than failed.
* **Batch-over-fal is still unverified end to end** — unchanged from 0.3.0.

> **Upgrading:** replace the folder. If you keep an `.env` beside the exe, add
> `HF_TOKEN` to it — the gated models need one, and `facebook/dinov3-*`
> additionally needs access approved on its model page. An install that already
> has the old GGUF paths keeps working; the repointed sources only matter for a
> fresh fetch.

---

# Release v0.3.0 (2026-08-11)

The release that makes batch mode the point of the app. Until now a queue ran
the ComfyUI node and stopped, so a graph that continued into Retopo → GLB→FBX →
USD Packager produced a mesh and nothing else — the rest was done by hand, one
asset at a time. A queue now reads the pipeline off the canvas and runs all of
it for every item, including publishing to the Asset Library, and it can be
filled straight from the AWS asset DB.

The app is also renamed **AIGenesis**, its styling moves to design tokens in one
module, and it finally records *why* it dies when Qt aborts it.

## ✨ New (Added)

* **Batch runs the whole pipeline.** `ui/pipeline.py` finds the generator on the canvas — ComfyUI *or* fal Generate, whichever the selected workflow placed — walks downstream along the wires and snapshots each node's settings into a plain-data plan. Every queued item runs that plan end to end on its own worker thread, fetching automatically when a stage hands back a URL and a local file is what comes next. Because the plan is a snapshot taken at Start, **a workflow you have rewired works**, and fifty items never fight over one node's live widget state.
* **Pre-flight validation.** A missing workflow JSON, an unwired Model Selector, or an unset `blender` / `usd-packager` / `hython` path is reported once, before anything starts, instead of failing all fifty items identically.
* **Queue AWS assets in bulk.** `+ AWS assets` opens a multi-select list over the asset DB (project and type pickers, name/code filter, ctrl/shift, *Select all*). Each item's input is the asset's **turnaround** URL, never its concept art — a concept painting is not four views of an asset, so assets without a turnaround are listed but not selectable rather than silently generating the wrong thing. Several turnarounds resolve explicitly: view-named files (`…_front`, `…_back`, …) collapse into one four-pose item, otherwise the locked take wins, with a checkbox to queue every take separately. URLs go in as-is, so queueing a project downloads only thumbnails, off the GUI thread.
* **Per-item view assignment.** Select a card and *Split turnaround into panels* runs the same content-density detection the Turnaround Split node uses; four slots — front · right · back · left — then say which panel each view takes. The splitter's own assumption is applied first, so a correctly-ordered sheet needs no clicks and a sheet ordered front · left · back · right is one dropdown away. **Apply this order to all pending** copies the mapping (not the files) to every other pending item, splitting each in its own right — one decision for fifty identically-laid-out sheets. Cards carry **F R B L** badges for what is assigned.
* **Batch can publish.** Asset Library Push is now a pipeline stage, so a queue runs image → mesh → FBX → USD → published asset, each item under its own title. `ui/auth_gate.py` is the single sign-in check shared by the asset browser, the manual push node and the runner: the batch resolves a session **once, before starting**, and refuses to start if it cannot — nothing below the GUI thread ever prompts.
* **`services/stages/`** — the pipeline as importable functions that take plain values, return plain values, report progress through a `log(line)` callback and raise `StageError`, with no Qt import anywhere in the package. Also runnable headlessly: `python -m services.stages fal-generate|fetch|glb-to-fbx|usd-package|chain`, progress on stderr and the result path on stdout.
* **A design-token theme** (`ui/theme.py`) — Material Design's system rendered in neutral graphite at desktop density, as pure Python with no Qt import, because the same tokens are needed by the stylesheet Qt applies once *and* by the code that sets colours at runtime. A `.qss` file plus a parallel set of hex literals is exactly the split that drifts.
* **An Input selector on the ComfyUI node** — *Turnaround sheet (4 strips)* or *Single pose (front only)*. A batch has one image per item and cannot guess what it contains; this is how you say.

## 🐛 Bug Fixes (Fixed)

* **A Qt fatal now leaves a reason behind.** `faulthandler` never saw a `qFatal()`: on MSVC `abort()` becomes `__fastfail(FAST_FAIL_FATAL_APP_EXIT)`, a non-continuable fail-fast that bypasses the SEH handler faulthandler installs. The process vanished leaving only a WER entry naming exception `0xc0000409` in `Qt6Core.dll`, which names no cause. Qt writes the reason through its message handler immediately before aborting, so that handler is now mirrored into `crash.log` — and installed before `QApplication`, since a startup fatal aborts just as silently. The first thing it caught was the batch runner dropping a worker reference while its thread was still running.
* **The app no longer faults on the way out.** CPython's final garbage collection is not suppressed by `gc.disable()` and faulted in this PySide6 build every time, *after* all work was complete — costing nothing but the exit status, which is enough to break any wrapper that checks it. The app now leaves via `os._exit()` once `app.exec()` returns.
* **An unedited `FAL_KEY` reads as unset.** `.env` ships `FAL_KEY=<fal.ai key>`, which is non-empty, so it passed the "no key" check and came back as a `401` from fal's CDN token endpoint — a failure that reads like a dead account rather than a key nobody filled in. Placeholders and stray quotes are now rejected, a 401 says fal rejected the key, and the Generate node's key field pre-fills from the resolved key (batch snapshots that field, so an empty box meant manual runs worked while every batch item failed).
* **Previewing a batch result no longer shows an empty viewer.** Now that the pipeline runs to the end of the graph, an item's headline result is a USD package and `<model-viewer>` renders glTF/GLB only. The queue previews the most processed *mesh* the item passed through and says which artefact is the final one.
* **An asset name with a space no longer fails the item.** USD prim paths must match `[A-Za-z_][A-Za-z0-9_]*`, so packaging "Maya Arora" made the tool exit non-zero on `Ill-formed SdfPath`. Names are normalised (folding accents, so "Sürya" becomes Surya rather than S_rya) and the substitution is logged; the Asset Library title keeps the human name.
* **A single-pose image is no longer sliced into quarters.** Every non-pre-split input was cut into 4 vertical strips unconditionally, so a batch sent the leftmost 25% of a lone pose as "front".
* **Streamed subprocess output no longer dies on a stray byte.** `text=True` decodes with the locale encoding under strict errors, so one cp1252-unmapped byte from Blender or usd-packager failed the stage for an unrelated reason.
* **The activity log keeps up with a chatty job.** A ComfyUI started without `TQDM_DISABLE` sends ~1000 progress lines per asset; painting each one separately is how that turned into an unresponsive window. Lines are now recorded immediately and painted in batches on a timer.

## 🚨 Breaking Changes

* **The executable is renamed** — `Asset3DGenerator.exe` → `AIGenesis.exe`, `asset3d.spec` → `aigenesis.spec`, and the default build output is `../AIGenesis-dist`. Existing desktop shortcuts and any scripts calling the old name need repointing; an existing `../Asset3DGenerator-dist` folder is no longer the default target.
* **The Theater API is gone** — `api/theater.py`, the Theater Push node, the Asset Picker's *Theater* source and `THEATER_URL` are all removed. Publishing goes through Asset Library Push; the Asset Picker defaults to AWS. Any graph built around Theater Push must be rewired.
* **`api/fal_worker.py` is gone**, its logic split between `services/stages/fal_generate.py` and a QThread beside the Generate node. `FalWorker`'s name, signals and constructor are unchanged, so nodes are unaffected; direct importers of `api.fal_worker` are not.

## Known limitations

* **The fal batch path is unverified end to end.** Batch-over-fal was last exercised against a placeholder API key, so every item failed at upload; the fix above is verified at `resolve_key()`, but a full fal batch run has not been made since.
* **Two in flight overlaps stages, not GPU work.** ComfyUI executes its own queue serially, so a second in-flight item only overlaps the non-GPU tail — upload, download, retopo, Blender, packaging. Pipelines that are generate-only see little from raising the limit.
* **Theme adoption is partial.** New surfaces (the batch UI, node chrome, the canvas) read the tokens; several older widgets still carry hex literals, repainted by hand to match the palette.
* **Metallic-roughness still does not reach the USD package** — unchanged from 0.2.0. FBX materials have no slot for glTF's packed MR image, so only base colour arrives.

> **Upgrading:** repoint any shortcut or script at `AIGenesis.exe`, rewire graphs
> that used Theater Push, and drop `THEATER_URL` from `.env`. Put a real
> `FAL_KEY` (`<key_id>:<key_secret>`) in `.env` if yours still holds the
> placeholder — it used to fail as a 401, and now refuses to start the stage.
> Nothing else in `.env` changes, and `usd-packager` ≥ 1.1.0 is still the
> requirement introduced in 0.2.0.

---

# Release v0.2.0 (2026-08-03)

Minor release that closes the last manual step in the pipeline: a finished USD
package now reaches the asset library from inside the graph, and the FBX handed to
the packager is finally correct about its own orientation. Every Trellis asset was
previously arriving in the library lying on its side.

## ✨ New (Added)

* **Asset Library Push node** — publishes a USD package to the Mihira Asset Library over `POST /assets/ingest`, with a new `api/asset_library.py` client handling auth and the upload. Wire it downstream of the USD Packager node and the asset appears in the library catalog. Previously the package had to be uploaded by hand through the library's web form, which also meant it never got an auto-generated thumbnail.
* **`ASSET_LIBRARY_URL`** in `.env` and `config.py`, defaulting to `http://localhost:8080/api` — the local docker stack, whose nginx proxies `/api` to the FastAPI backend. Point it at the deployed host in production.
* **AutoRemesher as a Retopo backend,** alongside QuadriFlow, Instant Meshes and Houdini. It's a user-supplied third-party binary (github.com/huxingyi/autoremesher) — drop it in `vendor/autoremesher/`, or set `AUTOREMESHER_EXE`; frozen builds bundle it when present. Meshes are welded by position first, because Trellis GLBs split vertices at UV seams: every seam then reads as a boundary edge and native remeshers carve holes along it. Welding restores the near-watertight topology they expect.
* **Base-color and metallic-roughness maps are now node outputs** on the ComfyUI node, populated when the workflow saves them — the bundled `image23d_fixed.json` now does. This is the groundwork for getting PBR maps into USD without laundering them through FBX (see Known limitations).

## 🐛 Bug Fixes (Fixed)

* **GLB → FBX no longer loses the axis conversion.** Blender imports glTF (Y-up) into its own Z-up world and, by default, records that conversion as an *object transform*. `usd-packager` reads control points and legitimately ignores object transforms, so the rotation vanished — every asset landed on its side while still carrying honest-looking `upAxis = "Y"` metadata, which gave no clue where the problem was. `bake_space_transform=True` writes the convention into the vertices instead. Verified by reading raw mesh-local extents: Z-tall before, Y-tall after.
* **Texture maps survive the FBX hop.** glTF packs metallic and roughness into a single image and FBX has no slot for the pair, so one PNG is now written per material role as `mat_<Slot>.png` — the naming the packager's texture discovery classifies on. Export uses `path_mode='RELATIVE'` because `COPY` without a saved `.blend` resolves against the process working directory and dies on `PermissionError`.
* **The canvas stays responsive while a job runs.** Viewport updates unioned every pending repaint region, so an animating busy bar plus a dragged node became one near-full-viewport rectangle that redrew the whole dot grid every frame. Now only changed regions repaint, the grid is cached to a pixmap, and `Node.boundingRect()` fully encloses its drop shadow — which had been leaving shadow trails behind dragged nodes.
* **The ComfyUI log pane no longer slows down over a long job.** ComfyUI streams thousands of stdout lines, and an unbounded log document made every append and repaint progressively slower until canvas drag and pan visibly lagged. The log is capped to a rolling window.
* **`build.py --freeze` no longer ships a stale workflow.** The incremental-build fingerprint covered only `.py` and spec files, so editing a workflow, style, or manifest left the cache valid and the build silently reused the previous copy. Bundled data files now count toward the fingerprint.

## 🚨 Breaking Changes

* **None to existing graphs.** The new node is additive and the GLB→FBX fix changes only what the exporter writes, not its inputs or outputs.
* **Requires usd-packager ≥ 1.1.0.** Earlier builds assume `up_axis = "Y"` when the `ufbx` reader is used, so they mislabel a Z-up FBX rather than rejecting it. Rebuild or re-copy the frozen `usd-packager.exe` (`build.py --freeze` in that repo) when upgrading.

## 📚 Documentation

* Recorded where axis fixes belong, because this cost real time to diagnose: fix orientation at the point the data is *authored*, never as a downstream transform. A rotation added inside the packager would corrupt genuinely Z-up assets and hide authoring errors instead of surfacing them. Trellis itself already emits Y-up — verified, tallest axis Y — so nothing in the ComfyUI workflow needed changing, and looking there is a dead end.

## Known limitations

* **Metallic-roughness still does not reach the USD package.** FBX materials are Phong/Lambert with no slot for glTF's packed MR image, so only base colour arrives. The real fix routes the ComfyUI node's existing `base_color` / `metallic_roughness` outputs around FBX entirely.
* **Texture discovery depends on filename keywords,** which is why the export names maps `mat_<Slot>.png` rather than reading FBX material channels.
* **The push node has not been exercised in the running app.** Its workers were driven headlessly (`QT_QPA_PLATFORM=offscreen`), so the widgets, graph wiring, and sign-in row are unverified against a live Qt session.

> **Upgrading:** add `ASSET_LIBRARY_URL` to `.env` (or accept the localhost
> default), and update the bundled `usd-packager.exe` to 1.1.0 or newer. Existing
> `BLENDER_EXE` / `USD_PACKAGER_EXE` settings are unchanged. Assets packaged
> before this release still carry the wrong orientation baked into their USD —
> re-run them through GLB→FBX and the packager to correct them.

---

# Release v0.1.0 (2026-07-10)

First tracked release. Completes the **ComfyUI/Trellis → USD** asset pipeline
end-to-end and ships standalone app + installer builds.

## ✨ New (Added)

* **GLB → FBX node** — bridges Trellis GLB output to the FBX our USD pipeline consumes. Runs **headless Blender** in an isolated subprocess (glTF import → FBX export, textures embedded, factory-clean scene so no default cube or light leaks). Blender is required because trimesh can read GLB but cannot *write* FBX. The `blender.exe` path auto-detects and is persisted to `.env` as `BLENDER_EXE`.
* **USD Packager node** — wraps the standalone `usd-packager.exe` as an isolated subprocess. Takes an FBX plus name / variant / version / `--flat` options, writes a layered USD package, and emits the master `<name>.usda` downstream.
* With both nodes you can go **image → GLB → FBX → structured USD asset package** inside a single graph.
* Separate **app and installer executables** in the frozen build.

## ✨ Improvements (Changed)

* AWS backend integration updated to handle the **beta API** gateway.
* ComfyUI node and environment handling improvements.

## 🐛 Bug Fixes (Fixed)

* Frozen-build crashes and ComfyUI environment issues in packaged builds.

## Install requirements / drivers

Both nodes call external tools. Set them in `.env`, or via each node's path
picker, which auto-detects and pins them:

```env
# GLB → FBX node
BLENDER_EXE=C:\Program Files\Blender Foundation\Blender 4.5\blender.exe
# USD Packager node
USD_PACKAGER_EXE=C:\path\to\usd-packager\dist\usd-packager\usd-packager.exe
```

* **Blender 4.x** installed (auto-detected under `C:\Program Files\Blender Foundation\`).
* **usd-packager** built as its own self-contained exe, bundling its own Python and USD/pxr — see the usd-packager repo.
* Baseline unchanged: **Windows 10/11** with an **NVIDIA GPU on a CUDA 13 driver** (required for Trellis2).
