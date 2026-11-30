"""What is actually in a GLB — read from its header, not its geometry.

A generated mesh arrives as a file and a picture of itself, which answers "does
it look right" and nothing else. Whether it is 8k triangles or 900k, whether the
retopo step actually reduced anything, whether the PBR maps survived the
conversion — those are the questions asked of a generated asset before it goes
anywhere, and they are all in the glTF JSON.

Only the JSON chunk is read. A GLB is a 12-byte header, a JSON chunk and a binary
chunk, so the counts can be had without touching the geometry: on a 60 MB mesh
that is a few hundred kilobytes read instead of sixty megabytes decoded. Nothing
here loads trimesh, which would decode every vertex to tell us how many there
are.

Draco-compressed primitives still report honest counts: the extension replaces
the buffer data, not the accessors, so POSITION.count survives compression.
"""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from pathlib import Path

_GLB_MAGIC = 0x46546C67          # "glTF", little-endian
_CHUNK_JSON = 0x4E4F534A         # "JSON"

# How much longer than both other axes Z has to be before it is worth mentioning.
# 1.5 keeps cubes, planes, pallets and anything roughly square out of it.
_AXIS_MARGIN = 1.5

# Primitive modes that draw triangles, and how many a run of N indices makes.
_TRIANGLES, _TRIANGLE_STRIP, _TRIANGLE_FAN = 4, 5, 6


class MeshInfoError(Exception):
    """The file is not a glTF/GLB we can read."""


@dataclass(frozen=True)
class MeshInfo:
    """Counts and structure. Every field is safe to show even when zero."""
    path: str = ""
    size_bytes: int = 0
    vertices: int = 0
    triangles: int = 0
    meshes: int = 0
    primitives: int = 0
    materials: int = 0
    textures: int = 0
    images: int = 0
    texture_bytes: int = 0          # embedded image payload only
    animations: int = 0
    joints: int = 0
    nodes: int = 0
    draco: bool = False
    generator: str = ""
    extensions: list[str] = field(default_factory=list)
    attributes: list[str] = field(default_factory=list)   # UVs, normals, colours…
    bbox_min: tuple[float, float, float] | None = None
    bbox_max: tuple[float, float, float] | None = None

    @property
    def size_mb(self) -> float:
        return self.size_bytes / 1_048_576

    @property
    def dimensions(self) -> tuple[float, float, float] | None:
        """Extent in glTF units (metres, by the spec's convention).

        Accessor bounds unioned as they are stored, without walking node
        transforms — so a scene that scales its meshes reports the size before
        that scale. Single-mesh generated assets, which is everything this
        pipeline produces, are unaffected.
        """
        if self.bbox_min is None or self.bbox_max is None:
            return None
        return tuple(hi - lo for lo, hi in zip(self.bbox_min, self.bbox_max))

    def rows(self) -> list[tuple[str, str]]:
        """(label, value) pairs worth showing, in the order they matter.

        Zero-valued extras are dropped rather than shown as 0: "animations 0" on
        a static prop is noise, while a missing material count is a question.
        """
        out: list[tuple[str, str]] = [
            ("vertices", f"{self.vertices:,}"),
            ("triangles", f"{self.triangles:,}"),
        ]
        dims = self.dimensions
        if dims:
            out.append(("size", " × ".join(f"{d:.3g}" for d in dims) + " units"))
        out.append(("materials", str(self.materials)))
        if self.textures:
            tex = str(self.textures)
            if self.texture_bytes:
                tex += f"  ({self.texture_bytes / 1_048_576:.1f} MB)"
            out.append(("textures", tex))
        if self.meshes > 1 or self.primitives > self.meshes:
            out.append(("parts", f"{self.meshes} mesh / {self.primitives} prim"))
        if self.animations:
            out.append(("animations", str(self.animations)))
        if self.joints:
            out.append(("joints", str(self.joints)))
        out.append(("file", f"{self.size_mb:.1f} MB"
                            + ("  · draco" if self.draco else "")))
        return out

    def one_line(self) -> str:
        """For a status bar: the two numbers everyone asks for first."""
        return (f"{self.vertices:,} verts · {self.triangles:,} tris · "
                f"{self.size_mb:.1f} MB")

    def notes(self) -> list[str]:
        """Advisory observations. Never acted on, only shown.

        Today there is one: a glTF whose long axis is Z. The format mandates
        Y-up, so a Z-tall mesh means an export that lost the convention —
        historically Blender leaving the glTF→Z-up conversion in an object
        transform, which the USD packager then ignored and every asset landed on
        its side (see services/stages/glb_to_fbx.py, bake_space_transform).

        Advisory because geometry cannot actually tell you the up axis: a log
        lying along Z is indistinguishable from a figure standing in Z. Rotating
        anything on this evidence would corrupt a correct asset, so the check
        earns a sentence next to the counts and nothing more.
        """
        out: list[str] = []
        dims = self.dimensions
        if dims:
            dx, dy, dz = dims
            # Z has to be *uniquely* dominant: X ≈ Z with a thin Y is a floor, a
            # pallet or a table top, all of them legitimately Y-up.
            if dz > dx * _AXIS_MARGIN and dz > dy * _AXIS_MARGIN:
                out.append("Z is the long axis — glTF is Y-up, so check the "
                           "export (or ignore for a Z-long shape)")
        return out


