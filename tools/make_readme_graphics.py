"""Draw the README's figures from the sample models, with the package's own answers.

Every part outline, face colour, arrow and table row in ``docs/images`` comes
from reading a file in ``models/`` with step2forge: the bill of materials from
the command line, the holes, walls and faces from ``features``, and the holes'
open sides from ``hole_access``. Nothing is drawn by hand, so a figure cannot show what the
package does not report. Needs the real kernel:

    docker run --rm -v "$PWD":/work -w /work step2forge-env \\
        bash -c 'pip install -q -e . --no-deps && python tools/make_readme_graphics.py'

The pictures are rendered here with numpy (a depth buffer, the model's own
edges on top) and wrapped in SVG for the lettering.
"""

from __future__ import annotations

import base64
import json
import math
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from step2forge import brep, features, hole_access
from step2forge import step_bom as sb
from step2forge.leaves import open_model

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "images"
SS = 3  # supersampling per axis

# Colours: a dark green card, pale parts, amber for what the reader should see.
CARD = "#142a1f"
PANEL = "#1b3a2d"
RULE = "#2d5a3d"
TEXT = "#eef3ef"
MUTED = "#a8c4b3"
AMBER = "#f59e0b"
LINE = (0.05, 0.11, 0.08)
BODY = "#dde6e0"
PART_TINTS = ["#dde6e0", "#8fcaa8", "#f4f4f2", "#f59e0b", "#5f9c78", "#c9d8cf"]
GROUP_COLOURS = ["#f59e0b", "#38bdf8", "#f2766f", "#a78bfa", "#34d399", "#fde047", "#f472b6"]
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"


def rgb(hex_colour: str) -> np.ndarray:
    h = hex_colour.lstrip("#")
    return np.array([int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)])


def unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=float)
    return v / np.linalg.norm(v)


# ── reading a model into meshes ────────────────────────────────────────


@dataclass
class HoleMark:
    """One hole as the package classified it, placed in the part's own frame (mm)."""

    entry: dict  # hole_access.hole_entry: diameter, axis, directions, depth
    faces: list[int]
    axis: np.ndarray  # along the canonical axis
    low: np.ndarray  # the hole's two ends on its axis
    high: np.ndarray
    low_open: bool
    high_open: bool
    group: int = -1


@dataclass
class SolidMesh:
    verts: np.ndarray
    normals: np.ndarray
    tris: np.ndarray
    tri_face: np.ndarray
    n_faces: int
    edges: list[tuple[np.ndarray, frozenset[int], bool]]  # polyline, faces, smooth
    holes: list[HoleMark] = field(default_factory=list)
    shape: object = None  # the kernel's solid, for a figure that asks it more
    unit_cm: float = 1.0
    # Face index -> (colour, whether it keeps its colour in shadow), for a
    # figure that colours faces by something other than their hole group.
    paint: dict[int, tuple[str, bool]] = field(default_factory=dict)


@dataclass
class Part:
    name: str
    solids: list[SolidMesh]
    groups: list[dict]  # geometry.hole_groups, as extraction reports them


@dataclass
class Instance:
    part: Part
    matrix: np.ndarray  # 4x4, mm


def _group_key(entry: dict) -> str:
    return json.dumps({k: v for k, v in entry.items() if k != "quantity"}, sort_keys=True)


