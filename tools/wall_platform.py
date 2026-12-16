#!/usr/bin/env python3
"""Wall shelf for Dumm-E, generated as an STL (millimetres).

  ml/.venv/bin/python tools/wall_platform.py            # writes the STL
  ml/.venv/bin/python tools/wall_platform.py --out x.stl

Coordinates are Dumm-E's base frame: the shelf top is z = 0, the base sits
on it with its back towards the wall (-x), and the arm's 180 deg sweep faces
away from the wall. The wall surface is x = WALL_X.

WALL_X leaves 31 mm between the base's back and the wall: the shoulder
rotation plate sweeps out to x = -0.125 m, and a folded-back wrist to
-0.143 m (forward-kinematics check over the joint range). Even so, base
servo angles below ~20 deg swing the arm into the wall: limit them.

Sized from Dumm-E's base mesh: 210 x 120 mm footprint, x -113.9..96.1,
y -60.7..59.3, rotation axis at x = -53.9.

Print it lying on its back (the wall face on the bed): every face is then
vertical or at least 45 deg, so it needs no supports, and it stands 251 mm
tall (fits a Bambu A1's 256 mm). PLA or PETG, 3 walls, 15-20 % gyroid.

Lightened: 6 mm shelf and wall plate, framed ribs and windows in the wall
plate between the screw rows. A 1.5 kg arm at 3 g gives < 2 MPa in the
ribs' edges and ~35 N per top screw, far below PLA's ~20 MPa layer strength.
"""
import argparse
import os
import struct

import numpy as np
from manifold3d import CrossSection, JoinType, Manifold

# --- base footprint (from meshes/base.STL, scaled to real size) ---
BASE_X = (-113.9, 96.1)
BASE_Y = (-60.7, 59.3)
GAP = 2.0                       # clearance around the base

# --- shelf ---
WALL_X = -145.0                 # wall surface
PLATE_T = 6.0                   # wall plate thickness (fits the countersinks)
PLATE_IN = WALL_X + PLATE_T     # inner face of the wall plate (-139)
FRONT_X = 106.0                 # shelf front edge
HALF_W = 75.0                   # shelf is 150 mm wide
SHELF_T = 6.0
PLATE_BOTTOM = -150.0           # plate reaches 150 mm below the shelf top
PLATE_TOP = 15.0                # and 15 mm above it
LIP_H = 8.0                     # side/front lip height
LIP_T = 3.0

# --- ribs under the shelf ---
RIB_T = 5.0
RIB_EDGE = 12.0                 # ribs are triangular frames with 12 mm edges
RIB_LEN = 170.0                 # along the shelf, from the plate
RIB_Y = (-HALF_W + RIB_T / 2, 0.0, HALF_W - RIB_T / 2)
FILLET = 12.0

# --- holes ---
WALL_SCREW_D = 5.2              # 5 mm wood screws + wall plugs
WALL_SCREW_HEAD_D = 10.5        # countersink
WALL_SCREWS = [(y, z) for y in (-50.0, 50.0) for z in (-30.0, -125.0)]
BASE_SCREW_D = 3.4              # M3 / self-tappers up into the base's walls
BASE_SCREWS = [(-84.0, -56.0), (-84.0, 55.0), (76.0, -56.0), (76.0, 55.0)]
CABLE_SLOT = ((-100.0, -60.0), (15.0, 31.0))   # x range, y range
# Windows in the wall plate between the screw rows, one each side of the
# middle rib (y range, z range).
PLATE_WINDOWS = [((9.0, 60.0), (-105.0, -48.0)), ((-60.0, -9.0), (-105.0, -48.0))]


def box(x0, x1, y0, y1, z0, z1):
    return Manifold.cube((x1 - x0, y1 - y0, z1 - z0)).translate((x0, y0, z0))


def section_xz(points):
    """2D section from (x, z) points, in the frame prism_xz extrudes."""
    return CrossSection([[(x, -z) for x, z in points]])


def prism_xz(points, y0, y1):
    """Extrude a polygon given in (x, z) (or a section) along y from y0 to y1."""
    # Extrude runs along +z; map (x, z) -> section (x, -z), then rotate so the
    # extrusion axis becomes +y.
    cs = points if isinstance(points, CrossSection) else section_xz(points)
    solid = Manifold.extrude(cs, y1 - y0).rotate((-90, 0, 0))
    return solid.translate((0, y0, 0))


def cylinder_x(d, x0, x1, y, z, d_end=None):
    """Cylinder (or cone) along +x from x0 to x1 at (y, z)."""
    r0 = d / 2
    r1 = (d_end if d_end is not None else d) / 2
    c = Manifold.cylinder(x1 - x0, r0, r1, 48)
    return c.rotate((0, 90, 0)).translate((x0, y, z))


def cylinder_z(d, z0, z1, x, y):
    return Manifold.cylinder(z1 - z0, d / 2, d / 2, 48).translate((x, y, z0))