def _load_gltf_json(path: Path) -> dict:
    """The glTF JSON, whether the file is .glb (binary) or .gltf (plain)."""
    with path.open("rb") as fh:
        head = fh.read(12)
        if len(head) < 12:
            raise MeshInfoError("file is too short to be a glTF")
        magic, _version, _length = struct.unpack("<III", head)
        if magic != _GLB_MAGIC:
            # A .gltf, or a .glb that is really JSON. Either way, parse the text.
            fh.seek(0)
            try:
                return json.loads(fh.read().decode("utf-8", "replace"))
            except ValueError as exc:
                raise MeshInfoError(f"not glTF JSON: {exc}") from exc
        while True:
            header = fh.read(8)
            if len(header) < 8:
                raise MeshInfoError("no JSON chunk in the GLB")
            length, kind = struct.unpack("<II", header)
            if kind == _CHUNK_JSON:
                raw = fh.read(length)
                try:
                    return json.loads(raw.decode("utf-8", "replace"))
                except ValueError as exc:
                    raise MeshInfoError(f"bad JSON chunk: {exc}") from exc
            fh.seek(length, 1)      # skip BIN, or anything unknown


def _triangles_for(prim: dict, accessors: list, vertex_count: int) -> int:
    mode = prim.get("mode", _TRIANGLES)
    if mode not in (_TRIANGLES, _TRIANGLE_STRIP, _TRIANGLE_FAN):
        return 0                    # points and lines draw no triangles
    idx = prim.get("indices")
    count = vertex_count
    if isinstance(idx, int) and 0 <= idx < len(accessors):
        count = int(accessors[idx].get("count", 0) or 0)
    if count < 3:
        return 0
    return count // 3 if mode == _TRIANGLES else count - 2


def read(path: str) -> MeshInfo:
    """Counts for one glTF/GLB file. Raises MeshInfoError on anything else."""
    p = Path(path)
    if not p.is_file():
        raise MeshInfoError(f"no such file: {path}")
    doc = _load_gltf_json(p)
    if not isinstance(doc, dict):
        raise MeshInfoError("glTF root is not an object")

    accessors = doc.get("accessors") or []
    views = doc.get("bufferViews") or []
    meshes = doc.get("meshes") or []

    vertices = triangles = primitives = 0
    lo: list[float] | None = None
    hi: list[float] | None = None
    attrs: set[str] = set()
    for mesh in meshes:
        for prim in (mesh.get("primitives") or []):
            primitives += 1
            attributes = prim.get("attributes") or {}
            attrs.update(attributes)
            pos = attributes.get("POSITION")
            n = 0
            if isinstance(pos, int) and 0 <= pos < len(accessors):
                acc = accessors[pos]
                n = int(acc.get("count", 0) or 0)
                # Bounds are required on POSITION by the spec, but a writer that
                # omits them must not cost us the counts.
                a_min, a_max = acc.get("min"), acc.get("max")
                if (isinstance(a_min, list) and isinstance(a_max, list)
                        and len(a_min) >= 3 and len(a_max) >= 3):
                    lo = ([min(x, y) for x, y in zip(lo, a_min[:3])]
                          if lo else [float(v) for v in a_min[:3]])
                    hi = ([max(x, y) for x, y in zip(hi, a_max[:3])]
                          if hi else [float(v) for v in a_max[:3]])
            vertices += n
            triangles += _triangles_for(prim, accessors, n)

    # Embedded texture payload: an image with a bufferView lives in the file, one
    # with a uri does not, and a count of files says nothing about weight.
    texture_bytes = 0
    for img in (doc.get("images") or []):
        bv = img.get("bufferView")
        if isinstance(bv, int) and 0 <= bv < len(views):
            texture_bytes += int(views[bv].get("byteLength", 0) or 0)

    used = set(doc.get("extensionsUsed") or [])
    used.update(doc.get("extensionsRequired") or [])
    asset = doc.get("asset") or {}

    return MeshInfo(
        path=str(p),
        size_bytes=p.stat().st_size,
        vertices=vertices,
        triangles=triangles,
        meshes=len(meshes),
        primitives=primitives,
        materials=len(doc.get("materials") or []),
        textures=len(doc.get("textures") or []),
        images=len(doc.get("images") or []),
        texture_bytes=texture_bytes,
        animations=len(doc.get("animations") or []),
        joints=sum(len(s.get("joints") or []) for s in (doc.get("skins") or [])),
        nodes=len(doc.get("nodes") or []),
        draco="KHR_draco_mesh_compression" in used,
        generator=str(asset.get("generator", "") or ""),
        extensions=sorted(used),
        attributes=sorted(attrs),
        bbox_min=tuple(lo) if lo else None,
        bbox_max=tuple(hi) if hi else None,
    )


def read_or_none(path: str) -> MeshInfo | None:
    """read(), for callers that would only swallow the exception anyway."""
    try:
        return read(path)
    except Exception:
        return None
