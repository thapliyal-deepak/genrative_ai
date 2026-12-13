"""The job store and the service, against a temporary database.

Run with:  python -m services.jobs.tests.test_jobs

Not pytest, because nothing else in this repo is: there is no suite to join and
adding a runner to the frozen build's dependency list to test three files is a
poor trade. Every check prints what it checked, so a failure names itself.

No network and no GPU — the one kind exercised end to end writes a file the
test made, so this passes on a machine with neither.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import io
import tempfile
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from services.jobs import (CANCELLED, DONE, FAILED, QUEUED, RUNNING,
                           JobRunner, JobStore)
from services.jobs import runner as runner_mod


def check(label: str, got, want) -> None:
    status = "ok  " if got == want else "FAIL"
    print(f"  [{status}] {label}: {got!r}")
    if got != want:
        raise AssertionError(f"{label}: expected {want!r}, got {got!r}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="jobs_test_"))
    try:
        store = JobStore(tmp / "jobs.db")

        print("store")
        job = store.create("fetch", {"url": "file:///nowhere"}, {"model": "none"})
        check("created queued", job.state, QUEUED)
        check("round-trips", store.get(job.id).params["url"], "file:///nowhere")
        check("provenance kept", store.get(job.id).provenance["model"], "none")
        store.update(job.id, state=RUNNING, stage="fetching")
        check("update", store.get(job.id).stage, "fetching")
        store.append_log(job.id, "one")
        store.append_log(job.id, "two")
        check("logs", [l for _, l in store.logs(job.id)], ["one", "two"])
        check("logs after", [l for _, l in store.logs(job.id, after=1)], ["two"])
        check("missing job", store.get("nope"), None)

        print("restart")
        check("reaps running", store.reap_running(), 1)
        check("reason", store.get(job.id).reason_code, "service_restarted")
        check("terminal", store.get(job.id).state, FAILED)

        print("query")
        store.create("comfyui", {"image": "hero.png"})
        check("by kind", len(store.list(kind="comfyui")), 1)
        check("by state", len(store.list(state=FAILED)), 1)
        check("search params", len(store.list(q="hero")), 1)
        check("search miss", len(store.list(q="zzz")), 0)

        print("runner: a handler that succeeds")
        made = tmp / "made.txt"

        def _ok(params, ctx):
            ctx.log("working")
            made.write_text("hi", encoding="utf-8")
            return [str(made)]

        runner_mod.HANDLERS["_test_ok"] = _ok
        runner_mod.REQUIRES["_test_ok"] = ""
        run = JobRunner(store)
        run.start()
        j2 = store.create("_test_ok", {})
        run.submit(j2.id)
        done = _wait(store, j2.id)
        check("succeeds", done.state, DONE)
        check("collects outputs", [Path(p).name for p in done.outputs], ["made.txt"])
        check("times it", "_test_ok" in done.timings, True)
        check("logged", [l for _, l in store.logs(j2.id)], ["working"])

        print("runner: a handler that raises")
        def _boom(params, ctx):
            raise RuntimeError("no good")
        runner_mod.HANDLERS["_test_boom"] = _boom
        runner_mod.REQUIRES["_test_boom"] = ""
        j3 = store.create("_test_boom", {})
        run.submit(j3.id)
        failed = _wait(store, j3.id)
        check("fails", failed.state, FAILED)
        check("keeps the reason", failed.reason_code, "unhandled")
        check("keeps the message", "no good" in failed.message, True)

        print("runner: cancel unwinds at the next log line")
        def _slow(params, ctx):
            for _ in range(400):
                ctx.log("tick")            # raises Cancelled once cancel is set
                time.sleep(0.02)
            return []
        runner_mod.HANDLERS["_test_slow"] = _slow
        runner_mod.REQUIRES["_test_slow"] = ""
        j4 = store.create("_test_slow", {})
        run.submit(j4.id)
        for _ in range(80):
            if store.get(j4.id).state == RUNNING:
                break
            time.sleep(0.05)
        check("running", store.get(j4.id).state, RUNNING)
        run.cancel(j4.id)
        check("cancelled", _wait(store, j4.id).state, CANCELLED)

        print("runner: an unknown kind fails rather than hangs")
        j5 = store.create("_test_nothing_registered", {})
        run.submit(j5.id)
        check("unknown kind", _wait(store, j5.id).reason_code, "unknown_kind")

        print("runner: outputs are paths, never the keys of a dict")
        # comfyui returns Result.meshes as {kind: path}; iterating it yields the
        # kinds. That put the bare string "textured" into a real job's outputs,
        # where it survived every check because a list of strings looks right.
        def _dictish(params, ctx):
            a, b = tmp / "a.glb", tmp / "b.glb"
            for f in (a, b): f.write_text("x", encoding="utf-8")
            meshes = {"textured": str(a), "white": str(b)}
            return [p for p in meshes.values()]
        runner_mod.HANDLERS["_test_dict"] = _dictish
        runner_mod.REQUIRES["_test_dict"] = ""
        j6 = store.create("_test_dict", {})
        run.submit(j6.id)
        outs = _wait(store, j6.id).outputs
        check("every output is a real file", all(Path(o).is_file() for o in outs), True)

        print("housekeeping")
        store.update(j2.id, finished_at=time.time() - 40 * 86400)
        check("prunes the old", store.prune(days=30), 1)
        check("keeps the rest", store.get(j3.id) is not None, True)
        check("prunes its logs", store.logs(j2.id), [])

        print("service")
        from fastapi.testclient import TestClient
        from services.web.app import create_app
        client = TestClient(create_app(store, run))
        check("health", client.get("/v1/health").json()["status"], "ok")
        check("rejects unknown kind",
              client.post("/v1/jobs", json={"kind": "nope"}).status_code, 400)
        check("404s a missing job", client.get("/v1/jobs/nope").status_code, 404)
        check("serves the tray", client.get("/ui/").status_code, 200)
        check("capabilities lists kinds",
              len(client.get("/v1/capabilities").json()["kinds"]) > 0, True)
        posted = client.post("/v1/jobs", json={"kind": "_test_ok"}).json()
        check("accepts a job", posted["state"], QUEUED)
        _wait(store, posted["job"])
        check("artifact 404s past the end",
              client.get(f"/v1/jobs/{posted['job']}/artifacts/9").status_code, 404)
        check("refuses to cancel a finished job",
              client.post(f"/v1/jobs/{posted['job']}/cancel").json()["cancelled"], False)

        print("service: regenerate and discard")
        from services.jobs.store import job_out_dir
        made2 = store.create("_test_ok", {"image": "somewhere/source.png"})
        run.submit(made2.id)
        _wait(store, made2.id)
        again = client.post(f"/v1/jobs/{made2.id}/retry").json()
        check("retry makes a new job", again["job"] != made2.id, True)
        check("retry remembers the original",
              store.get(again["job"]).provenance.get("retry_of"), made2.id)
        check("retry keeps the settings",
              store.get(again["job"]).params["image"], "somewhere/source.png")
        _wait(store, again["job"])

        busy = store.create("_test_ok", {})
        store.update(busy.id, state=RUNNING)
        check("will not discard a running job",
              client.request("DELETE", f"/v1/jobs/{busy.id}").status_code, 409)
        check("will not retry a running job",
              client.post(f"/v1/jobs/{busy.id}/retry").status_code, 409)

        folder = job_out_dir(made2.id)
        client.request("DELETE", f"/v1/jobs/{made2.id}")
        check("discard removes the record", store.get(made2.id), None)
        check("discard removes the logs", store.logs(made2.id), [])
        check("discard removes the folder", folder.exists(), False)
        check("discard leaves other runs", store.get(again["job"]) is not None, True)
        check("discarding twice is a 404",
              client.request("DELETE", f"/v1/jobs/{made2.id}").status_code, 404)

        print("keep: packaging a run onto the share")
        # Blender and usd-packager are stood in for — this checks the part that
        # is ours: the archive, the key, and the link back to the source run.
        # The key shape matters beyond this repo. asset_library stores exactly
        # `assets/<uuid>/package<ext>` as an asset's storage_pointer, so a key
        # that drifts is a package its API will not find when that API lands.
        import re
        import uuid as _uuid

        import services.stages.glb_to_fbx as _g2f
        import services.stages.usd_packager as _usdp
        share = tmp / "share"
        os.environ["ASSET_NAS_ROOT"] = str(share)
        _g2f_run, _usdp_run, _pre = _g2f.run, _usdp.run, runner_mod._preflight

        def _fake_fbx(glb, **kw):
            out = Path(kw["out_dir"]) / "hero.fbx"
            out.write_text("fbx", encoding="utf-8")
            return str(out)

        def _fake_pkg(fbx, **kw):
            d = Path(kw["output_dir"]) / "hero_usd"
            (d / "textures").mkdir(parents=True, exist_ok=True)
            (d / "hero.usda").write_text("#usda 1.0", encoding="utf-8")
            (d / "textures" / "base.png").write_text("png", encoding="utf-8")
            return type("Pkg", (), {"master": str(d / "hero.usda")})()

        _g2f.run, _usdp.run, runner_mod._preflight = (
            _fake_fbx, _fake_pkg, lambda: None)
        try:
            src = store.create("_test_ok", {"name": "hero"})
            store.update(src.id, state=DONE,
                         outputs=[str(_write_glb(job_out_dir(src.id)))])
            kept = client.post(f"/v1/jobs/{src.id}/keep", json={}).json()
            done_keep = _wait(store, kept["job"])
            check("the keep run finishes", done_keep.state, DONE)

            key = (done_keep.provenance or {}).get("nas_key", "")
            check("the key is asset_library's own shape",
                  bool(re.fullmatch(r"assets/[0-9a-f-]{36}/package\.zip", key)), True)
            check("uuid, not something guessable",
                  str(_uuid.UUID(key.split("/")[1])), key.split("/")[1])
            check("the package landed on the share",
                  (share / key).is_file(), True)

            with zipfile.ZipFile(share / key) as z:
                names = sorted(z.namelist())
            check("the archive holds the package, not the folder above it",
                  names, ["hero.usda", "textures/base.png"])

            check("the source run points at it",
                  (store.get(src.id).provenance or {}).get("nas_key"), key)
            check("publishing twice is refused",
                  client.post(f"/v1/jobs/{src.id}/keep", json={}).json()["already"],
                  True)
            check("only a finished run can be published",
                  client.post(f"/v1/jobs/{store.create('_test_ok', {}).id}/keep",
                              json={}).status_code, 409)

            print("keep: registering the package in Atlas")
            import api.aws_api as _aws
            sent = {}

            def _capture(path, body, timeout=15.0):
                sent["path"], sent["body"] = path, body
                return {"id": "rec_1"}

            real_post = _aws._post
            _aws._post = _capture
            try:
                src2 = store.create("_test_ok", {"name": "hero2"})
                store.update(src2.id, state=DONE,
                             outputs=[str(_write_glb(job_out_dir(src2.id)))])
                k2 = client.post(f"/v1/jobs/{src2.id}/keep", json={
                    "project_id": "proj-42", "product_type_id": "props",
                    "asset_id": "asset-77"}).json()["job"]
                done2 = _wait(store, k2)
                check("the upload finishes", done2.state, DONE)
                check("it posts to /records", sent.get("path"), "/records")
                check("with the fields the API expects",
                      sorted((sent.get("body") or {})), 
                      ["assetId", "nas_key", "product_type_id", "projectId",
                       "status", "table"])
                check("the row's nas_key is the file that was written",
                      (share / sent["body"]["nas_key"]).is_file(), True)
                check("and the run remembers the asset",
                      (store.get(src2.id).provenance or {}).get("atlas_asset_id"),
                      "asset-77")

                # The order that matters. Copy first, register second — so a
                # refused row leaves the bytes on the share rather than losing
                # the work, and the message says where they are.
                def _refuse(path, body, timeout=15.0):
                    raise _aws.ApiError("HTTP 500 table locked")
                _aws._post = _refuse
                src3 = store.create("_test_ok", {"name": "hero3"})
                store.update(src3.id, state=DONE,
                             outputs=[str(_write_glb(job_out_dir(src3.id)))])
                k3 = client.post(f"/v1/jobs/{src3.id}/keep", json={
                    "project_id": "p", "product_type_id": "props",
                    "asset_id": "a"}).json()["job"]
                done3 = _wait(store, k3)
                check("a refused row fails the run", done3.state, FAILED)
                check("and says the package is safe",
                      "on the share" in done3.message, True)
                key3 = (store.get(src3.id).provenance or {}).get("nas_key", "")
                check("because it really is", (share / key3).is_file(), True)

                # No destination is not a failure: the share still gets it.
                _aws._post = _capture
                sent.clear()
                src4 = store.create("_test_ok", {"name": "hero4"})
                store.update(src4.id, state=DONE,
                             outputs=[str(_write_glb(job_out_dir(src4.id)))])
                k4 = client.post(f"/v1/jobs/{src4.id}/keep", json={}).json()["job"]
                done4 = _wait(store, k4)
                check("no destination still copies", done4.state, DONE)
                check("and posts nothing", sent.get("path"), None)
            finally:
                _aws._post = real_post

            os.environ["ASSET_NAS_ROOT"] = ""
            runner_mod._preflight = _pre
            try:
                runner_mod._preflight()
                check("no share configured is caught", "no error", "StageError")
            except Exception as exc:
                check("no share configured is caught by name",
                      "ASSET_NAS_ROOT" in str(exc), True)
        finally:
            _g2f.run, _usdp.run, runner_mod._preflight = _g2f_run, _usdp_run, _pre
            os.environ.pop("ASSET_NAS_ROOT", None)

        print("owners: two people, one service")
        # The point of the whole owner column. Two clients means two cookie
        # jars, which is exactly what two browsers are.
        def _two(params, ctx):
            a = ctx.out_dir / "mesh.glb"; a.write_text("glb", encoding="utf-8")
            b = ctx.out_dir / "mesh.png"; b.write_text("tex", encoding="utf-8")
            return [str(a), str(b)]
        runner_mod.HANDLERS["_test_two"] = _two
        runner_mod.REQUIRES["_test_two"] = ""

        shared = JobStore(tmp / "shared.db")
        shared_app = create_app(shared)
        alice, bob = TestClient(shared_app), TestClient(shared_app)
        pic = tmp / "alice.png"
        pic.write_text("img", encoding="utf-8")

        a_id = alice.post("/v1/jobs", json={
            "kind": "_test_two",
            "params": {"name": "alice", "image": str(pic)}}).json()["job"]
        b_id = bob.post("/v1/jobs", json={
            "kind": "_test_two", "params": {"name": "bob"}}).json()["job"]
        _wait(shared, a_id); _wait(shared, b_id)

        check("each browser is a different owner",
              shared.get(a_id).owner != shared.get(b_id).owner, True)
        check("alice's gallery is only hers",
              [j["params"]["name"] for j in alice.get("/v1/jobs").json()["jobs"]],
              ["alice"])
        check("bob's gallery is only his",
              [j["params"]["name"] for j in bob.get("/v1/jobs").json()["jobs"]],
              ["bob"])
        check("the counts are hers too",
              alice.get("/v1/jobs").json()["counts"], {DONE: 1})

        # Holding the id is the interesting case: ids travel — in a link, a log,
        # a screenshot. Every route that takes one has to check, and 404 rather
        # than 403 so a stranger cannot even confirm the id is real.
        doors = {
            "read":     bob.get(f"/v1/jobs/{a_id}"),
            "artifact": bob.get(f"/v1/jobs/{a_id}/artifacts/0"),
            "download": bob.get(f"/v1/jobs/{a_id}/download"),
            "events":   bob.get(f"/v1/jobs/{a_id}/events"),
            "retry":    bob.post(f"/v1/jobs/{a_id}/retry"),
            "keep":     bob.post(f"/v1/jobs/{a_id}/keep", json={}),
            "cancel":   bob.post(f"/v1/jobs/{a_id}/cancel"),
            "discard":  bob.request("DELETE", f"/v1/jobs/{a_id}"),
            "source":   bob.get(f"/v1/source?path={pic}"),
        }
        for name, res in doors.items():
            check(f"bob cannot reach alice's run: {name}", res.status_code, 404)

        check("alice still can", alice.get(f"/v1/jobs/{a_id}").status_code, 200)
        check("and her source image",
              alice.get(f"/v1/source?path={pic}").status_code, 200)
        check("a token that does not verify is refused, not downgraded",
              alice.get("/v1/jobs",
                        headers={"Authorization": "Bearer not.a.token"}).status_code,
              401)

        print("download: everything a run produced, in one zip")
        got = alice.get(f"/v1/jobs/{a_id}/download")
        check("it is a zip", got.headers.get("content-type"), "application/zip")
        check("named after the run",
              f'filename="alice-{a_id[:8]}.zip"' in
              got.headers.get("content-disposition", ""), True)
        with zipfile.ZipFile(io.BytesIO(got.content)) as z:
            check("holding every output, not just the mesh",
                  sorted(z.namelist()), ["mesh.glb", "mesh.png"])
        check("a run with no files says so, rather than sending an empty zip",
              alice.get(f"/v1/jobs/{shared.create('_test_two', {}, owner='x').id}"
                        f"/download").status_code, 404)

        print("legacy rows: a database from before owners existed")
        # The migration's real subject. These have no owner, and hiding them
        # would empty the gallery of everyone who used the tool before today.
        old = shared.create("_test_two", {"name": "from-before"})
        check("they belong to nobody", shared.get(old.id).owner, "")
        check("and so are visible to alice",
              any(j["id"] == old.id for j in alice.get("/v1/jobs").json()["jobs"]), True)
        check("and to bob",
              any(j["id"] == old.id for j in bob.get("/v1/jobs").json()["jobs"]), True)

        print("mac graph: framing and quality")
        from config import WORKFLOWS_DIR
        from services.jobs.runner import mac_graph
        for stem in ("image23d_mac", "image23d_mac_photoreal"):
            shipped = json.loads((WORKFLOWS_DIR / f"{stem}.json").read_text(encoding="utf-8"))
            kinds = lambda g: [n["type"] for n in g["nodes"]]
            trellis = lambda g: next(n for n in g["nodes"] if n["type"] == "TrellisMacImageTo3D")
            scale = next(n for n in shipped["nodes"] if n["type"] == "HeadScaleNormalize")
            source = next(l for l in shipped["links"] if l[0] == scale["inputs"][0]["link"])

            check(f"{stem}: no choice is the graph as shipped", mac_graph(shipped) == shipped, True)
            body = mac_graph(shipped, "body", "high")
            check(f"{stem}: full body drops the head zoom", "HeadScaleNormalize" in kinds(body), False)
            wire = next(l for l in body["links"] if l[0] == trellis(body)["inputs"][0]["link"])
            check(f"{stem}: and feeds Trellis what fed the zoom", wire[1:3], source[1:3])
            check(f"{stem}: no wire touches the missing node",
                  any(scale["id"] in (l[1], l[3]) for l in body["links"]), False)
            check(f"{stem}: high quality", trellis(body)["widgets_values"][2:4], ["1024_cascade", 2048])
            check(f"{stem}: head keeps the zoom",
                  "HeadScaleNormalize" in kinds(mac_graph(shipped, "head", "standard")), True)
        for bad in (("torso", ""), ("", "ultra")):
            try:
                mac_graph(shipped, *bad)
                refused = False
            except Exception:
                refused = True
            check(f"{bad} is refused", refused, True)

        print("turnaround: a sheet becomes four named views")
        from services.stages.comfyui_run import plan_views
        nodes = ["n_front", "n_back", "n_left", "n_right"]

        # The bundled graphs number their image inputs front, back, left,
        # right, and the mapping is by position. A blank is a hole to leave
        # open, never a gap to close — closing it fed the left drawing into the
        # back input and told the model the object's back looks like its side.
        got, unfed, _ = plan_views(nodes, ["F", "", "L", ""])
        check("a hole stays a hole", got.get("n_left"), "L")
        check("and nothing slides into it", "n_back" in got, False)
        check("the unfed inputs are dropped", sorted(unfed), ["n_back", "n_right"])
        check("all four map straight through",
              plan_views(nodes, ["F", "B", "L", "R"])[0],
              {"n_front": "F", "n_back": "B", "n_left": "L", "n_right": "R"})
        check("one image still feeds only the front",
              plan_views(nodes, (), "ONE")[0], {"n_front": "ONE"})
        check("and no image feeds nothing", plan_views(nodes, ())[0], {})

        try:
            from PIL import Image, ImageDraw
        except ImportError:
            print("  [skip] Pillow missing — the split itself is not exercised")
        else:
            sheet = tmp / "sheet.png"
            img = Image.new("RGB", (1200, 400), "white")
            pen = ImageDraw.Draw(img)
            for i in range(4):                     # four blobs, four real gutters
                x = i * 300 + 60
                pen.ellipse([x, 120, x + 180, 300], fill=(40 + i * 50, 90, 160))
            img.save(sheet)

            cut = alice.post("/v1/turnaround/split",
                             json={"path": str(sheet)}).json()
            check("the sheet splits into four", len(cut["panels"]), 4)
            check("by detection, not by guessing", cut["detected"], True)
            check("with the usual reading suggested",
                  cut["suggested"], ["front", "right", "back", "left"])
            check("a panel is previewable before any run has used it",
                  alice.get("/v1/source",
                            params={"path": cut["panels"][0]}).status_code, 200)
            # Panels are staged under the owner who asked for them, which is the
            # only reason /v1/source will serve a file no job has ever touched.
            check("but not to anyone else",
                  bob.get("/v1/source",
                          params={"path": cut["panels"][0]}).status_code, 404)

            # A photographic sheet: shaded backdrop, guide lines across it, and
            # five figures whose hands nearly touch. This was cut into equal
            # quarters, through an arm, and the half figure became a flat card.
            photo = tmp / "photo.png"
            img = Image.new("RGB", (1600, 900))
            pen = ImageDraw.Draw(img)
            for y in range(900):
                shade = 170 + y * 70 // 900
                pen.line([(0, y), (1600, y)], fill=(shade,) * 3)
            spans = [(160, 490), (520, 635), (675, 1005), (1045, 1160), (1185, 1420)]
            for x0, x1 in spans:
                mid = (x0 + x1) // 2
                pen.rectangle([mid - 45, 180, mid + 45, 730], fill=(20, 25, 70))
                for hand in (x0 + 12, x1 - 12):        # arms held out, A-pose
                    pen.line([(mid, 280), (hand, 480)], fill=(20, 25, 70), width=24)
            pen.line([(118, 650), (1482, 650)], fill=(60, 60, 60))
            pen.line([(118, 180), (118, 730)], fill=(60, 60, 60))
            img.save(photo)
            from services.stages import turnaround
            got = turnaround.analyse(str(photo), out_dir=str(tmp / "photo"))
            check("five close figures are five panels", len(got.paths), 5)
            check("found, not guessed", got.detected, True)
            check("and no cut goes through a figure",
                  [c for c in got.cuts if any(a <= c <= b for a, b in spans)], [])

            single = tmp / "single.png"
            img = Image.new("RGB", (540, 620), "white")
            ImageDraw.Draw(img).rectangle([150, 40, 480, 600], fill=(90, 60, 40))
            img.save(single)
            check("a wide margin is not a blank panel",
                  len(turnaround.analyse(str(single),
                                         out_dir=str(tmp / "single")).paths), 1)

            check("splitting nothing is refused",
                  alice.post("/v1/turnaround/split", json={"path": ""}).status_code,
                  400)
            check("splitting a missing file says so",
                  alice.post("/v1/turnaround/split",
                             json={"path": str(tmp / "nope.png")}).status_code, 400)

        print("service: the production path, where create_app owns the runner")
        # The path serve.py actually takes. Every check above hands a runner in,
        # which means the caller owns it — so this is the only one that proves
        # create_app starts any worker at all. It did not, once: serve.py passed
        # a runner and every submitted job sat queued forever.
        store2 = JobStore(tmp / "prod.db")
        client2 = TestClient(create_app(store2))
        posted2 = client2.post("/v1/jobs", json={"kind": "_test_ok"}).json()
        check("runs with no injected runner",
              _wait(store2, posted2["job"]).state, DONE)

        print("\nALL PASSED")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _write_glb(folder: Path) -> Path:
    """A file that is a .glb as far as the keep handler is concerned."""
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / "mesh.glb"
    out.write_bytes(b"glTF" + bytes(4))
    return out


def _wait(store: JobStore, job_id: str, timeout: float = 20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = store.get(job_id)
        if job and job.state in (DONE, FAILED, CANCELLED):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} never finished")


if __name__ == "__main__":
    sys.exit(main())
