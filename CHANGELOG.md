# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!--
How we release:
  0. Cadence is weekly. "Unreleased" accumulates for the week and is cut once,
     so an entry here may sit for several days before it ships — write it for
     someone reading it later, not for someone who watched you merge it.
  1. Add changes under "Unreleased" as you merge.
  2. To cut a release, rename "Unreleased" to the new version + date,
     then start a fresh empty "Unreleased" section on top.
  3. Add a section for the same version to RELEASE_NOTES.md (newest first).
     That file is the narrative one — highlights, why it matters, upgrade
     steps — and it is what gets pasted into the GitHub Release. This file
     stays the itemized record. Both live in the same release commit, so
     they cannot drift apart by a version.
  4. Tag that commit: git tag -a vX.Y.Z -m "Release X.Y.Z"
Categories: Added · Changed · Fixed · Removed · Deprecated · Security
-->

## [Unreleased]

### Changed

- **ComfyUI is installed per user now, not into Program Files.** It only looks
  like a program directory: pip installs into `python_embeded`, ComfyUI-Manager
  clones into `custom_nodes`, the ~19 GB of models are downloaded rather than
  shipped, and the server writes its temp folder, database and settings inside
  the same tree. It is a mutable working tree that happens to contain
  executables, and Program Files is exactly where Windows does not let a program
  modify itself — which is why an install there could not create its own `temp/`
  and died before binding a port. It now lives in
  `%LOCALAPPDATA%\AIGenesis\comfyui`, where nothing has to be redirected,
  re-permissioned or patched for it to work.
  Setup's engine step gains `runasoriginaluser`: Setup is elevated, and an
  elevated child expands `%LOCALAPPDATA%` to the *administrator's* profile, so
  without it the 23 GB would land in whichever account ran Setup and every
  artist would download it again on first launch. A deployment running as SYSTEM
  has no user to install for — leave the component out of `/COMPONENTS` there
  and the app fetches the engine on the first real login.
  **Upgrades keep their existing engine.** An install with
  `<app>\comfyui\python_embeded\python.exe` already present goes on using it
  rather than stranding 23 GB and starting the download over; the redirect below
  is what keeps those working. `COMFYUI_INSTALL_DIR` overrides the location for
  a machine whose profile disk cannot hold the models.
- **ComfyUI writes its renders to `Documents\AIGenesis\output`.** The batch
  runner already wrote there — "somewhere the user can find again, and somewhere
  Windows will not delete" — while ComfyUI wrote inside its own installation
  directory, so the app had two answers to "where did my render go" and one of
  them was a folder the user could not reach. `--output-directory` is now always
  passed, whatever the install's permissions, because where finished work goes
  is a product decision and not a file-permissions one.
  `AIGENESIS_OUTPUT_DIR` moves it to a project drive.

### Fixed

- **Four log files were written into Program Files, and none of them existed.**
  `crash.log`, `metrics.jsonl`, `setup.log` and `fal_debug.log` all resolved to
  the folder beside the exe. Every writer catches and ignores the resulting
  `OSError` — correctly, since none of them should be able to take the app down
  — so all four have silently recorded nothing on installed builds while working
  perfectly in a checkout. Two of those are the ones you would reach for first:
  `crash.log` is how a hard native fault gets explained at all, and
  `fal_debug.log` says of itself that it exists for failures "reported by users
  after the fact, with no console to read" — which describes exactly the build
  it could not write in. All four now live in `%LOCALAPPDATA%\AIGenesis`.
- **The ComfyUI-folder picker aimed the node's lookup at a dead directory.**
  Choosing an external ComfyUI set the node's output folder to that tree's own
  `output/`, but the app launches every ComfyUI — external ones included — with
  `--output-directory` pointing at the results folder. The lookup is a shortcut
  that checks disk before fetching a finished file over HTTP, so the only
  symptom was every result quietly taking the slow path.
- **Metrics recorded nothing on every installed build.** `_log_path()` put
  `metrics.jsonl` beside the exe, the app runs unelevated against Program Files,
  the append raised `OSError`, and `_write` swallowed it exactly as designed —
  "never let instrumentation break the pipeline" also meant never letting anyone
  know it had stopped. It writes under `%LOCALAPPDATA%\AIGenesis` now, and
  worked perfectly in a checkout throughout.
