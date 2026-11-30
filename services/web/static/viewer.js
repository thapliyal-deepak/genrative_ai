/**
 * The result, three ways: textured, shaded, wireframe — with edges available
 * over any of them.
 *
 * Shading and wireframe are separate questions, which is why they are separate
 * controls. Replacing the surface with wireframe answers "what is the topology"
 * but loses "where on the model is it dense"; drawing edges *over* the lit
 * surface answers both at once, and is how a modeller actually reads a mesh.
 *
 * Its own module because index.html is a page, not an application, and because
 * three.js is only worth loading when there is something to show — a strip of
 * forty runs should not pay for a renderer it never uses.
 *
 * three.js is vendored under static/vendor rather than pulled from a CDN. This
 * runs on a workstation that may have no route to the internet, and a viewer
 * that works only when a CDN is reachable is not one a studio can rely on.
 */
import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";

// Five looks, each answering a different question about a generated mesh:
//   textured  — does it look right
//   shaded    — is the *form* right, with no texture helping it hide
//   glossy    — is the surface smooth, or lumpy: highlights show ripples that
//               a matte material flatters into invisibility
//   normals   — are the normals sane, and is anything inside out
//   wireframe — what is the topology
export const MODES = ["textured", "shaded", "glossy", "normals", "wireframe"];

// One set, not a pair per theme: the page is dark by choice, and a viewport
// that follows the OS while the chrome around it does not is worse than either.
// A light background stays on offer as a *background* — judging a silhouette
// against one fixed ground is harder than it needs to be.
export const BACKGROUNDS = {
  studio: 0x2a2930,   // MD3 surface-container-high, so it sits with the chrome
  dark:   0x0d0d11,
  light:  0xf2f2f6,
  mid:    0x6f6e7c,
};