def build():
    shelf = box(WALL_X, FRONT_X, -HALF_W, HALF_W, -SHELF_T, 0)
    plate = box(WALL_X, PLATE_IN, -HALF_W, HALF_W, PLATE_BOTTOM, PLATE_TOP)

    # Lips around the base: the sides are plain walls; the front and back
    # lips are 45 deg wedges (vertical face towards the base) so they print
    # without supports when the part lies on its wall face.
    lip_y0 = BASE_Y[0] - GAP
    lip_y1 = BASE_Y[1] + GAP
    front_in = BASE_X[1] + GAP
    back_in = BASE_X[0] - GAP
    back_out = back_in - LIP_H - LIP_T
    lips = (box(back_out, FRONT_X, lip_y0 - LIP_T, lip_y0, 0, LIP_H)
            + box(back_out, FRONT_X, lip_y1, lip_y1 + LIP_T, 0, LIP_H)
            + prism_xz([(front_in, 0), (FRONT_X, 0), (FRONT_X, LIP_H)],
                       lip_y0 - LIP_T, lip_y1 + LIP_T)
            + prism_xz([(back_out, 0), (back_in, 0), (back_in, LIP_H),
                        (back_out + LIP_H, LIP_H)],
                       lip_y0 - LIP_T, lip_y1 + LIP_T))

    # Each rib is a triangular frame: the load runs along its edges (the
    # sloped one in compression), so the middle is cut out. The cutout's top
    # edge is ~50 deg in the print orientation: no supports.
    rib_outer = section_xz([(PLATE_IN, -SHELF_T), (PLATE_IN + RIB_LEN, -SHELF_T),
                            (PLATE_IN, PLATE_BOTTOM)])
    rib_frame = rib_outer - rib_outer.offset(-RIB_EDGE, JoinType.Miter)
    ribs = Manifold()
    for yc in RIB_Y:
        ribs += prism_xz(rib_frame, yc - RIB_T / 2, yc + RIB_T / 2)
    fillet = prism_xz([(PLATE_IN, -SHELF_T), (PLATE_IN + FILLET, -SHELF_T),
                       (PLATE_IN, -SHELF_T - FILLET)], -HALF_W, HALF_W)

    body = shelf + plate + lips + ribs + fillet

    holes = Manifold()
    sink = (WALL_SCREW_HEAD_D - WALL_SCREW_D) / 2  # 90 deg countersink depth
    for y, z in WALL_SCREWS:
        holes += cylinder_x(WALL_SCREW_D, WALL_X - 1, PLATE_IN + 1, y, z)
        holes += cylinder_x(WALL_SCREW_D, PLATE_IN - sink, PLATE_IN + 0.01, y, z,
                            d_end=WALL_SCREW_HEAD_D)
        holes += cylinder_x(WALL_SCREW_HEAD_D, PLATE_IN, PLATE_IN + 30, y, z)  # driver room
    for x, y in BASE_SCREWS:
        holes += cylinder_z(BASE_SCREW_D, -SHELF_T - 1, 1, x, y)
    (cx0, cx1), (cy0, cy1) = CABLE_SLOT
    holes += box(cx0, cx1, cy0, cy1, -SHELF_T - 1, 1)
    for (wy0, wy1), (wz0, wz1) in PLATE_WINDOWS:
        holes += box(WALL_X - 1, PLATE_IN + 1, wy0, wy1, wz0, wz1)

    return body - holes


def write_stl(manifold, path):
    mesh = manifold.to_mesh()
    verts = np.asarray(mesh.vert_properties, dtype=np.float32)[:, :3]
    tris = np.asarray(mesh.tri_verts, dtype=np.int64)
    v = verts[tris]                                   # n x 3 x 3
    normals = np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0])
    normals /= np.linalg.norm(normals, axis=1, keepdims=True) + 1e-12
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"Dumm-E wall platform (mm)".ljust(80, b" "))
        f.write(struct.pack("<I", len(tris)))
        rec = np.zeros(len(tris), dtype=[("n", "<3f4"), ("v", "<9f4"), ("a", "<u2")])
        rec["n"] = normals
        rec["v"] = v.reshape(-1, 9)
        f.write(rec.tobytes())
    return len(tris)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    default_out = os.path.join(here, "..", "src", "dumme_description", "models",
                               "wall_platform", "meshes", "wall_platform.stl")
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=default_out)
    args = ap.parse_args()

    part = build()
    lo, hi = part.bounding_box()[:3], part.bounding_box()[3:]
    n = write_stl(part, args.out)
    size = np.subtract(hi, lo)
    print(f"wrote {os.path.normpath(args.out)}: {n} triangles")
    print(f"size {size[0]:.0f} x {size[1]:.0f} x {size[2]:.0f} mm (x depth, y width, z height)")
    print(f"volume {part.volume() / 1000:.0f} cm^3 (~{part.volume() / 1000 * 1.27:.0f} g solid PETG; "
          f"less with infill), genus {part.genus()}, watertight {part.status().name}")


if __name__ == "__main__":
    main()