- **An installed build could not start ComfyUI at all.** Setup installs to
  `{autopf}\AIGenesis` and the app then runs unelevated, so ComfyUI's folder
  under `C:\Program Files` is read-only to the process that starts it — and
  ComfyUI keeps `temp/`, `output/`, `input/` and `user/` (settings and
  `comfyui.db`) *inside that folder*. SQLAlchemy failed to open the database,
  and then the first thing `main.py` does after that — `makedirs(temp)` — raised
  `PermissionError: [WinError 5]` and took the server down before it bound a
  port. Not an edge case: it is every install, on a machine configured the way
  Windows configures machines.
  Those four directories now move to `%LOCALAPPDATA%\AIGenesis\comfyui\` when
  ComfyUI's own folder cannot be written to, passed on its command line, and the
  database with them — `--user-directory` does not carry it, because `cli_args`
  computes the default db path from its own `__file__` when the module is
  imported. Writability is settled by writing a file rather than by `os.access`,
  which on Windows reports the read-only attribute and answers "yes" for a
  directory whose ACL says no. A source checkout is left alone: nothing moves for
  a developer, and `COMFYUI_STATE_DIR` overrides either way.
  Models and `custom_nodes/` stay in the install on purpose. `--base-directory`
  would have moved all of it in one flag and stranded the ~19 GB that setup
  downloads while it still has administrator rights.
- **Two more things ComfyUI wrote into the install.** Its server log
  (`comfyui.log`) sat next to the install, which cost the CLI its server
  outright — `start_detached` opens that log *before* spawning, so the exception
  replaced the server — and cost the app its ComfyUI log silently, because
  `service_manager` falls back to `DEVNULL` when the file will not open. The log
  of a server that refuses to start is the one worth having. ComfyUI-Manager's
  `config.ini` was likewise written under the install's `user/`, which after the
  change was both unwritable *and* the wrong path — Manager reads it from
  wherever `--user-directory` points, so the offline network mode that saves
  ~2 minutes of registry fetches at every startup would have quietly stopped
  applying. Both now follow the state directory.
- **A ComfyUI too old for a flag no longer fails to start.** The portable is
  fetched from `/releases/latest`, so the version on any given machine is
  whatever shipped the day it was installed. The flags above are read out of that
  install's own `cli_args.py` before being used — reading the file, not paying
  for `--help` and a torch import — because passing one an older build has never
  heard of makes argparse `exit(2)` before the server binds, trading a failure we
  can explain for one we cannot.

### Added

- **usd-packager is a submodule now, and `build.py` builds it.** It used to be a
  frozen bundle sitting untracked in `usd-packager/`, gitignored and copied into
  the distribution if it happened to be there. Nothing built it, nothing checked
  it, and nothing said where it came from: a fresh clone had no bundle, so the
  build printed one line about it and shipped an app whose USD Packager node
  fails at runtime with "usd-packager not found". Which version any given release
  contained was unknowable after the fact.
  It is now `vendor/usd_packager`, and the build freezes it — in its own venv
  under `build/`, because usd-packager bundles the USD (`pxr`) libraries and
  those have no business in the interpreter that builds this app. The bundle
  carries a `.source` file naming the commit and FBX backend it was built from.
  `--usd-packager-ref` picks the branch (default `main`, from `.gitmodules`);
  a branch resolves to its *remote tip*, so a build follows the branch rather
  than a submodule pointer someone forgot to bump. `--usd-packager-bundle` still
  copies a prebuilt folder for anyone who needs the old behaviour.
- **The build makes usd-packager package a real FBX before shipping it.** A
  freeze can succeed and still produce a tool with no working FBX backend:
  usd-packager chooses its backend at runtime, every candidate reports itself
  "unavailable" by swallowing an ImportError, and the last one in the chain is a
  stub that is always available and writes valid, empty USD. So the failure
  exits 0, writes every layer, and looks exactly like a working run — the folder
  is identical, and `--help` passes either way. The build now runs the rooster
  fixture from usd-packager's own repo through the frozen exe with the backend
  pinned, and a tool that cannot read it never reaches the output folder.
  This caught a real one immediately: PyInstaller cannot see the `import numpy`
  inside ufbx's compiled Cython extension, so every SDK-less freeze had a dead
  ufbx backend (fixed in usd-packager's spec).
- **The FBX SDK is found rather than assumed.** With one present — from
  `$FBX_SDK_ROOT`, the usual install paths, or `--usd-packager-sdk-root` — the
  native C++ reader is compiled in and skin weights survive the trip. Without
  one, usd-packager falls back to ufbx: geometry and skeletons, no skin weights,
  so a rigged asset packages unskinned. That is quiet enough to ship by accident,
  so it is warned about during the build, repeated in the summary line beside
  the tool's path, and refused outright by `--require-usd-native` for a release.

- **The build writes a deployable `.env`, and the installer ships it.** `config.py`
  reads `.env` from beside the executable when frozen, so an installed app without
  one has no Asset Library endpoint and no `HF_TOKEN` — and ComfyUI's first-run
  setup then fails on the gated model repos (`TRELLIS.2-4B`, `dinov3-*`) after a
  long download rather than at the start.
  What it must not ship is the developer `.env` sitting in the build folder, which
  holds a fal.ai key, a HuggingFace token, test-account credentials and a personal
  output path. So `build.py` reads it and carries an **allowlist** — `THEATER_URL`,
  `AWS_API_URL`, `HF_TOKEN` — into a separate `.env.deploy`, leaving `FAL_KEY`
  present but blank. An allowlist rather than a denylist, because a denylist ships
  the next key nobody remembered to exclude; the values stay in an untracked file,
  so nothing secret is in the repository while the list of what ships is reviewable
  in one place.
  The separate name matters too: the output folder is also the working build
  someone is testing with, and writing `.env` there would replace the fal key they
  were using. The installer renames it on the way in, with `onlyifdoesntexist` so
  upgrading a machine never overwrites an `.env` an artist has since edited.

- **The installer waits for the ComfyUI engine, and the engine can be cancelled.**
  Two halves of one problem. The installer's ComfyUI step used to be fired and
  forgotten, so Setup announced success while a 23 GB download was still running;
  it now waits. Waiting alone would have hung forever, because `launcher.py` does
  not exit when setup finishes — it *becomes* AIGenesis in the same process, so
  the installer would have been waiting on a process that had quietly turned into
  the application. A new `--setup-only` stops at the end of setup and exits: 0
  complete, 1 failed, 2 cancelled.
  Cancel is the other half, and there was no cancellation anywhere in
  `SetupWorker` to build on. It is checked in the two places the time actually
  goes — every 256 KB of the download chunk loop, and the subprocess poll that
  already wakes once a second, which is what makes Cancel work during a pip
  install that has been silent for minutes; the child is killed rather than
  orphaned. Anywhere coarser and cancelling a 23 GB download would mean waiting
  for it to finish first. Cancelling leaves the application installed and only the
  engine missing, which the next launch offers to fix, so it is a stop rather than
  a failure and says so.
  Closing the window mid-setup counts as a cancel too. It previously exited 0 with
  the download abandoned, and the installer — waiting on exactly that exit — would
  have reported the engine installed.

- **One installer executable**, `AIGenesis-Setup-<version>.exe`, built with Inno
  Setup by `build.py --installer`. A wizard with components — the app, the ComfyUI
  engine (on by default, since it is the engine), and the Blender addon — plus UAC
  elevation in the manifest, a Start Menu entry, an Add/Remove Programs entry and a
  real uninstaller. 842 MB of payload compresses to about 281 MB. ComfyUI is not
  inside it and could not be: ~29 GB against an installer. The component decides
  whether `comfyui-installer.exe` runs at the end, not whether the engine is
  carried.
  It replaces "copy this 30 GB folder off the share, then run a script that copies
  ~840 MB of it again" with one file. And it does not cost the unattended rollout
  the PowerShell script existed for — `/VERYSILENT /COMPONENTS="app,blender"`
  installs with nothing to click and skips the download. The ComfyUI step is a plain
  `[Run]` entry rather than `postinstall` for exactly that reason: Inno skips
  `postinstall` entries under `/VERYSILENT`, so an unattended install that asked for
  the engine would quietly not have got one.
  **The per-user Blender pass is gone.** The addon goes to `{app}lender-scripts`
  and the installer points the machine's `BLENDER_SYSTEM_SCRIPTS` at it, which every
  user's Blender scans — verified against a Blender started with an empty user
  profile, which found the addon, enabled it and registered its panels. A user's own
  copy in their roaming profile still wins, which is the right way round: an artist
  testing a build should not be overridden by a deployment. Because that variable
  holds exactly one path, an existing value that is not ours stops the install with
  an explanation instead of being overwritten.
  `install-aigenesis.ps1` still ships and still works; it is no longer the only way in.

- **A Blender addon**, `blender_addon/aigenesis_bridge.py`: generate with fal.ai or
  ComfyUI, retopologise a selection, package to USD and push to the Asset Library,
  from a panel in the 3D viewport — and, on the Mihira USD Stage build only, the
  same panel in the stage editor, which stock Blender has no editor for. Nothing runs in
  Blender's Python — Trellis2 needs ComfyUI's own interpreter and a CUDA 13 driver
  regardless, and installing Pillow/trimesh/fal into Blender's site-packages would
  break on the next upgrade — so every button shells out to the same stage code the
  app and the batch runner use. Operators are modal, so a two-minute remesh does
  not freeze the window and Esc cancels it. Retopo is invoked with
  `--blender bpy.app.binary_path`: the remesh happens in the Blender you are
  running, not whichever install the app's resolver would have found.
  The build ships the addon in the output root next to the exe, stamped with that
  build's `aigenesis-cli.exe` path, so an operator installs it and it works: the
  path is the only clue that survives Blender's Install from Disk, which copies
  the file into its own addons folder. Where the stamp is absent or stale the
  addon falls back through `$AIGENESIS_CLI`, its own folder — for a distribution
  registered as a Scripts path — and `PATH`, before the source-checkout route.
  The preferences name whichever won, so a stale env var pointing at an old build
  is visible rather than a mystery later. The build also stamps the fal model list
  from the app's own `FAL_MODELS`, parsed rather than imported: the hand-written
  copy the addon shipped with had guessed `fal-ai/meshy/image-to-3d`, which fal
  answers with a 404, so the Meshy entry was dead until the two lists matched.
  Generation is chosen with a radio — fal.ai or ComfyUI — and each backend shows
  only its own settings: the FAL key where it is needed and nowhere else, and the
  workflows found in the build offered as a list rather than a file path to go
  hunting for. Imported objects are named after the image or the object they came
  from, not after whatever the generator called its mesh node ("material").
  Generation works off a **queue of images** drawn in the panel as thumbnails
  with a status each, so what is about to be sent is on screen rather than a
  filename that vanished with the file browser — and because a queue of one and a
  queue of twenty are the same thing to the runner, **batch generation** is the
  same button: pick several images and they run one after another, one subprocess
  at a time (ComfyUI has one GPU and fal charges per call). One failure does not
  end the batch; that image keeps the reason on its thumbnail, and running again
  re-sends only what has not been imported, so two failures out of twenty cost
  two calls rather than twenty. **Progress is drawn in the panel** — the stage's
  log lines, the elapsed time and which image of how many is in flight — as well
  as printed to the console, which on Windows is a window nobody has open: a
  five-minute generation used to look like nothing happening at all. Copy puts
  the whole log on the clipboard for a bug report. Only one stage runs at a time,
  and the buttons say so by greying out.
  The addon also brings **a node graph of its own**, in Blender's node editor: a
  node per stage — image, model, fal, ComfyUI, turnaround split, retopo, GLB→FBX,
  USD packager, library push, import, write — wired image to mesh to package, and
  run downstream from the Image node once per queued image, so a graph and a
  batch are one run. The app's canvas stays the richer editor and the authority;
  what comes over is the half of a node that is stage arguments, since the other
  half is Qt and unimportable here — so the Asset Picker's AWS browser, the
  Viewer (in Blender the scene is the viewer), Houdini retopo and the rig nodes
  have no counterpart. The graph is checked before it runs and its problems are
  named — a required input unconnected, two Image nodes, a cycle, or a wire
  Blender allowed but the pipeline cannot use, such as an image into an FBX
  input — because the alternative is a stage failing minutes later and
  complaining about a file rather than about a wire. Nodes not wired to the Image
  node are reported as skipped rather than quietly dropped, a muted node passes
  its input through, and the node that is running says so on itself while the
  sidebar lists the chain in the order it will run.
- **`aigenesis-cli.exe`** — the stages without a GUI, sharing `_internal/` with the
  other two exes rather than bundling a third copy of Python and Qt. A console app
  because its contract is progress on stderr and a result on stdout.
- **Four new headless stages**, so the CLI covers what the GUI does:
  `comfyui` (submit a workflow, wait, collect the meshes), `retopo` (route the
  algorithm from the mesh, or `--plan` to print the reasoning and run nothing),
  `split` (cut a turnaround sheet), and `library-push`. Every command takes
  `--json`, which is the form a caller that is not a shell should read — a stage
  with several outputs cannot say all of it in one line.
- The ComfyUI submit and the "which output is the mesh" reading now live in
  `services/comfy_graph` and `services/stages/comfyui_run`, with the GUI node
  calling the same functions. Two implementations would drift, and a headless run
  that disagreed with the GUI about either would be worse than none — the same
  reasoning that already put the workflow conversion there.

- **A system requirements sheet, shipped next to the exe.** `SYSTEM_REQUIREMENTS.md`
  answers "will this machine run it" without launching anything, split by what you
  actually use: the app alone needs little, the local ComfyUI path needs a CUDA 13
  driver, ~35 GB of disk and a local (never network) install location. It states
  outright that RAM and VRAM are unmeasured rather than quoting a guess.
- The build copies `README.md`, `SYSTEM_REQUIREMENTS.md` and `RELEASE_NOTES.md`
  into the output root. Not into `_internal/` via the spec's `datas`, where nobody
  would open them, and not part of the source fingerprint, so fixing a typo does
  not force a rebundle.

- **`comfyui-serve`, and a Start ComfyUI button in Blender.** A ComfyUI run only
  ever submits to a URL — nothing in the stage path spawns a server — so on a
  machine where the app had never been launched, every ComfyUI generation from
  Blender failed with nothing listening on 8188, and the addon had no way to fix
  that. It shells out to a new CLI command like every other button. The server is
  started detached and deliberately not tied to the process that started it,
  which is the opposite of what the app does with its own: the whole point is a
  server that outlives the command. Esc stops waiting for it, not the server.
  Stop ComfyUI is offered only for a server the addon started — a pid it
  remembers, rather than whatever holds the port, because killing a ComfyUI
  someone else is using is worse than declining to stop anything. The wait before
  reporting is 180s, from measuring a checkout with a large `custom_nodes` folder
  take over 90 to bind; the 25s default would have said "still starting" every
  time and taught everyone to ignore it.
- **The command that starts ComfyUI now exists once**, in
  `services/comfy_server.py`, with the app's ComfyUI node, the launcher's service
  manager and `comfyui-serve` all calling it. There were two copies and they had
  already drifted: the node's was missing `--disable-metadata` and
  `--preview-method none`, and never applied ComfyUI-Manager's network mode, so a
  server started from the node read metadata off every model file and spent ~2
  minutes on Manager's registry fetches that a launcher-started server skips —
  a difference nobody had chosen. A third hand-written copy for the CLI would
  have been the fal model list again. What is *not* shared is how the output is
  captured and how the process is tied to its parent, because those differ for
  real reasons: the service manager tees to a log file and reaps the server with
  the app, the node keeps a pipe for its log panel, and the CLI leaves it
  running. `launch()` returns a command, a directory and an environment, and the
  caller spawns it.
- **The app's Start button starts the server on the port it then waits for.** It
  passed no `--port`, so it always started on 8188 while `port_in_use()` checked
  the port in the node's URL — a URL on any other port meant starting a server
  and then waiting forever on a port nothing was bound to.

### Fixed

- **A finished batch no longer crashes on its own last line.** `on_batch_finished`
  gathered the results, set the label, and then called the log helper with one
  argument where it takes `(source, text)` — so every completed batch ended in
  `TypeError: log() missing 1 required positional argument: 'text'` on the main
  thread. The work was never lost, since the crash came after the gather and the
  label, but the handler died and the app reported it as a crash at the moment a
  run succeeded. `log()` wraps its body in `except Exception: pass` precisely so
  logging can never break the pipeline; argument binding fails before the body is
  entered, so the one safety net in the design never applied. It was the lone
  outlier in the file — the other four calls all pass a source — which is why it
  survived: nothing else in `batch_queue` was written against the wrong signature.

- **A failed turnaround split no longer costs the item, and no longer hides why.**
  Splitting the same sheet failed and then succeeded on the next attempt, with
  errors that cannot come from this code's logic — `'cell' object is not
  subscriptable`, `'range_iterator' object is not subscriptable`, both a subscript
  landing on an unrelated internal object where the list of cut positions should
  be. The split is retried once, which is what an operator was doing by hand
  anyway, and the first failure is recorded rather than discarded: the traceback
  now reaches the activity log, where previously only the message did, naming
  neither the line nor the object. `summary()` and `widths` moved inside the
  guard too — they index into the cut list, so a bad result raised there was an
  unhandled exception in a worker thread, which reported nothing at all.
  **The cause is not established.** The shape of it — different unrelated types
  in the same slot on different runs — is a use-after-free rather than a logic
  error, and 240 concurrent splits across 30 processes did not reproduce it. The
  one closed-over list being subscripted (`density`, in the gap-width helper) is
  now passed as an argument, which removes the only construct in this file that
  could put a closure cell where a list belongs. A removed suspect, not a proven
  fix; the retry is what makes it survivable meanwhile.
- **Setup installs the Python dev files Triton compiles against.** A fresh
  install could not generate with Trellis2 at all: the first sparse-conv kernel
  makes Triton JIT-build a CUDA shim, that compile includes `Python.h` and links
  `pythonXY.lib`, and the *embeddable* Python the ComfyUI portable is built on
  ships neither — it has no `include/` and no `libs/`. Triton's own
  `find_python()` only warns when the import library is absent, so the link then
  failed on unresolved symbols and surfaced as a C compiler exiting non-zero,
  ~80 seconds into a run, after a ~23 GB download. Setup now fetches the
  version-matched dev files from NuGet (13.7 MB) into `python_embeded/`. It runs
  on every launch rather than only after extraction, since the installs already
  in the field are the ones missing them, and it is never fatal — the fal.ai path
  never triggers a Triton compile. Dev machines hid this: the files had been
  copied in by hand there.
- **The retopo node only offers algorithms this machine can run.** The router
  already refused to *recommend* a backend that cannot start — "the whole point
  is to stop a batch failing identically on every item" — but the combo beside it
  listed all eight regardless, so Houdini was one click away on a machine with no
  hython, and QuadriFlow and Instant Meshes on one where nobody had pointed at
  the binary. Unavailable entries are now disabled and marked `· unavailable`,
  with a tooltip saying to point the panel below at the binary.
  The list is disabled in place, never filtered or reordered: `ROUTER_TO_INDEX`,
  `_page_map`, every saved graph and `ui/pipeline.py:176` all address it by
  position.
  Two things this catches that are worse than a greyed-out row. PyMeshLab is
  `ALGOS[0]` — the default nobody chose — and `available()` deliberately does not
  offer it in a frozen build, because pymeshlab is not bundled and the worker
  imports it in a child process spawned from `sys.executable`: on a packaged
  build that is the app, so picking it relaunches AIGenesis instead of remeshing.
  And the batch runner reads this same combo, so a batch inherited that default
  too. So the untouched default now moves to something runnable — verified as
  AutoRemesher under a simulated frozen build. An *explicit* choice is still
  never overridden; only the default nobody made.
  Availability is re-read when the list is opened, since pointing a panel at a
  binary makes an algorithm runnable a second later, and a refresh that throws
  leaves the combo openable rather than stuck.
- **`--name` reaches the filenames ComfyUI writes.** It used to retitle only the
  copies collected into the output folder, so every mesh the server wrote was
  called whatever the workflow was last saved with — "Robot" in the shipped one.
  A batch produced Robot_00001_, Robot_00002_ and so on: the counter stopped them
  overwriting, nothing made them identifiable, and a run had to be matched to its
  asset by timestamp.
  The name now lands on the string the graph builds its filenames from, found by
  tracing *backwards* from every `filename_prefix` input through the string nodes
  between until reaching one with nothing wired into it. Backwards from the
  consumer rather than "find the PrimitiveString", because a graph can hold
  string nodes with nothing to do with filenames.
  What that trace must not do is flatten the graph: the shipped workflow gives
  each export its own StringConcatenate holding the kind — WhiteMesh, Textured,
  Refined — in an unwired `string_b`, which is a literal by the same test as the
  base name. Writing the asset name over those would collapse three outputs onto
  one. So only sources shared by *every* filename count, which is exactly the
  base and never a suffix; with a single export there is nothing to intersect, so
  a node whose only job is to hold a string is preferred over one that takes
  three. A graph with no filename string to set says so and leaves its own names
  alone.
- **`image23d.json` is no longer offered.** It carried a `PulseMeshAudit` node
  whose native helper crashed with `agnirt failed (rc=3221225477)` —
  `0xC0000005`, an access violation — *after* the three exports had been written,
  which took the run's exit code and the collect step with it while leaving the
  meshes on disk under the workflow's own names. The node is terminal: it has no
  outputs and nothing consumes it, so it was auditing a mesh and then killing the
  job it had just audited. `image23d_fixed.json` has no such node, is what the
  README already calls the default, and is the one that carries the PBR map
  outputs, so the older graph was removed rather than patched. Nothing referenced
  it by name; the file stays in git history if the audit node is ever worth
  reviving.
- **The app would not start: `log_path` was undefined.** Moving the ComfyUI
  launch command into `services/comfy_server.py` removed the local
  `log_path = COMFYUI_DIR / "comfyui.log"` but left the line that reports it, so
  `start_services()` raised `NameError` — on the one code path every launch takes,
  before any window appears. A regression introduced by that refactor and shipped
  in the build made from it. The report now names `comfy_install.log_path`, which
  is where the value moved to. Verified by running `start_services()` with the
  spawn stubbed, so the reporting line actually executes; a scan of every file
  touched by these changes found no other name read but never bound.
- **An image the graph cannot read is converted before it is uploaded.** A
  palette PNG — pngtree exports are one — failed with `Cannot handle this data
  type: (1, 1, 360), |u1` from inside `Trellis2PreProcessImage`. Trellis2's loader
  converts to RGB for its `image` output, but the shipped workflows consume
  `image_with_alpha`, which it passes through `pil2tensor` *unconverted*: for mode
  P that is one channel of palette indices, so the tensor is (1, 360, 360) and
  `Image.fromarray` refuses it. The same input was also losing its transparency,
  which matters more — the alpha was real but palette-encoded, so `'A'` is not in
  `getbands()` and the loader substituted a 64x64 tensor of zeros for the mask
  that Trellis uses to find the subject. Anything that is not RGB or RGBA is now
  converted before upload, to RGBA when there is transparency to keep, and RGB
  and RGBA are passed through byte for byte so a JPEG is never silently
  re-encoded. Covered for P, P-with-transparency, L, LA, CMYK and 1-bit, and an
  unreadable file is passed through for the server to reject with its own message.
- **A single drawing was cut into four fake views.** A sword generated with
  ComfyUI came back as two round balls while fal handled the same file fine.
  `sword.jpg` is 270x405 — one sword, not a turnaround sheet — so the split found
  no column gaps and fell back to four equal strips, 67x405 each, holding 3.6%,
  10.3%, 4.3% and 1.5% of a blade. Those four slivers went to Trellis2 as front,
  back, left and right, which is four mutually contradictory silhouettes of an
  object, and two round balls is a fair reconstruction of them. The fallback now
  checks the shape of the panels it would produce: a panel holds one view of one
  object, so it is never a sliver. Measured across the 20 sheets in
  test_images/prop_turnarounds, the narrowest quarter a real sheet yields is 0.44
  (fire_extinguisher, 1011x573) against the sword's 0.165, and the cut sits at
  0.30. Aspect of the *sheet* is not enough to separate them — that sheet is only
  1.76:1 and three others are squarer — which a first attempt at this got wrong
  and the 20-sheet check caught. All 20 still split exactly as they did before.
- **One image is no longer claimed as several views.** Where a graph has more
  image inputs than there are images, the surplus used to be filled with a copy
  of the first, and those inputs are *named views* — the Trellis2 generator takes
  front/back/left/right — so one image asserted that the object looks identical
  from every direction. It does not, and a diagonal blade is mirrored seen from
  behind. The surplus branches are dropped instead, which the generator supports
  because every view but the front is optional; dropping the link alone is not
  enough, since the preprocessor feeding it has a *required* image input, so the
  branch is muted back to the loader. The walk stops at the first optional input,
  refuses to prune through a node type the server did not describe, and will not
  mute a preprocessor a real view still needs.
- **The Write node wrote a broken USD package.** It copied the master `.usda`
  and nothing else. A master layer references its sublayers and its textures by
  relative path, so what landed in the destination was a file that opens to an
  empty stage — the one failure mode where the output looks like a success. The
  whole package is copied now, named after the master's stem, which is both the
  asset's authoritative name (`package_name()`) and the pairing the library uses
  to pick a package's root layer. Copying a package into itself is refused with
  the reason, and writing to where it already is, is a no-op rather than an
  error.
- **The addon packaged every asset into one directory.** Everything that consumes
  a USD package treats the master layer's *folder* as the package —
  `api.asset_library.zip_package` uploads `master.parent` whole — so a shared
  output folder holding twenty packages was not twenty packages but one
  corrupted one: pushing any of them to the library would have uploaded all
  twenty under a single name, and a batch of twenty images wrote them on top of
  each other on the way in. Each asset now gets a directory of its own, which is
  what the app's batch runner already did (`ctx.out_dir / f"{safe_name}_usd"`,
  with a comment about exactly this) and what the app's node gets for free from
  defaulting to a temp dir per asset. The addon was the one caller writing into a
  folder the operator keeps using, so it is the one that had to make the level
  itself.
- **The app's USD Packager node collides no more either.** Its default is a temp
  directory per asset, so the one-package-per-directory rule held for free — but
  once an operator picked an output folder it passed that folder straight
  through, and packaging a second asset into it put two packages in one
  directory. `ui/pipeline.py` was the only caller that had this right, and its
  reasoning now lives in `usd_packager.package_dir()` where the other two can
  reach it. The batch's paths are unchanged: `usd_safe_name` is idempotent, so
  `package_dir(out, safe_name)` spells exactly what the inline
  `f"{safe_name}_usd"` did.
- **The addon's mirrored copy of that naming agrees to the character.** It cannot
  import the stage, so it carries `usd_safe_name` by hand — and a near-copy is
  how the fal model list and the ComfyUI flags both went wrong. The first attempt
  disagreed on two inputs: `9lives` (a USD identifier cannot begin with a digit,
  so the stage prefixes an underscore) and `x__y` (runs of underscores collapse).
  A drift check runs both implementations over 22 names, accents and all.
- **`usd-package` and `chain` honour `--json`**, which the module docstring has
  claimed of every command for some time. They return the master layer, the asset
  name, and `output_dir` — the directory that *is* the package, so a caller that
  has to move one does not have to infer where it starts.
- **Blender results went to a temp folder nobody could find again.** With no
  Output preference set, every stage the addon ran fell back to
  `tempfile.mkdtemp()`, so a finished batch sat in `%TEMP%\aigenesis_xxxxxxxx`
  under a random name that existed only in that session's log: Storage Sense is
  entitled to delete it, and closing Blender lost the only record of where it
  was. This is the bug 0.3.3 fixed in the app, which the addon then reintroduced
  by writing its own fallback. Results now default to
  `Documents/AIGenesis/output`, the same place `config.default_output_dir()`
  sends the app's — mirrored rather than imported, since nothing here may import
  the app. An explicit Output preference still wins.
- **Where ComfyUI is installed, sayable from Blender.** The CLI had both a
  preference and `$AIGENESIS_CLI`; the ComfyUI install had neither in the addon,
  and `comfyui-serve --root` was never passed, so an install anywhere but the
  usual places was simply unreachable from Blender. There is now a **ComfyUI
  install** preference, `$COMFYUI_CUSTOM_PATH` is honoured, and the panel names
  which of the two won — the same convention the CLI line and the FAL key line
  already follow, for the same reason. Empty leaves the search to the CLI, which
  knows more places to look. A path missing `ComfyUI/main.py` or
  `python_embeded/` is called out in the preferences and beside the Start button
  rather than failing a minute into a start, checked against the same two things
  `comfy_server.install_at` requires. A wrong `--root` also no longer answers
  "Pass --root to name it" to someone who just did.
- **A copied distribution now runs its own exe.** `_SHIPPED_CLI` is an absolute
  path recorded on the machine that built it, and it was consulted *before* the
  exe sitting next to the addon. Copy a dist and the stamp is wrong; copy it onto
  a machine that still has the original and the stamp is worse than wrong, since
  it resolves — so a second dist would silently run the first one's binary while
  its own sat unused beside the addon. The search is nearest-first now: this
  addon's own folder outranks the stamp, because it is the only candidate that
  survives the folder being moved. The stamp stays for Install from Disk, where
  nothing relative can work, and when it points at something absent the message
  says so and names the exe to pick inside the copy.
- **An installer for IT**, `install-aigenesis.ps1`, shipped in the output root
  beside the exe it installs and defaulting `-Source` to its own folder, so a
  technician can run it from the distribution with no arguments. It places the
  package (robocopy, `/XD comfyui` — the difference between a 1 GB copy and a
  35 GB one, and an existing models folder is left untouched), sets
  `AIGENESIS_CLI` machine-wide, and installs the Blender addon into every Blender
  4.2-or-newer configuration the user has, enabled.
  **`AIGENESIS_CLI` is the point of it**, not a convenience: the path build.py
  stamps into the addon is absolute and only correct on the machine that built
  it, so a deployed copy either finds nothing or finds the build it was copied
  from. Demonstrated in a test — the same deployed addon resolves the *original*
  distribution with the variable unset and the deployed one with it set.
  Enabling without a per-user click needed two things that are not obvious, both
  found by trying it: a `register()` function, which Blender 4.5 now requires of
  a startup script, and putting the addons directory on `sys.path` first —
  `addon_utils.modules()` finds an addon by scanning, but `enable()` imports it
  by name, and that directory is not importable that early, so enabling fails
  with "No module named 'aigenesis_bridge'" and returns None *silently*.
  It deliberately does not download ComfyUI, PyTorch or the models: that is
  comfyui-installer.exe's job on first launch, and a second implementation of a
  23 GB download would be a liability. It also refuses a network install
  location, reports the two elevation requirements separately (a writable target
  and a machine variable are not the same problem), gates on the addon's declared
  minimum Blender version, and has `-DryRun`, `-Uninstall`, `-InPlace`,
  `-NoPackage` for the per-user pass, and `-BlenderConfigRoot` for a redirected
  profile.
  Written for **Windows PowerShell 5.1**, which is what `powershell.exe` still is
  on a managed workstation. Three things had to change for that and each was
  caught by parsing the file with 5.1 rather than assumed: `?.`/`??`, `try` used
  as an expression, and `Set-Content -Encoding utf8NoBOM`. The file also carries a
  UTF-8 BOM, because 5.1 reads a `.ps1` as ANSI without one and the box-drawing
  characters in it then tokenise into a parse error.
- **A CLI older than the button says so.** Every button shells out to whichever
  `aigenesis-cli` was resolved, and a build made before a command existed answers
  with argparse's own error: `argument stage: invalid choice: 'comfyui-serve'
  (choose from ...)`. Accurate and useless — it reads as a broken addon rather
  than an exe older than the feature, which is the one mismatch the addon cannot
  prevent, since the .py is installed into Blender by hand and the exe is not.
  The note now names the missing command, the CLI in play and where that CLI was
  found, and says to rebuild or point the preference at a build that has it.
  Deliberately not "set Repo": `_command()` only falls through to a checkout when
  no exe resolves at all, and a shipped addon carries a stamped path, so that
  advice would fail on exactly the machine most likely to need it.
- **A stage failure in Blender reported the wrong half of the message.** The CLI
  prints `error: <message>` on stderr for an expected failure, and a message can
  run to several lines; the addon reported the newest stderr line, which is the
  *last* of them. A ComfyUI run against a server nobody had started said
  `comfyui failed — Start it first, or pass --url for a server elsewhere` and
  dropped the line before it, which was the one naming what was unreachable and
  at which URL — so the failure read as a broken addon rather than a server that
  was not running. Everything from the marker to the end of the output is
  reported now.
- **A ComfyUI run says the server is not there before it costs anything.**
  Nothing in the addon can start ComfyUI — the app's ComfyUI node has a Start
  button and the launcher's service manager starts it too, but the addon only
  ever submits to a URL, so running this on a machine where the app was never
  launched failed every time. The panel shows "ComfyUI not running" and greys
  out Generate, and the check also runs before the file browser opens, since
  failing after twenty images are chosen wastes the choosing. A TCP connect
  rather than a request, cached like the other scans: it answers "is the port
  bound", which is all that is needed to tell an operator to go and start it,
  and a bound port that is still loading weights is the stage's business.
- **The ComfyUI workflow could not be selected in Blender.** Two defects in one
  `EnumProperty` items callback, both confirmed against the old code. A dynamic
  enum stores the item's *number*, not its identifier, and Blender assigns those
  by position when the items are 3-tuples — so the list changing under the
  selection moved it to a different workflow: with `alpha`, `beta`, `gamma`
  found and `gamma` picked, a fourth file sorting first left the property
  reading `beta`. Numbers are now handed out once per path and never reused,
  with `Custom...` pinned to 0 so an unset enum lands there rather than on
  whichever workflow was found first. And Blender calls an items callback with
  `context` of `None` — documented, and it happens before the panel has drawn —
  which made `prefs(context)` raise `AttributeError`; an exception out of an
  items callback is not reported to the user, it is an empty menu. The callback
  falls back to `bpy.context`, and to the last known good list if the
  preferences are momentarily unregistered, as they are mid-reload.
  The callback also no longer refills one list in place. Blender keeps no
  reference to the strings it returns, so freeing the previous ones while the
  menu may still point at them is a hazard — not the diagnosis here, but not
  worth keeping either: a new list is published only when the contents differ,
  and the lists it replaces are held.
- **The sidebar stuttered while it was open.** Every redraw — many a second —
  re-globbed two workflow folders, re-read a `.env` and walked the whole of
  `PATH` inside `shutil.which`, three times over, because the panel calls
  `find_cli` three times and `which` was evaluated eagerly while building the
  candidate list even when the preference had already answered. On a machine
  with a network share on `PATH` that is a visible pause, and a pause during a
  click is a click that misses. The scans are held for two seconds — long
  enough to cost nothing per redraw, short enough that installing a build is
  noticed while the panel is still open — and the `PATH` walk happens last and
  only if it is reached.
- **`--help` could not print itself.** The CLI's help text and progress lines are
  full of `→` and `…`, and a console on cp1252 — what a double-clicked exe or a
  service account gets on Windows — raises `UnicodeEncodeError` on the first one:
  argparse died in `charmap_encode` on the arrow in "GLB → FBX → USD package", so
  the exe could not describe itself. Both streams are reconfigured to UTF-8 with
  `errors="replace"` before anything can print — at import time in `cli.py` for
  the frozen build, and inside `main()` for `python -m services.stages`, which is
  the route the addon takes from a source checkout. In `main()` rather than at
  module scope so that importing the module does not reconfigure a caller's
  streams. The frozen build also names itself `aigenesis-cli` in its usage text
  instead of telling the reader to run `python -m services.stages`, which is
  advice they cannot follow — there is no python on that machine.
- **Blender was missing from the README's dependency table**, though GLB → FBX has
  always needed it and 0.3.3 added two retopo backends that do too. It was
  mentioned only in passing in the node reference.

## [0.3.3] — 2026-08-17

The window reshaped around the work rather than around the graph. The batch
queue is what you land on, with the nodes and the activity log as tabs beneath
it; a Write node owns the single question of where output goes, which every
mesh-producing node used to answer for itself; and a results window gathers
every mesh a batch produced instead of showing whichever one you last clicked.
Underneath: retopo picks its own algorithm and says why, ComfyUI names the
models a workflow needs before the run starts, and the fal fixes from the
0.3.3-beta builds ship with it.

### Added

- **The batch queue is the main view.** It used to be a mode you toggled into,
  which replaced the canvas — reasonable when the graph was the app and a batch
  was an occasional errand, backwards once the queue was where the work
  happened. The nodes and the activity log are tabs along the bottom, so the
  graph is a click away rather than a mode away, and the log stays visible in
  both.
- **Tab adds a node under the cursor, and wires it to what is selected.** The
  node lands where you asked for it instead of the middle of the view, and its
  ports are connected to the selected node's when the names say they belong
  together. Compatibility is inferred from port names (`model_url` → `mesh_in`,
  `mesh_out` → `glb_in`, `fbx_out` → `fbx_in`), read off the wiring the built-in
  workflows already do, so an auto-connection produces the graph a person would
  have drawn. An unrecognised name connects to nothing, deliberately: a missing
  edge is visible on the canvas immediately, while a wrong one feeds a stage the
  wrong file and surfaces minutes later as a stage error.
- **A Write node owns the destination.** Writing was spread across the graph —
  every mesh-producing node carried its own ⬇ Save bar, so "where do my files
  go" had as many answers as the chain had stages, and a batch had a separate
  global destination button that none of those bars knew about. One node holds
  it now, the way a Write node does in a compositor: a folder, a format, and
  that is the destination for both the button and a batch run. It takes anything
  — an FBX from the converter, a BVH from the rig nodes — and offers a copy when
  the file is not something trimesh can load as geometry.
- **A results window that gathers every mesh a batch produced.** Looking at
  results used to mean having wired a 3D Viewer into the graph, and it showed one
  mesh: whichever you last clicked. A batch of fifty produces fifty meshes, and
  the question afterwards is how they all came out. Meshes are gathered from the
  destination folder rather than pushed in by the runner, so an earlier batch
  that wrote to the same place is there too. One row per asset, not per file —
  the Trellis workflow alone exports WhiteMesh, Refined and Textured, and listing
  each buried the asset under four rows differing only by filename; the variants
  are a combo above the view. Browse folder… points it anywhere, and Send to File
  node hands the selected mesh back to the graph, which otherwise meant
  remembering a filename and hunting it down in a file dialog.
- **Mesh stats under the view and over the model** — triangles, vertices,
  meshes, materials, textures, draw calls and file size. Read from the glTF JSON
  chunk, not the geometry: a GLB is a header, a JSON chunk and a binary chunk, so
  a 60 MB mesh costs a few hundred kilobytes read rather than sixty megabytes
  decoded, and nothing loads trimesh to count vertices it has to decode first.
  Draco-compressed meshes still report honest counts, since the extension
  replaces buffer data and leaves the accessors alone. The numbers are burned
  into the page as well as shown in the panel, so they survive a fullscreen, a
  screenshot for review, or the HTML being saved and sent on.
- **A note when a mesh's long axis is Z.** glTF is Y-up by spec, and a Z-up
  export imports lying on its side everywhere downstream. Flagged only when Z is
  more than 1.5× both other axes, which keeps cubes, planes and anything roughly
  square out of it. The note travels with the picture rather than sitting only in
  the Qt panel.
- **Retopo picks its own algorithm, and says why.** Six algorithms behind a
  dropdown is six ways to be wrong for anyone who has not read each remesher's
  failure modes — and those modes are already written down in this codebase:
  AutoRemesher and the geogram paths abort on non-manifold input, field-guided
  remeshers need a closed surface, QuadriFlow rounds creases unless told not to,
  pymeshlab must never be recommended in a frozen build, and field remeshing a
  million faces takes minutes when decimating first does not. The router
  transcribes those rules against measured features of the mesh, and returns the
  choice, its target face count, the reason, and every alternative it passed over
  with the reason for passing. Features are measured on a welded mesh: a textured
  GLB stores a separate vertex per UV seam, so the raw mesh reads as riddled with
  holes and every textured asset would look broken.
- **Blender as a retopo backend**, in two modes: QuadriFlow for field-guided
  quads with `use_preserve_sharp` for mechanical creases, and voxel remesh as the
  fallback for meshes the field-guided remeshers refuse — it does not care
  whether the input is open, non-manifold or self-intersecting. The only backend
  needing no per-machine binary hunt: Blender is already a dependency of GLB →
  FBX and is resolved the same way, so pointing that node at a build makes retopo
  work too. Run in a subprocess rather than through bpy, so a crash in a remesher
  does not take the process holding the queue.
- **ComfyUI names the models a workflow needs and the server lacks**, before the
  run rather than as a failure partway through it. Availability is asked of the
  server via `/object_info` — for a model input, the combo's choices *are* the
  files that server can see — which answers correctly for a remote ComfyUI, a
  `COMFYUI_CUSTOM_PATH` install, `extra_model_paths.yaml` and any custom node,
  none of which a local directory scan gets right. The scan is the fallback for
  when the server is down. The workflow parser behind it is now shared with the
  submitter, so the preflight cannot disagree with what actually runs — a
  preflight that clears a graph which then fails is worse than none.
- **A properties column that stacks what you opened.** Selecting a node puts its
  controls in the right panel as a card, and cards accumulate rather than
  replacing each other, so a queue item and two nodes can be open together and ✕
  closes one at a time.
- **A queued turnaround sheet is split on arrival**, so a four-view strip becomes
  four items in the queue rather than one item the pipeline has to handle.
- **Save Format lives on the Model Selector**, built from what the selected
  model can actually give you. Meshy offers glb, fbx, obj, usdz and stl;
  everything else offers glb and obj, which is what the local converter can
  write. It replaces the fixed GLB/OBJ menu on the 3D Generator, which offered
  the same two formats whatever was wired to it.
- **Meshy's own exports are saved, not re-derived.** One Meshy job returns the
  mesh in six formats and `extract_url()` took the GLB and dropped the rest on
  the floor, so asking for OBJ ran the GLB back through trimesh — which
  flattens the scene to a single mesh and loses the materials. The other URLs
  are kept on `Generation.alt_urls`, and a format the model exported itself is
  downloaded instead of converted. The button says which you are getting.
- In batch, the chosen format is written next to the GLB as
  `<Item_Name>.<fmt>` when the model exported it, rather than instead of it.
- **Setup refuses to install ComfyUI onto a network drive.** A frozen build
  installs ComfyUI next to its own exe, so running the app from a share
  silently targets the share — ~15 GB of 7z extraction over SMB, measured at
  ~59 minutes against `\\nas01\devs`, with nothing to tell you it had gone
  wrong. `is_network_path()` detects a mapped drive or a UNC path and setup
  stops with what to do instead. Using an ComfyUI that already lives on a share
  is still allowed; only creating one there is refused.

### Fixed

- **A third hard crash with no traceback: thumbnails.** A `QPixmap` is a paint
  device tied to the platform's graphics system, and building one on a worker
  thread faults the process intermittently. The loaders emit a `QImage` now and
  the conversion happens in the slot, on the GUI side.
- **A startup crash while thumbnails were still loading.** Twelve simultaneous
  HTTPS handshakes for 48px icons was wasteful and, it turned out, dangerous:
  the crash handler runs `faulthandler` with `all_threads=True`, so any
  unhandled SEH code — including the benign `RPC_E_SERVERCALL_RETRYLATER` that
  Windows COM raises during startup — walks every live thread, and walking a
  dozen mid-handshake SSL threads faulted the process before the window
  appeared. At most three fetches run at once, and they start after the window
  is up.
- **"Where are the results" has an answer before the first batch.** The runner
  fell back to `tempfile.mkdtemp()` for any chain naming no folder of its own —
  the fal ones — so a finished batch sat in `%TEMP%\batch_xxxxxxxx` under a
  random name that existed only in memory: Storage Sense is entitled to delete
  it, and closing the app lost the only record of where it was. Output now
  defaults to `Documents\AIGenesis\output`, the results button opens it whether
  or not a run has created it, and the path survives a restart. The results
  window no longer opens on "No destination set" on a fresh install, which read
  as a misconfiguration when the folder was simply empty.
- **Reading the run folder no longer raises.** It lives on the runner — resolved
  at Start, and able to differ from the configured destination — but was being
  read off the panel, which was an `AttributeError` on every path that wanted to
  look at results.
- **A tidy turnaround sheet is no longer treated as a failed split.** Whether the
  cuts came from real gutters was inferred by comparing them against even
  quarters, so four panels laid out at exactly one quarter each — anything
  composed by a tool rather than drawn by hand — had real gutters *and* matched
  the fallback exactly. The finder knows which branch it took and says so.
- **Auto-wiring runs backwards only from source nodes**, so dropping a node next
  to a selection cannot reverse an existing chain.
- **Results labels survive a short destination path**, and the mesh gets the
  window rather than sharing it evenly with the file list.
- **Two hard crashes that left no Python traceback.** A node that held its
  worker in `self._worker` dropped the last reference the moment a second run
  reassigned it, and Python collecting a live `QThread` is not an exception but
  a qFatal — `QThread: Destroyed while thread is still running`, which Windows
  reports as `0xc0000409`. `done`/`failed` are emitted from inside `run()`, so
  releasing on those was too early. `keep_until_finished()` holds every worker
  until `finished()` and then `wait()`s. Applied in the 3D Generator, ComfyUI,
  Asset Library Push and Viewer nodes; observed for real after a Meshy
  generation completed successfully.
- **The viewer downloaded the same mesh twice, and crashed doing it.** A
  generate node announces its result twice — once on `model_ready`, once on the
  `model_url` port — so a viewer wired to both started two downloads of one
  URL. The wasted fetch was the harmless half; the crash was the second
  `_Downloader` overwriting the first while it was still running. In-flight
  URLs are no longer re-fetched.
- **Retopo accepts a mesh straight from the 3D Generator.** `mesh_in` carries a
  fal CDN URL and trimesh will not open one — it answers `unable to load URL
  with allow_remote=False`, which reads like a broken install rather than
  "download it first". New `fetch.ensure_local()` fetches a remote mesh before
  conversion and deletes it afterwards; both Retopo and Houdini Retopo use it.
  The failure message no longer blames a missing trimesh either, which was
  wrong in every case where trimesh was in fact installed.
- **Hunyuan3D v3 generates.** It calls its input `input_image_url`, not
  `image_url`, and rejected every request with a 422. The rejection names the
  field it wanted, so the request is retried with that name rather than the app
  carrying a table of per-model quirks that goes stale. The image is already
  uploaded by then and a 422 costs no compute, so the retry is nearly free.
- **One flaky moment no longer costs a batch item.** Image uploads retry three
  times with 2s and 5s backoff. Only genuine network faults qualify — timeouts,
  resets, handshake failures, 408/425/429/5xx. Anything fal decided (401, 403,
  422) is final and is not resent. Prompted by a `ConnectTimeout` against hosts
  that answered in ~300ms either side of it.

### Changed

- **Every node that finishes a mesh shows it.** Three did — the rig and motion
  nodes — and each answered by scanning the scene for a Viewer node itself, so a
  manual retopo produced a GLB that nothing displayed and a hand-dropped File
  node behaved differently from one a workflow put there. The window takes the
  call now, for every node whose output can actually be drawn; GLB → FBX and the
  USD packager are deliberately absent, since offering a preview that renders
  nothing is worse than offering none.
- **One 3D view, lent out.** There is exactly one `QWebEngineView` in the app
  because each is a Chromium render process, and it used to live in the results
  window — so looking at a mesh meant opening a second window. It is docked in
  the Write node's properties card and moves to the results window when that
  opens, still showing what it was showing.
- **Item details are a card in the properties column, not a page that hides the
  nodes.** The column was a two-page stack, which made the queue item and any
  open node mutually exclusive: while a node was open, clicking a card updated a
  page nobody could see, and the item's details appeared only after closing every
  node.
- **An item's card carries its name and status in its bar**, so the queue reads
  at a glance without opening anything.
- Workflow presets no longer end in "→ View": the view is not a node in the
  chain any more.
- **The graph always carries GLB.** Nothing downstream can read anything else:
  the viewer is glTF-only, GLB→FBX drives Blender's glTF importer specifically,
  and retopo and UniRig both assume it. The format choice governs the Download
  button and the batch output, never `model_url`.
- Model Selector settings that fal has never heard of travel under a `_client`
  key in the same JSON, lifted back out before the request is submitted. A
  setting left at the top level would be sent to the model as an argument, and
  fal answers an undeclared argument with a 422.

### Removed

- **Every node's ⬇ Save bar.** Seven nodes carried their own copy of the same
  download widget; the file travels a port to the Write node instead, which is
  the one place that decides where anything is written.
- **The node sidebar.** It cost 180px of window for a list read once and then
  ignored, and with the graph demoted to a bottom tab there was no room to spare.
  Tab reaches any node in two keystrokes — "usd", "fbx" — where the sidebar
  needed a scroll.
- **The 3D Viewer node**, and the preview area inside the batch inspector. Both
  were ways of getting a mesh on screen that required wiring or a mode; the view
  now lives in the properties column and the results window.
- **Rodin's Format parameter.** It was the one setting that could put a non-GLB
  mesh on the graph, where the viewer renders nothing and the FBX converter
  fails inside Blender. Unset, fal defaults to glb; the other formats are on
  the Save Format menu and produced by conversion.

## [0.3.2] — 2026-08-12

Batch mode, corrected against a day of running it. The bundled workflows could
not load their model at all — the manifest never carried the repo they ask for,
and offline mode turned that from a silent self-download into a hard failure.
Alongside it: a batch now runs what is wired up rather than what was wired up at
Start, there is a way to cancel, and every artefact an item produces lands in
one folder instead of three.

### Added

- **Cancel.** The batch toolbar had Pause and Start but no way to stop a job in
  flight, and `stop()` was dead code nothing called. Cancel stops the queue,
  POSTs `/interrupt` to ComfyUI — the prompt it already accepted keeps using the
  GPU otherwise — and marks in-flight items cancelled so cards do not sit on
  "running". Off the GUI thread, so an unreachable server does not freeze the
  click. It interrupts ComfyUI only: an item already in Blender or usd-packager
  finishes its current subprocess.

### Changed

- **A batch runs what is wired up now.** The plan was read once at Start and
  reused for every item, so deleting a stage mid-queue changed nothing and the
  removed node kept running. It is re-read per item — never mid-item, which is
  what the original snapshot protected — and says so when it differs:
  `Pipeline changed — now: ComfyUI → GLB→FBX`.
- **One folder per item.** Stages scattered their output: ComfyUI to its own
  configured directory, retopo workers to temp dirs, the packager to a
  subfolder, fal's PBR maps left as CDN links that expire. Everything a stage
  produces is now collected into `<out>/<Item_Name>/`, including fal's maps,
  which are fetched and named after the map rather than a CDN hash. Copies
  rather than moves — a stage may still hold the file open — and URLs from
  hosted generators pass through untouched.
- **The viewer shows the textured mesh, not the white one.** Preview picked the
  *most processed* mesh, which in a chain ending in retopo is geometry only —
  so a textured result sat one entry earlier while the preview looked like
  generation had lost its textures.
- **ComfyUI outputs are collected in any format the export node emits.**
  `Trellis2ExportMesh`'s `file_format` is a dropdown (glb, obj, ply, stl, 3mf,
  dae) whose output is called `glb_path` whatever is chosen, but the gather
  filtered on `.glb` — so a workflow set to obj ran to completion and then
  failed with "no GLB found in outputs".
- **Download offers the result's own format.** Saving in the format you already
  have is a copy, not a conversion, so a usdz or fbx mesh from fal — and a ply
  or stl from a ComfyUI workflow — can be saved as-is. The listed formats
  (GLB, OBJ) are the conversions trimesh can actually perform; USDZ is no longer
  offered as a conversion anywhere, since trimesh has no usdz exporter and the
  option could only ever fail.
- The model report no longer overstates itself: it counts optional models
  separately from required ones, says how many files were checksum-verified
  rather than implying all were, and a rerun with nothing to fetch says
  "nothing required was missing" instead of "all 0 required model(s) present".
- Snapshot repos are listed with `?blobs=true`, so a 15 GB download is announced
  as 15 GB rather than 0.9 GB — the estimate previously counted only the entries
  whose size the manifest happened to know.

### Fixed

- **The bundled workflows can actually load their model.** Both `image23d.json`
  and `image23d_fixed.json` drive `Trellis2LoadModel` with
  `modelname=microsoft/TRELLIS.2-4B`, which the node resolves to
  `models/<repo_id>` and, finding nothing there, tries to `snapshot_download`
  itself. `COMFYUI_NETWORK_MODE` defaults to `offline`, which sets
  `HF_HUB_OFFLINE=1` for the ComfyUI process precisely to stop nodes fetching at
  runtime — so every batch item failed with a `LocalEntryNotFoundError` about
  "outgoing traffic has been disabled", which reads like a network fault and is
  not one. The manifest now installs that repo (15.1 GB) at the path the node
  looks in. Total download goes from ~9 GB to ~23 GB; the README's size figures
  are corrected throughout, including a measured ~8 GB for an install before
  models.

### Removed

- **The three GGUF Q8_0 model entries** (~4 GB). They are a smaller alternative
  to five of the checkpoints inside that repo, but no GGUF node appears in
  either bundled workflow, so nothing loaded them — every install was fetching
  4 GB it would never read, and after the snapshot was added it would have been
  fetching both forms of the same weights. `ComfyUI-Trellis2-GGUF` and
  `ComfyUI-GGUF` remain installed, so a graph that wants them can still be
  built; its models then have to be added back to the manifest. Net effect with
  the snapshot: ~9 GB before, ~19 GB now, rather than ~23 GB.
- `COMFYUI_NETWORK_MODE` is documented in `.env.example`, with the failure it
  produces when a node needs a model the manifest does not carry. It was the
  default behaviour of the app and appeared in no documentation.

## [0.3.1] — 2026-08-12

A first-run and reliability release. 0.3.0 shipped batch mode; using it exposed
that the installer was the slowest, least legible part of the product and that
two of its model sources had quietly died. Setup now downloads in parallel, says
which phase it is in, verifies what it fetched, and reports what it could not
get instead of finishing quietly with gaps. The window also stays responsive
while ComfyUI loads, and the batch view slots do what they always claimed to.

### Added

- **Asset Library push uploads straight to object storage** when the server
  offers it: `POST /assets/upload-url` for a presigned PUT, the archive sent to
  storage as raw bytes, then `POST /assets/ingest-uploaded` to register it. The
  package no longer travels through the API, which is bounded by the proxy's
  4 GB body limit and holds an API worker open for however long the uploader's
  link takes.
  - Falls back automatically: a `404` on the presign means an older server or
    one whose storage backend cannot presign, and the existing multipart POST
    runs instead. `ingest_package()`'s signature is unchanged, so the push node
    and the packager's publish checkbox are untouched.
  - The PUT deliberately carries **no** `Authorization` header — the URL is
    already signed, and the Cognito token has no business reaching the storage
    provider.
  - Progress reporting covers the upload as before, and the server deletes a
    package it refuses, so a rejected push leaves nothing in the bucket.

### Changed

- **Model downloads run concurrently** — 4 at a time by default, overridable
  with `AIGENESIS_DL_JOBS` (1–8; `1` restores the old serial behaviour). The
  first-run install pulls ~9GB of independent files from one host, and a single
  stream leaves most of a studio connection idle: the limit is per-connection
  throughput, not bandwidth. HuggingFace snapshot repos are now listed up front
  and their files join the same work queue, instead of being fetched one at a
  time inside the loop.
- **First-run setup says which phase it is in.** Progress is aggregate — files
  completed and bytes downloaded across the whole set — because with N files in
  flight "42% of shape_dec.safetensors" describes nothing a person can act on.
  Extraction reports a real percentage (7-Zip `-bsp1`, streamed) instead of
  sitting on an indeterminate bar for minutes, which was indistinguishable from
  a hang: the two slowest steps of an install looked identical while running.

### Fixed

- **First-run setup no longer dies installing ComfyUI.** Moving the extracted
  portable into place raised `PermissionError: [WinError 5]` on
  `.git/objects/pack/pack-….idx` and left the install half-finished. Git marks
  pack files read-only, and on Windows unlinking a read-only file is refused —
  so `shutil.move`'s copy-then-`rmtree` fallback died partway through deleting
  its own source. Three separate cleanups had the same flaw, including one
  using `ignore_errors=True`, which hid it and left a half-deleted tree for the
  next run to trip over. All now go through `_rmtree_force`, which clears the
  read-only bit; the move itself prefers `os.replace`, a rename that copies
  nothing, so the failing path is not even reached. Reproduced and fixed with a
  test that builds a tree of read-only pack files.
- **A node whose dependencies failed to install is repaired on the next run.**
  Requirements were installed once, at clone time, and "installed" was inferred
  from the folder existing — so any pip failure was *permanent*: every later run
  saw the folder, called the node done, and moved on. A `.requirements_installed`
  marker now distinguishes installed from merely cloned, and a repair pass picks
  up anything without one. Found by a cold install where nine nodes ended up
  present but unusable, with no way to fix them short of deleting folders.
- **An unreadable pip cache no longer breaks a node.** pip aborts the whole
  requirements file when it cannot read a wheel it built earlier
  (`[Errno 13] Permission denied: …\pip\cache\wheels\…\iopath-….whl`), even
  though the package itself is available. That failure is now recognised and
  retried once with `--no-cache-dir`. It cost nine nodes their dependencies in
  a single run. `_run_logged` also attaches the child's last output lines to the
  error it raises — callers previously got a bare "exit status 1" and could not
  tell a missing package from an unusable cache.
- **`comfy-dynamic-widgets` is skipped rather than relaxed.** It is not on PyPI
  at all (404), so dropping its version pin — which is what the relax list does
  — could never help; pip failed the whole requirements file and took the node's
  installable dependencies with it.
- **The torch probe says why it failed, and a failure is not cached.** It logged
  `bad torch version ''` and silently skipped every bundled wheel. The probe
  spawns a *different* interpreter from a frozen app, so it now passes `-E -s`
  to ignore whatever `PYTHONHOME`/`PYTHONPATH` our own bootloader leaves in the
  environment, reports the interpreter's actual stderr when it fails, and no
  longer memoises an empty result — one transient failure used to poison every
  later lookup in the run.
- The extraction estimate said `~10 GB`; the portable unpacks to **~4 GB**,
  measured. Overstating it made a normal extraction look stalled.
- **RMBG-2.0 is marked optional**, and an optional model that cannot be fetched
  is reported as `· optional, not installed` rather than counted among the
  missing. It is the weights for the `comfyui-rmbg` node pack, and neither
  bundled workflow contains a single node from it — so an install without it is
  complete, not broken, and saying otherwise trains people to ignore the line
  that does matter. It is also gated, so without the licence accepted every
  install would have reported a failure for something nothing uses.
- **Model downloads are checked against a sha256 in the manifest.** Eight of the
  nine entries now carry the digest HuggingFace publishes for the blob, and the
  hash is computed from the same chunks on the way past — no second pass over a
  1.4GB file — and compared *before* the `.part` file is renamed, so a file that
  fails never appears at its final path and cannot be taken for a good one on
  the next run. This exists because three models now come from a third-party
  re-upload: matching size and filename are not evidence that the bytes are the
  ones that were reviewed.
  - A mismatch is reported as `CORRUPT`, separately from network failures, and
    says that re-downloading will not help — the source is what changed. A
    retry loop over a substituted file just fetches it again.
  - The snapshot repo (dinov3) has no per-file digests in the manifest and is
    still fetched unverified; a completed file says `(sha256 ok)` only when it
    was actually checked, so the two are never confused.
- **Two model sources in `models_manifest.json` were dead.** Neither was a
  permissions problem, so no token could have fixed either:
  - `visualbruno/TRELLIS.2-4B-GGUF` has been **deleted** (404 from the API; the
    owner's other repos are still there). It supplied the shape, texture and
    refiner GGUFs — three of the nine models. Repointed to
    `Aero-Ex/Trellis2-GGUF`, which carries all three at identical paths and
    sizes matching the manifest to the megabyte, verified by ranged request to
    return real files (`GGUF` magic, 1360 MB each). It is a third-party
    re-upload, which is worth knowing: the manifest records no checksums, so
    nothing would detect a substituted file.
  - The Stage-1 decoder was requested from `microsoft/TRELLIS.2-4B`, which does
    not contain it — a 404 on the file, not the repo. It lives in
    `microsoft/TRELLIS-image-large` (Microsoft's own, 140.75 MB, matching the
    manifest's 140 MB), so that one is fixed from an official source rather
    than a mirror.

  All nine entries were then re-checked end to end: eight resolve, and
  `briaai/RMBG-2.0` is the only one left, pending its licence being accepted.
- **An unavailable model is skipped, and the run says what it got.** A repo
  whose first file is refused is now abandoned as a unit rather than asked once
  per file — six 403s say nothing the first did not, and a snapshot repo can be
  hundreds of files. Setup then continues to the next model instead of leaving a
  gap mid-run, and closes with a per-model report:

      ── models ─────────────────────────────────────────
        ✓ microsoft/TRELLIS.2-4B  (2 file(s))
        ✗ facebook/dinov3-…  — denied (this token has no access to it), 0/6 file(s)
      ───────────────────────────────────────────────────
      8 model(s) ready, 1 missing.

  Per model, not per file, because that is the unit anyone acts on: "6 files
  failed" does not say which model is missing or whether it matters. The summary
  is explicit that the app still starts and that a workflow needing the missing
  model is what will fail, so an incomplete install is not mistaken for a
  complete one — and relaunching fetches only the gaps.
- **A gated HuggingFace repo now says so before it fails.** Metadata stays
  public on a gated repo — only the file bodies are refused — so setup listed
  every file, took a 403 on each, and "finished" with the model missing. It now
  reads the `gated` field while listing and says which kind it is, because only
  one of the two can be solved with a token: `gated=auto` (briaai/RMBG-2.0)
  needs the licence accepted once by the token's owner, while `gated=manual`
  (facebook/dinov3-*) needs the owner to approve the request by hand, and until
  then every file is a 403 whatever token is sent. A refused file is now logged
  as `DENIED … (HTTP 403)` naming which of the two applies, not as a bare error
  among the download failures.
- `HF_TOKEN` is documented in `.env.example`, which never mentioned it at all,
  along with which repos actually need it. `THEATER_URL` is gone from there too
  — it was removed from the app in 0.3.0 but left in the example.
- The HuggingFace token is exported as `HUGGING_FACE_HUB_TOKEN` as well.
  ComfyUI's embedded Python pins its own `huggingface_hub`, and the two names
  are read by different versions, so custom nodes that download at runtime no
  longer depend on which one that interpreter happens to honour.
- **The window stays responsive while ComfyUI loads.** The ComfyUI node's
  readiness probe called `urlopen` **on the GUI thread** every 3 seconds, and a
  loading server is the worst case for it: the port is open, so the connection
  is accepted, and then nothing answers until the weights are in — so the call
  sat for its full 2s timeout. Measured 2031ms held per tick, every 3000ms:
  the window was frozen roughly two-thirds of the cold start, which is the drag
  lag. The poll now runs in a `_ReachThread` and the result is applied on the
  GUI thread; one poll is in flight at a time, and its reference is released on
  `finished()` rather than on delivery, since dropping the last reference to a
  live QThread is a `qFatal` and not an exception. `pause_probe()` still stops
  it — it was the existing workaround, but only the batch queue ever called it,
  so a manual run got no benefit from it at all.
- **Start and Generate no longer stall on the network either.** Both asked "is a
  server already there?" over HTTP on the GUI thread — up to 2s on Start, 3s on
  Generate, on every click. Neither needed the answer they were paying for: the
  real question is whether a *second instance would collide*, and that is
  answered by whether the port is bound. Both now call `port_in_use()`, which
  binds instead of connecting and returns in under a millisecond in every state
  — a closed loopback port does not refuse on Windows, it burns the whole
  timeout (405ms measured at a 400ms cap), and an open-but-loading one burns
  its timeout too. A non-local URL returns None: nothing here can start it.
  - Generate now always lets the worker wait for readiness. That poll already
    existed, already runs off the GUI thread, and returns on its first try when
    the server is up — so the check it replaced bought a single log line.
  - Start no longer reports "Connected ✓" from a bound port alone, which was
    never proof the server answers. It says "connecting…" and the off-thread
    probe enables Generate once the server actually responds.
- **Splitting a turnaround in batch mode now fills the four view slots.** They
  were left empty, so an operator faced four blank dropdowns and had to build
  the mapping from scratch — and *Apply this order to all pending* stayed
  disabled, because it has nothing to copy until a view is assigned.
  `ViewSlots.set_panels()` has always taken an `assign_default` flag documented
  as "a freshly split sheet arrives already mapped"; nothing ever passed it.
  The panels are now assigned on the item itself in the splitter's own order
  (front, back, left, right), so the slots arrive filled and correcting a wrong
  guess is one dropdown.
- **Turnaround detection no longer discards real gutters.** A gap was located on
  the smoothed density signal and then *measured* there too, but smoothing
  erodes every quiet run by up to `win` pixels on each side — so on a 1140px
  sheet nothing narrower than ~90px of gutter could pass a 45px minimum, and a
  genuine 60px gutter measured 35 and was thrown away. Every such sheet fell
  back to four equal strips. Width is now measured on the raw density around
  the located centre, so the smoothed signal finds the gap and the unsmoothed
  one says how wide it is.
- **The ComfyUI node splits the same panels the operator was shown.** It cut
  blind equal quarters (`w // 4`) while the batch queue and the Turnaround Split
  node used content detection, so for any sheet with unequal panels it generated
  from different images than the ones on screen — invisibly, since both produce
  four strips. It now calls the same `turnaround.column_cuts()`, logs what it
  found, and says so when a sheet yields other than four panels. Equal quarters
  remain the fallback when no gaps are found or Pillow is missing.
