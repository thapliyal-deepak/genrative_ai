"""Geometry features a retopo router can reason about.

Separate from services/mesh_info, which reads the glTF header and never touches
the geometry. Routing needs the opposite: whether the surface is closed, whether
it is riddled with non-manifold edges, how much of it is sharp. None of that is
in the header, so this one loads the mesh — which costs a second on a 500k-face
GLB and is why it is asked for explicitly rather than on every preview.

Measured on a *welded* mesh, always. A textured GLB stores a separate vertex for
every UV seam and normal split, so the raw mesh reads as riddled with open
boundary edges — every seam looks like a hole. Welding by position restores the
true topology. This is the same reason retopo_node._weld exists before handing a
mesh to a remesher, and measuring what the remesher will not see would make every
textured asset look broken.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# Above this, a mesh is "sharp" here: 30° between face normals is the usual
# crease threshold, and it is what Blender's own auto-smooth defaulted to.
SHARP_ANGLE_DEG = 30.0


class FeatureError(Exception):
    """The mesh could not be loaded or measured."""


@dataclass(frozen=True)
class Features:
    """What the router gets to look at. Ratios, so thresholds are size-free."""
    path: str = ""
    faces: int = 0
    vertices: int = 0
    raw_vertices: int = 0           # before welding — seam split count
    components: int = 1
    watertight: bool = False
    open_edge_ratio: float = 0.0    # boundary edges / unique edges
    nonmanifold_ratio: float = 0.0  # edges shared by >2 faces / unique edges
    sharp_edge_ratio: float = 0.0   # face pairs meeting above SHARP_ANGLE_DEG
    degenerate_faces: int = 0
    extents: tuple[float, float, float] = (0.0, 0.0, 0.0)
    quad_dominant: bool = False     # the source had quads before triangulation

    @property
    def open(self) -> bool:
        """Enough boundary to matter. A stray seam edge is not an open surface."""
        return self.open_edge_ratio > 0.02

    @property
    def nonmanifold(self) -> bool:
        return self.nonmanifold_ratio > 0.001

    @property
    def hard_surface(self) -> bool:
        """Mechanical rather than organic — creases to preserve, not smooth."""
        return self.sharp_edge_ratio > 0.15

    def summary(self) -> str:
        return (f"{self.faces:,} faces · "
                f"{'closed' if self.watertight else 'open'} · "
                f"{self.sharp_edge_ratio * 100:.0f}% sharp edges"
                + (f" · {self.components} parts" if self.components > 1 else "")
                + (" · non-manifold" if self.nonmanifold else ""))


def read(path: str) -> Features:
    """Load one mesh and measure it. Raises FeatureError on anything unreadable."""
    p = Path(path)
    if not p.is_file():
        raise FeatureError(f"no such file: {path}")
    try:
        import numpy as np
        import trimesh
    except ImportError as exc:                     # pragma: no cover
        raise FeatureError(f"trimesh/numpy unavailable: {exc}") from exc

    try:
        # process=False so trimesh does not merge anything before we have counted
        # the raw vertices; the weld below is ours and is measured deliberately.
        mesh = trimesh.load(str(p), force="mesh", process=False)
    except Exception as exc:
        raise FeatureError(f"cannot load {p.name}: {exc}") from exc
    if not hasattr(mesh, "faces") or len(mesh.faces) == 0:
        raise FeatureError(f"{p.name} has no faces")

    raw_vertices = int(len(mesh.vertices))
    # Quads survive in the loader's face list only for formats that have them;
    # trimesh triangulates on load, so this is read before anything else and is
    # only ever a hint about the *source*.
    quad_dominant = bool(getattr(mesh, "faces_quad", None) is not None
                         and len(getattr(mesh, "faces_quad", [])) > 0)
    try:
        mesh.merge_vertices(merge_tex=True, merge_norm=True)
    except TypeError:
        mesh.merge_vertices()

    faces = int(len(mesh.faces))
    vertices = int(len(mesh.vertices))

    # Edge topology from face-edge multiplicity: 1 = boundary, 2 = manifold,
    # >2 = non-manifold. trimesh has helpers for parts of this, but one pass
    # over the sorted edge rows answers all three at once.
    edges = np.sort(mesh.edges_sorted, axis=1) if len(mesh.edges_sorted) else None
    open_ratio = nonmanifold_ratio = 0.0
    if edges is not None and len(edges):
        _, counts = np.unique(edges, axis=0, return_counts=True)
        unique_edges = len(counts)
        if unique_edges:
            open_ratio = float((counts == 1).sum()) / unique_edges
            nonmanifold_ratio = float((counts > 2).sum()) / unique_edges

    try:
        angles = mesh.face_adjacency_angles
        sharp_ratio = (float((angles > np.radians(SHARP_ANGLE_DEG)).sum())
                       / len(angles)) if len(angles) else 0.0
    except Exception:
        sharp_ratio = 0.0

    # body_count, not connected_components(node_count=…): that kwarg does not
    # exist in trimesh 4.x, and swallowing the TypeError reported every mesh as a
    # single part — a wrong answer rather than a missing one.
    try:
        components = int(mesh.body_count)
    except Exception:
        try:
            from trimesh.graph import connected_components
            components = len(connected_components(mesh.face_adjacency))
        except Exception:
            components = 1

    try:
        degenerate = int((mesh.area_faces <= 1e-12).sum())
    except Exception:
        degenerate = 0

    try:
        extents = tuple(float(v) for v in mesh.extents)
    except Exception:
        extents = (0.0, 0.0, 0.0)

    return Features(
        path=str(p),
        faces=faces,
        vertices=vertices,
        raw_vertices=raw_vertices,
        components=max(1, components),
        watertight=bool(mesh.is_watertight),
        open_edge_ratio=open_ratio,
        nonmanifold_ratio=nonmanifold_ratio,
        sharp_edge_ratio=sharp_ratio,
        degenerate_faces=degenerate,
        extents=extents,          # type: ignore[arg-type]
        quad_dominant=quad_dominant,
    )


def read_or_none(path: str) -> Features | None:
    try:
        return read(path)
    except Exception:
        return None