export function mountViewer(container) {
  const renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  container.appendChild(renderer.domElement);
  renderer.domElement.style.cssText =
    "width:100%;height:100%;display:block;position:absolute;inset:0";

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(42, 1, 0.01, 1000);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;

  // A generated room rather than a shipped HDR: PBR materials look wrong under
  // bare lights — metal goes black, roughness stops reading — and this costs
  // no asset and no download.
  const pmrem = new THREE.PMREMGenerator(renderer);
  const envRT = pmrem.fromScene(new RoomEnvironment(), 0.04);
  scene.environment = envRT.texture;

  // Kept alongside the environment: a key light is what makes the shaded look
  // read as solid form rather than a flat silhouette.
  const key = new THREE.DirectionalLight(0xffffff, 1.5);
  key.position.set(2.5, 3, 2);
  scene.add(key, new THREE.AmbientLight(0xffffff, 0.22));

  let root = null;
  let loadSeq = 0;                // the load that owns the screen
  let mode = "textured";
  let edges = false;
  let background = "studio";
  let disposed = false;
  const originals = new Map();    // mesh → the GLB's own material
  const swapped = new Map();      // mesh → a material we made
  const overlays = new Map();     // mesh → its wireframe child

  function paintBackground() {
    scene.background = new THREE.Color(
      BACKGROUNDS[background] ?? BACKGROUNDS.studio);
  }
  paintBackground();

  function resize() {
    const w = container.clientWidth || 1, h = container.clientHeight || 1;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  }
  const ro = new ResizeObserver(resize);
  ro.observe(container);
  resize();

  // Only while something is on screen, and stopped on dispose: a render loop
  // left spinning behind a closed page is a GPU heater nobody attributes here.
  (function tick() {
    if (disposed) return;
    controls.update();
    renderer.render(scene, camera);
    requestAnimationFrame(tick);
  })();

  // ── materials ────────────────────────────────────────────────────────────
  // polygonOffset on every surface material, so the edge overlay sits cleanly
  // on top of it instead of fighting the same depth values.
  const OFFSET = { polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1 };

  function surfaceMaterial(which) {
    if (which === "normals") {
      // Not decorative: a face pointing the wrong way flips to its opposite
      // colour, and a seam that should be smooth shows as a hard boundary.
      return new THREE.MeshNormalMaterial({ side: THREE.DoubleSide, ...OFFSET });
    }
    if (which === "glossy") {
      // Low roughness on purpose. A sweeping highlight is the cheapest way to
      // see whether a surface is actually smooth — matte hides exactly that.
      return new THREE.MeshStandardMaterial({
        color: 0xdedae6, roughness: 0.12, metalness: 0.1,
        side: THREE.DoubleSide, ...OFFSET,
      });
    }
    return new THREE.MeshStandardMaterial({
      color: 0xc9c5d0, roughness: 0.7, metalness: 0.0,
      side: THREE.DoubleSide, ...OFFSET,
    });
  }

  function wireMaterial(standalone) {
    return new THREE.MeshBasicMaterial({
      // Alone: the MD3 primary, so wireframe reads as the app's own line.
      // Over a surface: near-black, because a coloured mesh over a textured
      // model tints it and you stop trusting the colours you are judging.
      color: standalone ? 0xd0bcff : 0x0a0a0d,
      wireframe: true,
      transparent: true,
      // Over a lit surface the edges only need to be legible, not dominant;
      // alone they carry the whole read and want full strength.
      opacity: standalone ? 0.9 : 0.28,
      depthWrite: false,
    });
  }

  function applyMode() {
    if (!root) return;
    root.traverse((o) => {
      if (!o.isMesh || o.userData.isOverlay) return;

      const previous = swapped.get(o);
      if (previous) { previous.dispose(); swapped.delete(o); }

      if (mode === "textured") {
        o.material = originals.get(o);
      } else {
        const m = mode === "wireframe" ? wireMaterial(true) : surfaceMaterial(mode);
        swapped.set(o, m);
        o.material = m;
      }

      // Edges ride on top of a surface; in pure wireframe they would be a
      // second copy of the same lines.
      const overlay = overlays.get(o);
      if (overlay) overlay.visible = edges && mode !== "wireframe";
    });
  }

  function buildOverlays() {
    // A child sharing the parent's geometry — no new buffers, one extra draw
    // call. WireframeGeometry would allocate a second copy of every edge, and
    // at half a million faces that is not a trade worth making.
    for (const mesh of originals.keys()) {
      const line = new THREE.Mesh(mesh.geometry, wireMaterial(false));
      line.userData.isOverlay = true;
      line.visible = false;
      line.renderOrder = 1;
      mesh.add(line);
      overlays.set(mesh, line);
    }
  }

  function frame() {
    const box = new THREE.Box3().setFromObject(root);
    const size = box.getSize(new THREE.Vector3());
    const centre = box.getCenter(new THREE.Vector3());
    const radius = Math.max(size.length() / 2, 1e-4);

    // Recentre the model rather than moving the orbit target far from origin —
    // damping and zoom both behave badly around a distant pivot.
    root.position.sub(centre);

    const dist = radius / Math.sin((camera.fov * Math.PI) / 360);
    camera.near = Math.max(dist / 1000, 0.001);
    camera.far = dist * 100;
    camera.position.set(dist * 0.6, dist * 0.4, dist * 0.78);
    camera.updateProjectionMatrix();
    controls.target.set(0, 0, 0);
    controls.minDistance = radius * 0.12;
    controls.maxDistance = dist * 8;
    controls.update();
    key.position.set(radius * 3, radius * 4, radius * 2.5);
  }

  function clearScene() {
    if (!root) return;
    for (const [mesh, overlay] of overlays) {
      overlay.material.dispose();
      mesh.remove(overlay);
    }
    overlays.clear();
    root.traverse((o) => {
      if (!o.isMesh) return;
      o.geometry?.dispose();
      for (const m of [originals.get(o), swapped.get(o)].filter(Boolean).flat()) {
        for (const k of ["map", "normalMap", "roughnessMap", "metalnessMap",
                         "aoMap", "emissiveMap"]) m[k]?.dispose?.();
        m.dispose?.();
      }
    });
    scene.remove(root);
    originals.clear();
    swapped.clear();
    root = null;
  }

  return {
    async load(url) {
      const seq = ++loadSeq;
      // Fetched before the old model is cleared: a 33 MB mesh takes seconds,
      // and blanking the view for those seconds makes every switch look broken.
      const gltf = await new GLTFLoader().loadAsync(url);
      if (seq !== loadSeq) {
        // Someone clicked another run while this was downloading. Adding it now
        // would put two models in the scene, which is exactly the bug this
        // guard exists for — so drop it, and free what it already allocated.
        discard(gltf.scene);
        return null;
      }
      clearScene();
      root = gltf.scene;
      root.traverse((o) => { if (o.isMesh) originals.set(o, o.material); });
      buildOverlays();
      scene.add(root);
      frame();
      applyMode();
      return stats(root);
    },
    // Emptying the stage is as much a state as showing something. Without it
    // the only way to stop showing a mesh was to show a different one, so a
    // failed run — which has none — kept the previous run's model on screen.
    clear() { clearScene(); loadSeq++; },
    setMode(next) { if (MODES.includes(next)) { mode = next; applyMode(); } },
    setEdges(on) { edges = !!on; applyMode(); },
    setBackground(name) {
      if (name in BACKGROUNDS) { background = name; paintBackground(); }
    },
    get mode() { return mode; },
    resetView() { if (root) frame(); },
    dispose() {
      disposed = true;
      ro.disconnect();
      clearScene();
      controls.dispose();
      envRT.dispose();
      pmrem.dispose();
      renderer.dispose();
      renderer.domElement.remove();
    },
  };
}

function discard(obj) {
  obj.traverse((o) => {
    if (!o.isMesh) return;
    o.geometry?.dispose();
    for (const m of [o.material].flat().filter(Boolean)) {
      for (const k of ["map", "normalMap", "roughnessMap", "metalnessMap",
                       "aoMap", "emissiveMap"]) m[k]?.dispose?.();
      m.dispose?.();
    }
  });
}


function stats(obj) {
  let faces = 0, vertices = 0, meshes = 0, quads = false;
  obj.traverse((o) => {
    if (!o.isMesh || o.userData.isOverlay || !o.geometry) return;
    meshes += 1;
    const g = o.geometry;
    vertices += g.attributes.position?.count || 0;
    faces += g.index ? g.index.count / 3 : (g.attributes.position?.count || 0) / 3;
    // glTF carries triangles only; anything else arrived through a converter
    // that already triangulated it. Reported rather than assumed so the panel
    // is not quietly lying if that ever stops being true.
    if (g.drawRange && g.drawRange.count !== Infinity && g.index === null) quads = true;
  });
  return {
    meshes,
    faces: Math.round(faces),
    vertices,
    topology: quads ? "Mixed" : "Triangle",
  };
}