- The batch inspector shows **how the sheet was read** — panel count, whether
  the cuts were content-detected or fell back to even quarters, and the widths.
  A fallback is called out in warning colour, because that is the one case where
  reassigning the panels cannot help: the panels themselves are wrong.
- A failed model download no longer leaves a `.part` file behind to be mistaken
  for a finished one, and one failure no longer stops the rest — the summary
  says how many failed and that relaunching retries only those.

## [0.3.0] — 2026-08-11

The release that makes batch mode the point of the app. A queue no longer runs
the generator and stops: it reads the graph off the canvas and runs the whole
chain — generate → retopo → GLB→FBX → USD package → publish — for every item,
sourced from a folder or straight from the AWS asset DB, with per-item control
over which panel of a turnaround is which view. The app is also renamed
**AIGenesis**, its styling moves from a hand-written stylesheet to design tokens
in one module, and it finally records *why* it dies when Qt aborts it.

### Added

- **Batch Mode runs the whole pipeline, not just one node.** It used to run the
  ComfyUI node and stop, so a graph continuing into Retopo → GLB→FBX → USD
  Packager produced a mesh and nothing else. New `ui/pipeline.py` reads the
  canvas as a list of steps and runs them per item:
  - `plan(scene)` finds the generator (ComfyUI **or** fal Generate — whichever
    the selected workflow placed) and walks downstream along the wires,
    snapshotting each node's settings into a plain-data `Step`.
  - `run_item(steps, image, …)` runs those steps in order on one worker thread,
    threading each output into the next and fetching when a stage hands back a
    URL instead of a file.
  - Because the plan is a snapshot, **a workflow you have modified works**: batch
    follows whatever is wired up, and N items never fight over one node's state.
  - Cards now report the stage they are in ("USD package…"), the queue's strip
    shows the whole chain, and every intermediate artefact is kept in the item's
    output list rather than discarded.
