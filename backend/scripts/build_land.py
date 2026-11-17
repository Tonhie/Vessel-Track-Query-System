"""把 Natural Earth 10m 陆地数据裁剪为前端离线底图 frontend/assets/land.json，并检查航路是否穿越陆地。"""
import json
import sys
from pathlib import Path

from shapely.geometry import LineString, box, shape

from geodata import EDGES, NODES, PORTS

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "runtime" / "dl"
BBOX = box(103, 14, 136, 43)

polys = []
for name in ("ne_10m_land", "ne_10m_minor_islands"):
    for f in json.load(open(SRC / f"{name}.geojson", encoding="utf-8"))["features"]:
        g = shape(f["geometry"]).intersection(BBOX)
        if g.is_empty:
            continue
        for p in getattr(g, "geoms", [g]):
            if p.geom_type == "Polygon":
                polys.append(p)

out = []
for p in polys:
    s = p.simplify(0.004)
    if s.is_empty or s.geom_type != "Polygon":
        continue
    out.append([[[round(x, 3), round(y, 3)] for x, y in ring.coords] for ring in [s.exterior, *s.interiors]])
(ROOT / "frontend" / "assets").mkdir(exist_ok=True)
json.dump(out, open(ROOT / "frontend" / "assets" / "land.json", "w"), separators=(",", ":"))
print("polygons:", len(out))

big = [p for p in polys if p.area > 0.01]
C = {**NODES, **{k: (v[3], v[4]) for k, v in PORTS.items()}}
bad = 0
for a, b in EDGES:
    line = LineString([C[a], C[b]])
    hit = sum(line.intersection(p).length for p in big if line.intersects(p))
    if hit > 0.03:
        bad += 1
        print(f"  ! {a}-{b} crosses land for {hit:.3f} deg")
for k, c in C.items():
    from shapely.geometry import Point
    if any(p.contains(Point(c)) for p in big):
        print(f"  ! {k} on land")
print("route check done, bad edges:", bad)