def _mesh_solid(solid, unit_cm: float, deflection: float) -> SolidMesh:
    from OCC.Core.BRep import BRep_Tool
    from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
    from OCC.Core.BRepClass3d import BRepClass3d_SolidClassifier
    from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
    from OCC.Core.GeomAbs import GeomAbs_Line
    from OCC.Core.TopAbs import TopAbs_REVERSED
    from OCC.Core.TopLoc import TopLoc_Location

    mm = unit_cm * 10.0
    faces, records = features.face_records(solid, unit_cm)
    BRepMesh_IncrementalMesh(solid, deflection, False, 0.12, True)
    verts, normals, tris, tri_face = [], [], [], []
    face_points: dict[int, np.ndarray] = {}
    base = 0
    for index, face in enumerate(faces):
        loc = TopLoc_Location()
        tri = BRep_Tool.Triangulation(face, loc)
        if tri is None:
            continue
        trsf = loc.Transformation()
        pts = np.array([tri.Node(k).Transformed(trsf).Coord() for k in range(1, tri.NbNodes() + 1)])
        idx = np.array([tri.Triangle(k).Get() for k in range(1, tri.NbTriangles() + 1)]) - 1
        if face.Orientation() == TopAbs_REVERSED:
            idx = idx[:, ::-1]
        flat = np.cross(pts[idx[:, 1]] - pts[idx[:, 0]], pts[idx[:, 2]] - pts[idx[:, 0]])
        vn = np.zeros_like(pts)
        for corner in range(3):
            np.add.at(vn, idx[:, corner], flat)
        length = np.linalg.norm(vn, axis=1, keepdims=True)
        vn = vn / np.where(length > 0, length, 1.0)
        face_points[index] = pts * mm
        verts.append(pts * mm)
        normals.append(vn)
        tris.append(idx + base)
        tri_face.append(np.full(len(idx), index))
        base += len(pts)

    edges = []
    for edge, around in brep.edge_faces(solid)[1]:
        touching = frozenset(around)
        if len(touching) < 2 or BRep_Tool.Degenerated(edge):
            continue  # a seam of a closed surface is not an edge of the part
        a, b = sorted(touching)[:2]
        smooth = b in records[a].tangent
        curve = BRepAdaptor_Curve(edge)
        steps = 1 if curve.GetType() == GeomAbs_Line else 64
        u0, u1 = curve.FirstParameter(), curve.LastParameter()
        line = np.array([curve.Value(u0 + (u1 - u0) * k / steps).Coord() for k in range(steps + 1)])
        edges.append((line * mm, touching, smooth))

    holes = []
    found = features.hole_groups(records, unit_cm)
    if found:
        tol = max(1e-7, 1e-6 * max(sb._raw_bbox_extents(solid)))
        classifier = BRepClass3d_SolidClassifier(solid)
        for hole in found:
            low_open, high_open = hole_access.open_ends(hole, faces, classifier, tol)
            entry = hole_access.hole_entry(
                2.0 * hole.radius * mm, hole.axis6[:3], low_open, high_open, hole.length * mm
            )
            axis = unit(hole.axis_dir)
            if axis @ unit(hole.axis6[:3]) < 0:
                axis = -axis
            members = [*hole.cyl_faces, *hole.cone_faces, *hole.floor_faces]
            cloud = np.vstack([face_points[i] for i in members if i in face_points])
            foot = np.asarray(hole.axis_point) * mm
            along = (cloud - foot) @ axis
            holes.append(
                HoleMark(
                    entry=entry,
                    faces=members,
                    axis=axis,
                    low=foot + along.min() * axis,
                    high=foot + along.max() * axis,
                    low_open=low_open,
                    high_open=high_open,
                )
            )
    return SolidMesh(
        np.vstack(verts),
        np.vstack(normals),
        np.vstack(tris),
        np.concatenate(tri_face),
        len(faces),
        edges,
        holes,
        solid,
        unit_cm,
    )


def read_model(path: Path) -> list[Instance]:
    """Every placed leaf of the assembly, meshed once per distinct part."""
    from OCC.Core.gp import gp_Trsf

    model = open_model(str(path))
    tool = model.shape_tool
    names = {leaf.entry: leaf.name for leaf in model.leaves}
    parts: dict[str, Part] = {}
    instances: list[Instance] = []
    keep = []

    def matrix(trsf) -> np.ndarray:
        m = np.eye(4)
        for r in range(3):
            for c in range(4):
                m[r, c] = trsf.Value(r + 1, c + 1)
        m[:3, 3] *= model.unit_mm
        return m

    def visit(label, trsf) -> None:
        if tool.IsAssembly(label):
            comps = sb.TDF_LabelSequence()
            tool.GetComponents(label, comps)
            keep.append(comps)
            for i in range(1, comps.Length() + 1):
                occurrence = comps.Value(i)
                placed = trsf.Multiplied(tool.GetLocation(occurrence).Transformation())
                visit(sb.resolve_referred(tool, occurrence), placed)
            return
        entry = sb._label_entry(label)
        if entry not in parts:
            shape = tool.GetShape(label)
            solids = brep.unique_solids_of(shape)
            size = max(sb._raw_bbox_extents(shape))
            meshes = [_mesh_solid(s, model.unit_cm, size * 0.0006) for s in solids]
            groups = hole_access.measure(shape, model.unit_cm)
            order = {_group_key(g): i for i, g in enumerate(groups)}
            for mesh in meshes:
                for hole in mesh.holes:
                    hole.group = order[_group_key(hole.entry)]
            parts[entry] = Part(names[entry], meshes, groups)
        instances.append(Instance(parts[entry], matrix(trsf)))

    if model.plan is not None:
        roots = list(model.plan.roots)
    else:
        free = sb.TDF_LabelSequence()
        tool.GetFreeShapes(free)
        keep.append(free)
        roots = [free.Value(i) for i in range(1, free.Length() + 1)]
    for root in roots:
        visit(root, gp_Trsf())
    return instances


def bill_of_materials(path: Path) -> list[dict]:
    """The rows the command line writes for ``path``.

    Run on a copy: the command also writes its CSV files beside the model.
    """
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "bom.json"
        copy = shutil.copy(path, tmp)
        subprocess.run(
            [sys.executable, "-m", "step2forge.step_bom", copy, "--json", str(out)],
            check=True,
            capture_output=True,
        )
        return json.loads(out.read_text())["rows"]


# ── rendering ──────────────────────────────────────────────────────────