- Batch pre-flight validation: a missing ComfyUI workflow JSON, an unwired fal
  Model Selector, or an unset blender / usd-packager / hython path is reported
  once before starting instead of failing every item identically.
- **AWS assets can be queued in bulk** — a `+ AWS assets` button in the batch
  toolbar opens a multi-select list (project + asset-type pickers, name/code
  filter, ctrl/shift selection, Select all) and adds one item per asset. Assets
  with no turnaround or concept image are listed but not selectable, since they
  would only produce failed items. Sign-in happens in the dialog, on the GUI
  thread, where a prompt can still be answered.
  - Each item's input is the asset's **turnaround URL** — never its concept art.
    `api.aws_api` fills `thumbnail_path` from `conceptArts`, and a concept
    painting is not four views of the asset, so an asset with no turnaround is
    listed but cannot be queued rather than silently generating the wrong thing.
  - **Assets with several turnarounds** are handled explicitly: turnarounds whose
    filenames name views (`…_front`, `…_back`, …) collapse into one item with four
    poses; otherwise the locked turnaround wins, and a checkbox queues *every*
    take as its own item (`<asset>`, `<asset>_2`, …). The queue's summary says how
    many items were grouped and how many used the locked take of several.
  - The URL goes in as-is: both generators accept one (ComfyUI downloads it, fal
    forwards or uploads it), so nothing large is downloaded when queueing. Only
    the small thumbnail is fetched, off the GUI thread, so a project's worth of
    assets appears immediately.
- **Per-item view assignment, fed by the turnaround split.** Selecting a queue
  card gives four slots — **front · right · back · left** — in the inspector.
  *Split turnaround into panels* runs the same content-density detection the
  Turnaround Split node uses (now extracted to `services/stages/turnaround.py`,
  which the node imports rather than duplicating), and each slot then picks which
  panel it takes. The splitter's own assumption — panels are front, back, left,
  right — is applied up front, so a correctly-ordered sheet needs no clicks and a
  sheet ordered front · left · back · right is one dropdown away from correct.
  *Browse…* remains in each dropdown for an image that is not one of the panels.
  - **Apply this order to all pending** copies the mapping, not the files: every
    other pending item is split in its own right and its panels assigned by
    position, so fifty identically-laid-out sheets are one decision.
  - Offered for pending and failed items (a failed one is worth fixing before
    requeueing), never for one mid-run. Assigning views repoints the card's
    thumbnail at the front view so the grid shows what will be generated from;
    clearing every slot restores the image the item was queued with.
  - The card carries **F R B L** badges — filled per assigned view — so a grid of
    fifty shows at a glance which items are fully described.
- **Four poses per batch item.** Files named `<asset>_front` / `_back` / `_left` /
  `_right` (also `-` or space separated; `rear`, and `f`/`b`/`l`/`r` accepted) are
  grouped into a single queue item named after the shared stem, and go to the
  ComfyUI node as pre-split views. A partial set is allowed and says which views
  will reuse the front image.