@dataclass
class Picture:
    png: bytes
    width: int
    height: int
    scale: float
    origin: np.ndarray
    right: np.ndarray
    up: np.ndarray
    toward: np.ndarray  # the direction the camera looks along
    owner: np.ndarray  # instance index per pixel, -1 for none
    depth: np.ndarray  # distance along ``toward`` of what shows per pixel (px), inf for none

    def place(self, point) -> tuple[float, float]:
        """Where a point of the model (mm) falls on the picture (px)."""
        p = np.asarray(point, dtype=float)
        return (
            float((p @ self.right - self.origin[0]) * self.scale),
            float((self.origin[1] - p @ self.up) * self.scale),
        )

    def shows(self, point, slack: float = 6.0) -> bool:
        """Whether nothing of the model stands in front of a point of it."""
        x, y = (int(c) for c in self.place(point))
        if not (0 <= x < self.width and 0 <= y < self.height):
            return False
        return float(np.asarray(point) @ self.toward) * self.scale <= self.depth[y, x] + slack

    def anchor(self, instance: int) -> tuple[float, float]:
        """A visible pixel of an instance, the one nearest the middle of what shows."""
        ys, xs = np.nonzero(self.owner == instance)
        best = np.argmin((xs - xs.mean()) ** 2 + (ys - ys.mean()) ** 2)
        return float(xs[best]), float(ys[best])


def _png(image: np.ndarray) -> bytes:
    data = (np.clip(image, 0, 1) * 255 + 0.5).astype(np.uint8)
    height, width, _ = data.shape
    raw = b"".join(b"\x00" + data[y].tobytes() for y in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
        )

    head = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _spread(depth: np.ndarray, reach: int) -> np.ndarray:
    """The farthest depth within ``reach`` pixels: an edge lies on its surface,
    so it is compared with its neighbourhood, not with one pixel."""
    padded = np.pad(depth, reach, constant_values=np.inf)
    out = depth.copy()
    h, w = depth.shape
    for dy in range(2 * reach + 1):
        for dx in range(2 * reach + 1):
            np.maximum(out, padded[dy : dy + h, dx : dx + w], out=out)
    return out


def _stamp(colour, alpha, xs, ys, value, opacity, radius) -> None:
    h, w = alpha.shape
    reach = math.ceil(radius)
    for dy in range(-reach, reach + 1):
        for dx in range(-reach, reach + 1):
            if dx * dx + dy * dy > radius * radius + 0.5:
                continue
            x, y = xs + dx, ys + dy
            ok = (x >= 0) & (x < w) & (y >= 0) & (y < h)
            colour[y[ok], x[ok]] = value[ok] if getattr(value, "ndim", 1) == 2 else value
            alpha[y[ok], x[ok]] = np.maximum(alpha[y[ok], x[ok]], opacity)