- **Batch mode can publish to the Asset Library.** `Asset Library Push` is now a
  pipeline stage (`services/stages/asset_library.py`), so a queue can run all the
  way from image to published asset: ComfyUI → Retopo → GLB→FBX → USD → Publish.
  Each item publishes under its own title (the package name, i.e. the item name),
  so a batch of fifty does not collapse into one library entry.
- **One sign-in, asked before the job starts.** `ui/auth_gate.py` is the single
  session check shared by the AWS asset picker, the manual push node and the batch
  runner — the same Cognito session backs all of them. A batch whose pipeline
  includes publishing resolves the session once, up front, and refuses to start if
  it cannot; nothing below the GUI thread ever prompts. Cognito's silent refresh
  means one sign-in carries a long run. The queue's strip shows who results will
  be published as (or "not signed in") while there is still time to fix it.
- Batch mode names the stages it will **skip**: nodes on the canvas that a
  deleted or missing wire has cut off from the generator can never receive input,
  so they never run — previously in silence, now called out in the queue's strip
  and note ("skipping GLB→FBX, USD package — not wired to the generator").
- An **Input** selector on the ComfyUI node: *Turnaround sheet (4 strips)* or
  *Single pose (front only)*. Batch mode reads it, which is the only way to tell
  a queue of one-image-per-item what those images contain.

- `services/stages/` — pipeline stages as importable functions that take plain
  values, return plain values, report progress through a `log(line)` callback and
  raise `StageError`; no Qt import anywhere in the package. First two stages
  extracted: **GLB → FBX**, **USD Packager**, **fal.ai Generate** and **Fetch**.
  This is the groundwork batch mode needs to run anything other than the ComfyUI
  stage.
- A **fetch** stage — the glue between generation and processing. Generation
  stages hand back hosted URLs while every processing stage reads a local file;
  `fetch.run()` downloads (streamed, with progress, extension inferred or given)
  and passes a local path or `file://` URL straight through, so it is safe to
  call on whatever you have. `glb-to-fbx` and `chain` now accept a URL because
  they fetch first.
- `python -m services.stages` — headless CLI for those stages (`fal-generate`,
  `fetch`, `glb-to-fbx`, `usd-package`, and `chain`). Progress on stderr, result
  path on stdout, so `$(...)` captures just the path.
- The fal stage is now instrumented: it records a `fal.generate` metrics span
  with the model id, which nothing measured before.
- **A design-token theme.** `ui/theme.py` is the single source of truth for
  colour, spacing, radius and type — Material Design's system (role-named
  surfaces, tonal elevation, state layers, an 8px grid, the M3 shape and type
  scales) in neutral graphite, at desktop density rather than Material's touch
  sizing: 24px controls, 30px for primary actions. Pure Python with no Qt
  import, because the same tokens are needed by the stylesheet Qt applies once
  *and* by the code that sets colours at runtime (status text, the canvas
  painter, the node chrome) — a `.qss` file plus a parallel set of hex literals
  in code is exactly the split that drifts.
- `tools/obs_record.py` — drives OBS recording over obs-websocket v5 for
  capturing demo videos, taking the password from the OBS plugin config or
  `$OBS_WS_PASSWORD`.
- **Save log** in the activity panel writes the lines currently shown to a text
  file.

### Changed

- The app is now called **AIGenesis** everywhere it shows its own name: main
  window title, header brand, first-run installer, desktop shortcut, activity
  log exports, and the Qt application name. Name and version live in the new
  `app_version.py` — a release bumps one constant.
- The app version is displayed in the UI: as a chip beside the header brand, in
  the window title, and under the installer's title. (The tech line the chip
  replaced — "fal.ai · ComfyUI-style · PySide6" — is now its tooltip.)
- Build artifacts renamed to match: `Asset3DGenerator.exe` → `AIGenesis.exe`,
  `asset3d.spec` → `aigenesis.spec`, and the default build output is now
  `../AIGenesis-dist`. The spec, `build.py` and `bundle.py` all take the name
  from `app_version.APP_NAME` rather than repeating the literal.

  **Upgrading:** the exe is a new filename, so existing desktop shortcuts and
  any scripts calling `Asset3DGenerator.exe` need repointing, and an existing
  `../Asset3DGenerator-dist` output folder is no longer the default target —
  pass `--output` or rebuild into the new one.
- `Glb2FbxWorker` and `UsdPackagerWorker` are now thin QThread adapters that call
  the stage functions and re-emit their result as signals; the Blender script,
  the subprocess plumbing and the tool-discovery logic moved into the stage
  modules. Node behaviour, signals and constructor signatures are unchanged.
- Tool discovery is no longer duplicated in the widgets: the nodes call
  `resolve_blender()` / `resolve_tool()`, the same resolvers the headless path
  uses, so a `BLENDER_EXE` / `USD_PACKAGER_EXE` override behaves identically in
  both.
- `metrics` echoes its one-line summary to stderr instead of stdout, so a
  headless stage run can print its result path to stdout unpolluted.
- The Viewer's download thread and the Generate node's `_save_mesh` both go
  through the fetch stage now instead of carrying their own `urlopen` — one
  implementation, and they gain streaming plus progress logging.
- The **ComfyUI workflow** (workflow 2 in the header picker) now continues past
  retopo into **GLB → FBX → USD Packager**, with the Viewer hanging off the retopo
  output so the mesh is still previewed while the package carries on downstream.
- Styling is applied from `theme.stylesheet()` at startup instead of reading
  `styles/dark.qss` off disk. The file itself stays, regenerated from the tokens
  by `python -m ui.theme`, because the first-run installer (`launcher.py`) and
  the frozen bundle still load it — emptying it would leave those callers with
  Fusion's default light palette.
- The activity log paints on a 120ms timer, in batches of at most 400 lines,
  rather than appending each line as it arrives. A ComfyUI started without
  `TQDM_DISABLE` sends ~1000 progress lines for a single asset, and one widget
  append plus two scrollbar queries per line on the GUI thread is how a chatty
  job turned into an unresponsive window. Intake stays O(1); the view catches up
  in batches.

### Fixed

- **Previewing a batch result no longer shows an empty viewer.** Now that the
  pipeline runs to the end of the graph, an item's headline result is a USD
  package, and `<model-viewer>` renders glTF/GLB only — so "Show in viewer"
  handed it a `.usda` and silently displayed nothing. The queue now previews the
  most processed *mesh* the item passed through (retopo output over the raw
  generated mesh) and says which artefact is the final one; when there is no
  previewable mesh at all it explains that instead of loading nothing.