def render(
    instances: list[Instance],
    toward,
    width: int,
    height: int,
    *,
    tints: list[str] | None = None,
    show_holes: bool = False,
    dashed: bool = True,
    margin: float = 0.08,
    upward=(0.0, 0.0, 1.0),
) -> Picture:
    """``upward`` is the model direction that points up the page: (0, 0, -1)
    shows a part turned over, lit as it would be lying on its back."""
    toward = unit(toward)
    right = unit(np.cross(toward, upward))
    up = np.cross(right, toward)
    light = unit(-0.62 * toward + 0.62 * up - 0.48 * right)

    placed = []
    for instance in instances:
        m = instance.matrix
        for solid in instance.part.solids:
            placed.append(
                (instance, solid, solid.verts @ m[:3, :3].T + m[:3, 3], solid.normals @ m[:3, :3].T)
            )
    cloud = np.vstack([p[2] for p in placed])
    sx, sy = cloud @ right, cloud @ up
    scale = min(
        width * (1 - 2 * margin) / (sx.max() - sx.min()),
        height * (1 - 2 * margin) / (sy.max() - sy.min()),
    )
    origin = np.array(
        [
            (sx.max() + sx.min()) / 2 - width / (2 * scale),
            (sy.max() + sy.min()) / 2 + height / (2 * scale),
        ]
    )
    big = scale * SS
    w, h = width * SS, height * SS

    def screen(points):
        return (
            (points @ right - origin[0]) * big,
            (origin[1] - points @ up) * big,
            (points @ toward) * big,
        )

    depth = np.full((h, w), np.inf)
    face_id = np.full((h, w), -1, dtype=np.int32)
    normal = np.zeros((h, w, 3))
    base_colour: list[np.ndarray] = []
    owner_of: list[int] = []
    index_of = {id(inst): i for i, inst in enumerate(instances)}
    part_order: dict[str, int] = {}
    bright: list[bool] = []
    for instance, solid, world, world_normals in placed:
        tint = BODY
        if tints is not None:
            tint = tints[part_order.setdefault(instance.part.name, len(part_order)) % len(tints)]
        colours = [rgb(tint)] * solid.n_faces
        marked = [False] * solid.n_faces
        if show_holes:
            for hole in solid.holes:
                for f in hole.faces:
                    colours[f] = rgb(GROUP_COLOURS[hole.group % len(GROUP_COLOURS)])
                    marked[f] = True
        for f, (colour, keeps) in solid.paint.items():
            colours[f] = rgb(colour)
            marked[f] = keeps
        bright.extend(marked)
        start = len(base_colour)
        base_colour.extend(colours)
        owner_of.extend([index_of[id(instance)]] * solid.n_faces)
        xs, ys, zs = screen(world)
        for t, (i0, i1, i2) in enumerate(solid.tris):
            x0, y0, x1, y1, x2, y2 = xs[i0], ys[i0], xs[i1], ys[i1], xs[i2], ys[i2]
            area = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
            if abs(area) < 1e-9:
                continue
            left, top = max(int(min(x0, x1, x2)), 0), max(int(min(y0, y1, y2)), 0)
            rightmost, bottom = min(int(max(x0, x1, x2)), w - 1), min(int(max(y0, y1, y2)), h - 1)
            if left > rightmost or top > bottom:
                continue
            px = np.arange(left, rightmost + 1) + 0.5
            py = (np.arange(top, bottom + 1) + 0.5)[:, None]
            w0 = ((x1 - px) * (y2 - py) - (x2 - px) * (y1 - py)) / area
            w1 = ((x2 - px) * (y0 - py) - (x0 - px) * (y2 - py)) / area
            w2 = 1.0 - w0 - w1
            z = w0 * zs[i0] + w1 * zs[i1] + w2 * zs[i2]
            window = depth[top : bottom + 1, left : rightmost + 1]
            inside = (w0 >= -1e-6) & (w1 >= -1e-6) & (w2 >= -1e-6) & (z < window)
            if not inside.any():
                continue
            window[inside] = z[inside]
            face_id[top : bottom + 1, left : rightmost + 1][inside] = start + solid.tri_face[t]
            n = (
                w0[..., None] * world_normals[i0]
                + w1[..., None] * world_normals[i1]
                + w2[..., None] * world_normals[i2]
            )
            normal[top : bottom + 1, left : rightmost + 1][inside] = n[inside]

    solid_pixels = face_id >= 0
    palette = np.array(base_colour)
    length = np.linalg.norm(normal, axis=2, keepdims=True)
    n = normal / np.where(length > 0, length, 1.0)
    n = np.where((n @ toward)[..., None] > 0, -n, n)
    lit = np.clip(n @ light, 0.0, 1.0)
    # A bore is in its own shadow; its colour is the point, so it keeps it.
    glow = np.array([*bright, False])[face_id]
    shade = np.where(glow, 0.8 + 0.2 * lit, 0.46 + 0.54 * lit)
    image = np.zeros((h, w, 4))
    image[..., :3][solid_pixels] = palette[face_id[solid_pixels]] * shade[solid_pixels][:, None]
    image[..., 3] = solid_pixels

    # The model's own edges, tested against the depth buffer; a hole's edges
    # that fall behind a surface are drawn dashed, as on a drawing.
    far = _spread(depth, 2)
    ink = np.zeros((h, w, 3))
    ink_alpha = np.zeros((h, w))
    hidden = np.zeros((h, w, 3))
    hidden_alpha = np.zeros((h, w))
    dark = np.array(LINE)
    for instance, solid, _world, _normals in placed:
        m = instance.matrix
        hole_face = {f: hole.group for hole in solid.holes for f in hole.faces}
        for line, touching, smooth in solid.edges:
            xs, ys, zs = screen(line @ m[:3, :3].T + m[:3, 3])
            run = np.concatenate([[0.0], np.cumsum(np.hypot(np.diff(xs), np.diff(ys)))])
            if run[-1] < 1e-6:
                continue
            at = np.arange(0.0, run[-1], 0.7)
            x = np.interp(at, run, xs).astype(int)
            y = np.interp(at, run, ys).astype(int)
            z = np.interp(at, run, zs)
            ok = (x >= 0) & (x < w) & (y >= 0) & (y < h)
            x, y, z, at = x[ok], y[ok], z[ok], at[ok]
            seen = z <= far[y, x] + 2.0 * SS
            weight, opacity = (0.55 * SS, 0.28) if smooth else (0.62 * SS, 0.92)
            _stamp(ink, ink_alpha, x[seen], y[seen], dark, opacity, weight)
            groups = [hole_face[f] for f in touching if f in hole_face]
            if show_holes and dashed and groups:
                dashes = ~seen & ((at % (9.0 * SS)) < 5.0 * SS)
                tone = rgb(GROUP_COLOURS[groups[0] % len(GROUP_COLOURS)]) * 0.62
                _stamp(hidden, hidden_alpha, x[dashes], y[dashes], tone, 0.9, 0.5 * SS)

    # An outline where the part ends or steps back, which no edge marks on a
    # cylinder seen from the side.
    outline = np.zeros((h, w), dtype=bool)
    with np.errstate(invalid="ignore"):
        for axis, step in ((0, 1), (0, -1), (1, 1), (1, -1)):
            other = np.roll(depth, step, axis=axis)
            outline |= solid_pixels & (other - depth > 5.0 * SS)
    oy, ox = np.nonzero(outline)
    _stamp(ink, ink_alpha, ox, oy, dark, 0.92, 0.5 * SS)

    for layer, alpha in ((hidden, hidden_alpha), (ink, ink_alpha)):
        a = (alpha * solid_pixels)[..., None]
        image[..., :3] = image[..., :3] * (1 - a) + layer * a

    small = image.reshape(height, SS, width, SS, 4)
    alpha = small[..., 3].mean(axis=(1, 3))
    colour = (small[..., :3] * small[..., 3:4]).mean(axis=(1, 3)) / np.maximum(alpha, 1e-6)[
        ..., None
    ]
    owners = np.array(owner_of + [-1])
    owner = owners[face_id[SS // 2 :: SS, SS // 2 :: SS]]
    return Picture(
        _png(np.dstack([colour, alpha])),
        width,
        height,
        scale,
        origin,
        right,
        up,
        toward,
        owner,
        depth[SS // 2 :: SS, SS // 2 :: SS] / SS,
    )


# ── SVG ────────────────────────────────────────────────────────────────


class Sheet:
    def __init__(self, width: int, height: int, title: str) -> None:
        self.width, self.height = width, height
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            f'viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
            f'aria-label="{title}">',
            f"<title>{title}</title>",
            f'<rect width="{width}" height="{height}" rx="18" fill="{CARD}"/>',
        ]

    def add(self, markup: str) -> None:
        self.parts.append(markup)

    def picture(self, picture: Picture, x: float, y: float) -> None:
        data = base64.b64encode(picture.png).decode("ascii")
        self.add(
            f'<image x="{x}" y="{y}" width="{picture.width}" height="{picture.height}" '
            f'xlink:href="data:image/png;base64,{data}" href="data:image/png;base64,{data}"/>'
        )

    def text(self, x, y, words, *, size=15, fill=TEXT, family=SANS, weight=400, anchor="start"):
        self.add(
            f'<text x="{x:.1f}" y="{y:.1f}" font-family="{family}" font-size="{size}" '
            f'font-weight="{weight}" fill="{fill}" text-anchor="{anchor}">{words}</text>'
        )

    def rule(self, x1, y1, x2, y2, colour=RULE, width=1.0) -> None:
        self.add(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{colour}" stroke-width="{width}"/>'
        )

    def save(self, name: str) -> None:
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / name).write_text("\n".join([*self.parts, "</svg>"]) + "\n", encoding="utf-8")
        print(f"wrote docs/images/{name}")


def _heading(sheet: Sheet, x: float, label: str, detail: str) -> None:
    sheet.text(x, 46, label, size=13, fill=AMBER, weight=700, family=MONO)
    sheet.text(x, 70, detail, size=15, fill=MUTED)


def _credit(sheet: Sheet, words: str) -> None:
    sheet.text(32, sheet.height - 22, words, size=12, fill=MUTED)
    sheet.text(
        sheet.width - 32,
        sheet.height - 22,
        "step2forge · LoopForge Lab",
        size=12,
        fill=MUTED,
        anchor="end",
    )


def _minus(label: str) -> str:
    return label.replace("-", "−")


def _number(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


# ── the figures ────────────────────────────────────────────────────────


def hero() -> None:
    """The bearing block with its parts numbered, beside its bill of materials."""
    path = ROOT / "models" / "hero_assembly_mm.step"
    instances = read_model(path)
    rows = bill_of_materials(path)
    sheet = Sheet(1280, 600, "A STEP assembly and the bill of materials step2forge reads from it")
    picture = render(instances, (-0.52, 0.62, -0.58), 640, 440, tints=PART_TINTS)
    left, top = 24, 96
    _heading(sheet, 32, "STEP IN", "models/hero_assembly_mm.step")
    sheet.picture(picture, left, top)

    order: dict[str, int] = {}
    for instance in instances:
        order.setdefault(instance.part.name, len(order))
    first = {
        name: next(i for i, n in enumerate(instances) if n.part.name == name) for name in order
    }
    middle = np.array([picture.width / 2, picture.height / 2])
    ys, xs = np.nonzero(picture.owner >= 0)
    reach = max(xs.max() - xs.min(), ys.max() - ys.min())
    for name, number in order.items():
        ax, ay = picture.anchor(first[name])
        out = np.array([ax, ay]) - middle
        out = out / (np.linalg.norm(out) or 1.0)
        spot = np.array([ax, ay])
        for _ in range(int(reach)):
            spot = spot + out * 4
            x, y = int(spot[0]), int(spot[1])
            inside = 0 <= x < picture.width and 0 <= y < picture.height
            if not inside or picture.owner[y, x] < 0:
                break
        spot = spot + out * 34
        bx, by = left + spot[0], top + spot[1]
        sheet.rule(left + ax, top + ay, bx - out[0] * 15, by - out[1] * 15, AMBER, 1.4)
        sheet.add(f'<circle cx="{left + ax:.1f}" cy="{top + ay:.1f}" r="3" fill="{AMBER}"/>')
        sheet.add(
            f'<circle cx="{bx:.1f}" cy="{by:.1f}" r="15" fill="{CARD}" stroke="{AMBER}" '
            f'stroke-width="1.6"/>'
        )
        sheet.text(bx, by + 5, number + 1, size=14, fill=AMBER, weight=700, anchor="middle")

    x0, x1 = 712, 1248
    _heading(sheet, x0, "BOM OUT", "quantities rolled up, every part measured")
    sheet.add(f'<rect x="{x0}" y="96" width="{x1 - x0}" height="440" rx="12" fill="{PANEL}"/>')
    cols = {"item": x0 + 40, "name": x0 + 74, "qty": x1 - 150, "volume": x1 - 24}
    sheet.text(cols["item"], 132, "#", size=12, fill=MUTED, weight=700, anchor="middle")
    sheet.text(cols["name"], 132, "COMPONENT", size=12, fill=MUTED, weight=700)
    sheet.text(cols["qty"], 132, "QTY", size=12, fill=MUTED, weight=700, anchor="end")
    sheet.text(cols["volume"], 132, "VOLUME cm³", size=12, fill=MUTED, weight=700, anchor="end")
    sheet.rule(x0 + 20, 146, x1 - 20, 146)
    y = 182
    for row in rows:
        name, level = row["component"], row["level"]
        indent = cols["name"] + 22 * level
        if name in order:
            tint = PART_TINTS[order[name] % len(PART_TINTS)]
            sheet.add(
                f'<circle cx="{cols["item"]}" cy="{y - 5}" r="13" fill="{tint}" '
                f'stroke="{CARD}" stroke-width="1"/>'
            )
            sheet.text(
                cols["item"], y, order[name] + 1, size=13, fill=CARD, weight=700, anchor="middle"
            )
        if level:
            sheet.add(
                f'<path d="M{indent - 14} {y - 20} V{y - 5} H{indent - 4}" fill="none" '
                f'stroke="{RULE}" stroke-width="1.4"/>'
            )
        leaf = name in order
        sheet.text(indent, y, name, size=17, weight=400 if leaf else 700)
        sheet.text(cols["qty"], y, row["quantity"], size=16, family=MONO, anchor="end")
        sheet.text(
            cols["volume"],
            y,
            f"{row['net_volume_cm3']:.3f}",
            size=16,
            family=MONO,
            anchor="end",
            fill=TEXT if leaf else MUTED,
        )
        y += 50
    _credit(sheet, "Drawn from the package's own output by tools/make_readme_graphics.py")
    sheet.save("hero.svg")


def _arrow(sheet: Sheet, tail, head, colour: str, behind: bool) -> None:
    (x1, y1), (x2, y2) = tail, head
    along = unit((x2 - x1, y2 - y1))
    across = np.array([-along[1], along[0]])
    tip = np.array([x2, y2])
    back = tip - along * 11
    a, b = back + across * 4.6, back - across * 4.6
    style = ' stroke-dasharray="5 4" opacity="0.75"' if behind else ""
    sheet.add(
        f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{back[0]:.1f}" y2="{back[1]:.1f}" '
        f'stroke="{colour}" stroke-width="2.2" stroke-linecap="round"{style}/>'
    )
    sheet.add(
        f'<path d="M{tip[0]:.1f} {tip[1]:.1f} L{a[0]:.1f} {a[1]:.1f} L{b[0]:.1f} {b[1]:.1f} Z" '
        f'fill="{colour}"{" opacity=" + chr(34) + "0.75" + chr(34) if behind else ""}/>'
    )


def _hole_legend(
    sheet: Sheet, groups: list[dict], x0: float, x1: float, y: float, first: int = 0
) -> None:
    cols = {"dia": x0 + 52, "qty": x0 + 222, "kind": x0 + 252, "from": x1 - 20}
    sheet.text(cols["dia"], y, "DIAMETER", size=12, fill=MUTED, weight=700)
    sheet.text(cols["qty"], y, "QTY", size=12, fill=MUTED, weight=700, anchor="end")
    sheet.text(cols["kind"], y, "DEPTH", size=12, fill=MUTED, weight=700)
    sheet.text(cols["from"], y, "TOOL FROM", size=12, fill=MUTED, weight=700, anchor="end")
    sheet.rule(x0 + 20, y + 14, x1 - 20, y + 14)
    y += 48
    for index, group in enumerate(groups, start=first):
        colour = GROUP_COLOURS[index % len(GROUP_COLOURS)]
        sheet.add(f'<circle cx="{x0 + 32}" cy="{y - 5}" r="8" fill="{colour}"/>')
        sheet.text(cols["dia"], y, f"Ø {_number(group['diameter_mm'])} mm", size=16, family=MONO)
        sheet.text(cols["qty"], y, f"× {group['quantity']}", size=16, family=MONO, anchor="end")
        depth = "through" if group["through"] else f"blind {_number(group['depth_mm'])} mm"
        sheet.text(cols["kind"], y, depth, size=16)
        named = [d for d in group["directions"] if d != "other"]
        if named:
            source = "  ".join(_minus(d) for d in named)
        else:
            source = (
                "(" + ", ".join(_minus(_number(c)) for c in group["direction_vectors"][0]) + ")"
            )
        sheet.text(cols["from"], y, source, size=15, family=MONO, anchor="end", fill=colour)
        y += 44


def hole_access_figure() -> None:
    """The Base Plate: each hole coloured by its group, an arrow for every side
    a tool can enter from."""
    instances = [
        i
        for i in read_model(ROOT / "models" / "hero_assembly_mm.step")
        if i.part.name == "Base Plate"
    ]
    instance = instances[0]
    sheet = Sheet(
        1280, 560, "The holes of a plate, grouped, with the sides a tool reaches them from"
    )
    picture = render([instance], (-0.42, 0.66, -0.62), 700, 380, show_holes=True, margin=0.2)
    left, top = 16, 104
    _heading(sheet, 32, "HOLES, AND WHERE A TOOL REACHES THEM", "Base Plate of the bearing block")
    sheet.picture(picture, left, top)
    m = instance.matrix
    labelled: set[tuple[int, str]] = set()
    spots: list[np.ndarray] = []
    for solid in instance.part.solids:
        for hole in solid.holes:
            colour = GROUP_COLOURS[hole.group % len(GROUP_COLOURS)]
            ends = ((hole.high, hole.axis, hole.high_open), (hole.low, -hole.axis, hole.low_open))
            for end, outward, is_open in ends:
                if not is_open:
                    continue
                mouth = m[:3, :3] @ end + m[:3, 3]
                way = m[:3, :3] @ outward
                tail = np.array(picture.place(mouth + way * 52)) + (left, top)
                head = np.array(picture.place(mouth + way * 5)) + (left, top)
                behind = bool(way @ picture.toward > 0)
                _arrow(sheet, tail, head, colour, behind)
                name = hole_access.direction_label(tuple(float(c) for c in outward))
                if (hole.group, name) not in labelled:
                    labelled.add((hole.group, name))
                    away = unit(tail - head)
                    spot = tail + away * 16
                    while any(np.linalg.norm(spot - other) < 34 for other in spots):
                        spot = spot + away * 12
                    spots.append(spot)
                    sheet.text(
                        spot[0],
                        spot[1] + 5,
                        _minus(name),
                        size=14,
                        fill=colour,
                        weight=700,
                        family=MONO,
                        anchor="middle",
                    )
    x0, x1 = 760, 1248
    sheet.add(f'<rect x="{x0}" y="104" width="{x1 - x0}" height="380" rx="12" fill="{PANEL}"/>')
    sheet.text(x0 + 20, 140, "geometry.hole_groups", size=14, fill=AMBER, family=MONO, weight=700)
    _hole_legend(sheet, instance.part.groups, x0, x1, 180)
    sheet.text(x0 + 20, 400, "A through hole has two sides, a blind hole one.", size=14, fill=MUTED)
    sheet.text(x0 + 20, 424, "Dashed: the hole behind the surface, and an", size=14, fill=MUTED)
    sheet.text(x0 + 20, 446, "arrow that enters from the far side.", size=14, fill=MUTED)
    _credit(sheet, "Drawn from the package's own output by tools/make_readme_graphics.py")
    sheet.save("hole-access.svg")


def nist_figure() -> None:
    """NIST's CTC 04 from above and below, its holes coloured by group."""
    instances = read_model(ROOT / "models" / "nist_ctc_04_asme1_rd.stp")
    part = instances[0].part
    total = sum(g["quantity"] for g in part.groups)
    sheet = Sheet(
        1280, 810, f"The {total} holes of NIST test part CTC 04, in the groups step2forge reports"
    )
    _heading(
        sheet,
        32,
        f"{total} HOLES, {len(part.groups)} GROUPS",
        "NIST MBE PMI test model CTC 04, from above and turned over",
    )
    views = (
        ("from above", (-0.5, 0.55, -0.67), (0.0, 0.0, 1.0)),
        ("turned over", (-0.5, -0.55, 0.67), (0.0, 0.0, -1.0)),
    )
    for column, (label, toward, upward) in enumerate(views):
        picture = render(
            instances, toward, 600, 380, show_holes=True, dashed=False, margin=0.03, upward=upward
        )
        sheet.picture(picture, 28 + column * 624, 92)
        sheet.text(28 + column * 624 + 300, 492, label, size=13, fill=MUTED, anchor="middle")
    half = math.ceil(len(part.groups) / 2)
    panel_height = 70 + 44 * half
    sheet.add(f'<rect x="32" y="516" width="1216" height="{panel_height}" rx="12" fill="{PANEL}"/>')
    _hole_legend(sheet, part.groups[:half], 32, 632, 550)
    _hole_legend(sheet, part.groups[half:], 648, 1248, 550, first=half)
    _credit(
        sheet,
        "Test model courtesy of NIST, which has not reviewed or endorsed step2forge. "
        "Drawn by tools/make_readme_graphics.py",
    )
    sheet.save("nist-ctc04-holes.svg")


# The tool-sides figure: one colour per set of sides a hole is reached from.
SIDE_COLOURS = ["#f59e0b", "#38bdf8", "#f2766f", "#a78bfa", "#f472b6", "#fde047"]
WALL = "#b5dcc6"


def _mm(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _sides(group: dict) -> str:
    """The sides a group's holes open on, as the legend names them."""
    named = [d for d in group["directions"] if d != "other"]
    return " and ".join(_minus(d) for d in named) if named else "an angle"


def tool_sides_figure() -> None:
    """NIST's FTC 07 as someone planning its machining reads it: every hole
    coloured by the sides a tool reaches it from, and the faces of its one
    thin wall tinted, with the thickness between them."""
    [instance] = read_model(ROOT / "models" / "nist_ftc_07_asme1_rd.stp")
    part = instance.part
    [solid] = part.solids
    mm = solid.unit_cm * 10.0
    _faces, found = features.detect(solid.shape, solid.unit_cm)

    wall = min(found.walls, key=lambda w: w.thickness)
    wall_faces = {f for chain in wall.sides.values() for f in chain}
    for f in wall_faces:
        solid.paint[f] = (WALL, False)
    side_sets: dict[str, list[dict]] = {}
    for group in part.groups:
        side_sets.setdefault(_sides(group), []).append(group)
    colour_of = {name: SIDE_COLOURS[i % len(SIDE_COLOURS)] for i, name in enumerate(side_sets)}
    for mark in solid.holes:
        for f in mark.faces:
            solid.paint[f] = (colour_of[_sides(part.groups[mark.group])], True)

    total = sum(g["quantity"] for g in part.groups)
    sheet = Sheet(
        1280,
        790,
        f"The {total} holes of NIST test part FTC 07, coloured by the side a tool reaches "
        "them from, on a part with one thin wall",
    )
    _heading(
        sheet,
        32,
        f"{total} HOLES, {len(side_sets)} WAYS IN",
        "NIST MBE PMI test model FTC 07: every hole coloured by the sides a tool reaches it from",
    )
    views = (
        ("from the front", (-0.5, -0.6, -0.62), (0.0, 0.0, 1.0)),
        ("from the back, turned over", (0.5, 0.6, 0.62), (0.0, 0.0, -1.0)),
    )
    m = instance.matrix
    reach = max(np.ptp(solid.verts, axis=0))
    for column, (label, toward, upward) in enumerate(views):
        picture = render([instance], toward, 600, 380, margin=0.1, upward=upward)
        left, top = 28 + column * 624, 92
        sheet.picture(picture, left, top)
        sheet.text(left + 300, 492, label, size=13, fill=MUTED, anchor="middle")
        for mark in solid.holes:
            colour = colour_of[_sides(part.groups[mark.group])]
            ends = ((mark.high, mark.axis, mark.high_open), (mark.low, -mark.axis, mark.low_open))
            for end, outward, is_open in ends:
                way = m[:3, :3] @ outward
                if not is_open or way @ picture.toward > -0.15:
                    continue  # the other view shows the far side's arrows
                mouth = m[:3, :3] @ end + m[:3, 3]
                if not picture.shows(mouth):
                    continue
                tail = np.array(picture.place(mouth + way * reach * 0.1)) + (left, top)
                head = np.array(picture.place(mouth + way * reach * 0.012)) + (left, top)
                _arrow(sheet, tail, head, colour, False)

    rows: list[tuple[str, str, str]] = []
    for name, groups in side_sets.items():
        count = sum(g["quantity"] for g in groups)
        sizes = ", ".join(
            f"Ø {_number(g['diameter_mm'])} × {g['quantity']}"
            + ("" if g["through"] else f" blind {_number(g['depth_mm'])}")
            for g in groups
        )
        rows.append((colour_of[name], f"{count} holes from {name}", f"{sizes} mm"))
    sides = sorted(len(chain) for chain in wall.sides.values())
    rows.append(
        (
            WALL,
            f"One wall, {_mm(wall.thickness * mm)} mm thick",
            f"{sides[0]} faces on one side, {sides[1]} on the other",
        )
    )
    half = math.ceil(len(rows) / 2)
    panel_height = 36 + 44 * half
    sheet.add(f'<rect x="32" y="516" width="1216" height="{panel_height}" rx="12" fill="{PANEL}"/>')
    for index, (colour, name, detail) in enumerate(rows):
        x = 32 + 608 * (index // half)
        y = 560 + 44 * (index % half)
        swatch = f'x="{x + 22}" y="{y - 17}" width="18" height="18" rx="4"'
        sheet.add(f'<rect {swatch} fill="{colour}"/>')
        sheet.text(x + 52, y, name, size=16, weight=700)
        sheet.text(x + 52, y + 19, detail, size=13, fill=MUTED, family=MONO)
    y = 516 + panel_height + 34
    box = " × ".join(_mm(c) for c in sorted(np.ptp(solid.verts, axis=0), reverse=True))
    sheet.text(
        32,
        y,
        f"A hole reached from two sides is through, from one side blind. The part's box is "
        f"{box} mm.",
        size=14,
        fill=MUTED,
    )
    _credit(
        sheet,
        "Test model courtesy of NIST, which has not reviewed or endorsed step2forge. "
        "Drawn by tools/make_readme_graphics.py",
    )
    sheet.save("ftc07-tool-sides.svg")


def main() -> int:
    hero()
    hole_access_figure()
    nist_figure()
    tool_sides_figure()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