- The 3D Viewer node itself reports what it was given when the format is not
  glTF/GLB, rather than going blank — which is what happened when the USD
  Packager's output was wired straight into it.
- **An asset name with a space no longer fails the item.** USD prim paths must
  match `[A-Za-z_][A-Za-z0-9_]*`, so packaging "Maya Arora" made the tool emit
  `Ill-formed SdfPath </Maya Arora> at character 6 (' ')` and exit non-zero,
  failing the whole pipeline item. `usd_packager.usd_safe_name()` now normalises
  the asset name (folding accents, so "Sürya" becomes Surya rather than S_rya) and
  logs the substitution; the per-item `_fbx` / `_usd` folders use the same
  spelling, so the package, its layers and its directories agree. The Asset
  Library title keeps the human name.
- **A single-pose image is no longer sliced into quarters.** The worker split
  every non-pre-split input into 4 vertical strips unconditionally, so a batch
  (which only ever passed one image per item) sent the leftmost 25% of a lone
  pose as "front" and three more slivers as the other views. With *Single pose*
  selected the image is used whole as the front view; other configured view nodes
  reuse it, and a view whose node id is 0 is skipped as before.
- Streamed subprocess output no longer dies on a stray byte. `text=True` alone
  decodes with the locale encoding under strict errors, so a single
  cp1252-unmapped byte (0x81/0x8d/0x8f/0x90/0x9d) from Blender or usd-packager
  raised `UnicodeDecodeError` and failed the stage for an unrelated reason.
  Stage subprocesses now decode as utf-8 with `errors="replace"` — which is also
  what those tools emit, so `usd-packager … Done —` no longer arrives as
  `Done â€”`.
- **A Qt fatal now leaves a reason behind.** `faulthandler` never saw a
  `qFatal()`: on MSVC `abort()` becomes `__fastfail(FAST_FAIL_FATAL_APP_EXIT)`,
  a non-continuable fail-fast that bypasses the SEH handler faulthandler
  installs, so the process vanished leaving only a WER entry naming exception
  `0xc0000409` in `Qt6Core.dll` — which names no cause. Qt writes the reason
  ("QThread: Destroyed while thread is still running", "Cannot send events to
  objects owned by a different thread", …) through its message handler
  immediately before aborting, so `crashlog.install_qt_handler()` mirrors that
  into `crash.log`. Installed before `QApplication`, since a fatal during
  startup aborts just as silently.
- **The app no longer faults on the way out.** CPython's final garbage
  collection is not suppressed by `gc.disable()` and faulted in this PySide6
  build every time — an access violation inside "Garbage-collecting" with no
  Python frame, landing *after* all work was complete, costing nothing but the
  exit status, which is enough to break any wrapper that checks it. The app now
  leaves via `os._exit()` once `app.exec()` returns; safe because
  `stop_services()` runs on `aboutToQuit` and the project registers no `atexit`
  handlers. The fault-handler file is flushed first, which `os._exit` does not.
- **The batch runner no longer takes the process down when a job ends.** An
  item's worker reference was dropped while its thread was still inside `run()`,
  and the dict is that thread's only owner — Qt answers a destroyed-but-running
  QThread with `qFatal`. References are now released on `QThread::finished`,
  which only fires after `run()` has returned, followed by `wait()`.
- **An unedited `FAL_KEY` reads as unset instead of failing at fal.** `.env`
  ships `FAL_KEY=<fal.ai key>`, which is non-empty, so it sailed past the
  "no key" check and surfaced as a `401` from `rest.fal.ai`'s CDN token
  endpoint — a failure that reads like a dead account rather than a key nobody
  filled in. `resolve_key()` now strips surrounding quotes and rejects
  placeholders, and a 401 during upload says fal rejected the key. The Generate
  node's key field also pre-fills from the resolved key: batch snapshots that
  field when it starts, so an empty box meant a manual run worked while every
  batch item failed on the environment fallback.

### Removed

- **The Theater API is gone**: `api/theater.py` (the client), the **Theater Push**
  node, the Asset Picker's *Theater* source, and `THEATER_URL` from config and
  `.env`. The Asset Picker now defaults to **AWS** and offers AWS or Local;
  publishing goes through **Asset Library Push**. `api/aws_db.py` no longer
  describes its shape by reference to Theater.
- `api/fal_worker.py` — its response-shape handling and the fal call moved to
  `services/stages/fal_generate.py`, and the QThread that wrapped them now lives
  in `ui/nodes/generate_node.py` beside its node, like every other stage's
  worker. `FalWorker`'s name, signals and constructor are unchanged; `api/` is
  now Qt-free, so anything in it can be imported headlessly.

## [0.2.0] — 2026-08-03

Closes the last manual step in the pipeline: a finished USD package now reaches
the asset library from inside the graph, and the FBX handed to the packager is
finally correct about its own orientation. Also adds AutoRemesher as a retopo
backend, exposes the ComfyUI PBR texture maps as node outputs, and makes the
canvas stop repainting the whole viewport while a job runs.

### Added

- **Asset Library Push node** — publishes a USD package to the Mihira Asset
  Library over `POST /assets/ingest`, with a new `api/asset_library.py` client
  handling auth and the upload. Wire it downstream of the USD Packager node and
  the asset appears in the library catalog; previously the package had to be
  uploaded by hand through the web form.
- `ASSET_LIBRARY_URL` in `.env` / `config.py`, defaulting to
  `http://localhost:8080/api` — the local docker stack, whose nginx proxies
  `/api` to the FastAPI backend. Point it at the deployed host in production.
- **AutoRemesher as a Retopo backend**, alongside QuadriFlow, Instant Meshes and
  Houdini (hython). The exe is discovered from `_internal/autoremesher/` in a
  frozen build, `vendor/autoremesher/` in a dev tree, or `AUTOREMESHER_EXE`; it's
  a user-supplied third-party binary (github.com/huxingyi/autoremesher), so it is
  gitignored and `asset3d.spec` bundles it only when present. Meshes are welded
  by position before remeshing — Trellis GLBs split vertices at UV seams, so
  every seam reads as a boundary edge and native remeshers carve holes along it;
  welding restores the near-watertight topology they expect. The AutoRemesher
  path itself passes the mesh through unwelded, which is what it needs.
- **Base-color and metallic-roughness texture outputs on the ComfyUI node**
  (`done_basecolor` / `done_mr`), populated when the workflow saves those maps —
  `workflows/image23d_fixed.json` now does. Only `SaveImage` nodes present in the
  visual graph are inspected, so muted ones are skipped, and a missing map is
  non-fatal (the colour is still baked into the GLB).

### Fixed

- **The canvas no longer repaints the entire viewport during a job.**
  `BoundingRect` viewport updates union every pending region — an animating busy
  bar in one node plus a node being dragged became one near-full-viewport
  rectangle, redrawing the whole dot grid every frame. Switched to
  `SmartViewportUpdate`, cached the dot grid to a pixmap so it isn't
  re-rasterised per repaint, and widened `Node.boundingRect()` to fully enclose
  the drop shadow it paints, which was leaving shadow trails when dragged.
- **The ComfyUI log pane no longer degrades over a long job.** ComfyUI streams
  thousands of stdout lines; an unbounded document made every append and its
  in-scene repaint progressively slower, lagging canvas drag and pan. The
  document is now capped to a rolling window.
- **`build.py --freeze` no longer ships stale bundled data.** The incremental
  build fingerprint covered only source `.py` and spec files, so editing a
  workflow, style, or manifest left the cache valid and the skip silently shipped
  the previous copy. Bundled data files are now part of the fingerprint.
- **GLB → FBX no longer loses the axis conversion.** Blender imports glTF
  (Y-up) into its own Z-up world and, by default, records that conversion as an
  *object transform*. `usd-packager` reads control points and legitimately
  ignores object transforms, so the rotation vanished and every Trellis asset
  landed on its side while still carrying honest-looking `upAxis = "Y"`
  metadata. `bake_space_transform=True` writes the convention into the vertices
  instead. Verified by reading raw mesh-local extents: Z-tall before, Y-tall
  after.

  Worth being precise about *where* this is fixed: the export decides whether
  the axis convention lives in the vertices or in a transform the packager
  ignores. It is not a post-process rotation — adding one of those downstream
  would corrupt genuinely Z-up assets and hide authoring errors. Trellis itself
  already emits Y-up; nothing in the ComfyUI workflow needed changing.
- **Texture maps survive the FBX hop.** glTF packs metallic and roughness into a
  single image and FBX has no slot for the pair, so one PNG is now written per
  material role as `mat_<Slot>.png`, which is what the packager's texture
  discovery classifies on. Export uses `path_mode='RELATIVE'` because `COPY`
  without a saved `.blend` resolves against the process CWD and dies on
  `PermissionError`.

### Known limitations

- **Metallic-roughness still does not reach the USD package.** FBX materials are
  Phong/Lambert and have no slot for glTF's packed MR image, so only base colour
  arrives. Routing the ComfyUI node's existing `base_color` /
  `metallic_roughness` outputs around FBX entirely is the real fix.
- Texture discovery depends on filename keywords, which is why the export names
  maps `mat_<Slot>.png` rather than reading the FBX material channels.
- Requires **usd-packager ≥ 1.1.0**: earlier builds assume `up_axis = "Y"` when
  the `ufbx` reader is used and will mislabel a Z-up FBX rather than rejecting
  it.

## [0.1.0] — 2026-07-10

First tracked release. Completes the **ComfyUI/Trellis → USD** asset pipeline
end-to-end and ships standalone app + installer builds.

### Added

- **GLB → FBX node** — bridges Trellis GLB output to the FBX our USD pipeline
  consumes. Runs **headless Blender** in an isolated subprocess (glTF import →
  FBX export, textures embedded, factory-clean scene so no default cube/light
  leaks). Blender is required because trimesh can read GLB but cannot *write*
  FBX. The `blender.exe` path auto-detects and is persisted to `.env` as
  `BLENDER_EXE`.
- **USD Packager node** — wraps the standalone `usd-packager.exe` as an isolated
  subprocess. Takes an FBX plus **name / variant / version / --flat** options,
  writes a layered USD package, and emits the master `<name>.usda` downstream.
- With both nodes you can now go **image → GLB → FBX → structured USD asset
  package** inside a single graph.
- Separate **app and installer executables** in the frozen build.

### Changed

- AWS backend integration updated to handle the **beta API** gateway.
- ComfyUI node/environment handling improvements.

### Fixed

- Frozen-build crashes and ComfyUI environment issues in packaged builds.

### Install requirements / drivers

Both new nodes call external tools. Set them in `.env` (or via each node's path
picker, which auto-detects and pins them):

```env
# GLB → FBX node
BLENDER_EXE=C:\Program Files\Blender Foundation\Blender 4.5\blender.exe
# USD Packager node
USD_PACKAGER_EXE=C:\path\to\usd-packager\dist\usd-packager\usd-packager.exe
```

- **Blender 4.x** installed (auto-detected under `C:\Program Files\Blender Foundation\`).
- **usd-packager** built as its own self-contained exe (bundles its own Python +
  USD/pxr — see the usd-packager repo).
- Baseline unchanged: **Windows 10/11** + **NVIDIA GPU with a CUDA 13 driver**
  (required for Trellis2).

[Unreleased]: https://github.com/mihira-studios/AIGenesis/compare/v0.3.3...HEAD
[0.3.3]: https://github.com/mihira-studios/AIGenesis/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/mihira-studios/AIGenesis/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/mihira-studios/AIGenesis/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/mihira-studios/AIGenesis/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/mihira-studios/AIGenesis/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/mihira-studios/AIGenesis/releases/tag/v0.1.0
