"""AIS 历史数据模拟器：按航路网生成多船、多日的轨迹点 CSV（格式参照 MarineCadastre）。

输出 data/ais_YYYYMMDD.csv，每天一个文件；并人为混入脏数据（非法坐标、重复点、
位置跳变、格式错误）与三类异常行为（超速、异常停留、信号缺失），供清洗与事件判定使用。
"""
import csv
import datetime as dt
import heapq
import math
import random
from collections import defaultdict
from pathlib import Path

from geodata import AREAS, EDGES, FISHING_GROUNDS, NODES, PORTS

random.seed(20261117)
ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data"
CST = dt.timezone(dt.timedelta(hours=8))
START = dt.datetime(2026, 10, 27, 0, 0, tzinfo=CST)
END = dt.datetime(2026, 11, 17, 0, 0, tzinfo=CST)

COORD = {**NODES, **{k: (v[3], v[4]) for k, v in PORTS.items()}}
TIGHT = {"N0", "N1", "E0", "K3", "J1", "J2", "I1", "B2"}
ZONES = [(a[3], a[4]) for a in AREAS.values() if a[1] == "SPEED_ZONE"]


def nm(a, b):
    k = math.cos(math.radians((a[1] + b[1]) / 2))
    return math.hypot((a[0] - b[0]) * k, a[1] - b[1]) * 60.0


def bearing(a, b):
    k = math.cos(math.radians((a[1] + b[1]) / 2))
    return math.degrees(math.atan2((b[0] - a[0]) * k, b[1] - a[1])) % 360


def in_poly(p, poly):
    x, y = p
    inside = False
    for i in range(len(poly)):
        (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % len(poly)]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


GRAPH = defaultdict(list)
for a, b in EDGES:
    d = nm(COORD[a], COORD[b])
    GRAPH[a].append((b, d))
    GRAPH[b].append((a, d))


def shortest(a, b):
    dist, prev, pq = {a: 0.0}, {}, [(0.0, a)]
    while pq:
        d, u = heapq.heappop(pq)
        if u == b:
            break
        if d > dist.get(u, 1e18):
            continue
        for v, w in GRAPH[u]:
            # 港口只能作为起讫点，不能穿港而过
            if v != b and v in PORTS:
                continue
            if d + w < dist.get(v, 1e18):
                dist[v], prev[v] = d + w, u
                heapq.heappush(pq, (d + w, v))
    path = [b]
    while path[-1] != a:
        path.append(prev[path[-1]])
    return path[::-1]


def chaikin(pts, rounds=2):
    for _ in range(rounds):
        out = [pts[0]]
        for p, q in zip(pts, pts[1:]):
            out.append((p[0] * .75 + q[0] * .25, p[1] * .75 + q[1] * .25))
            out.append((p[0] * .25 + q[0] * .75, p[1] * .25 + q[1] * .75))
        out.append(pts[-1])
        pts = out
    return pts


class Path_:
    def __init__(self, pts):
        self.pts = pts
        self.cum = [0.0]
        for p, q in zip(pts, pts[1:]):
            self.cum.append(self.cum[-1] + nm(p, q))
        self.length = self.cum[-1]
        self.i = 0

    def at(self, s):
        s = max(0.0, min(self.length, s))
        while self.i < len(self.cum) - 2 and self.cum[self.i + 1] < s:
            self.i += 1
        a, b = self.pts[self.i], self.pts[self.i + 1]
        seg = self.cum[self.i + 1] - self.cum[self.i] or 1e-9
        f = (s - self.cum[self.i]) / seg
        return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f), bearing(a, b)


class Vessel:
    def __init__(self, mmsi, name, vtype, length, width, draft, cruise, loop, stay, imo="", call="", grounds=None):
        self.mmsi, self.name, self.vtype = mmsi, name, vtype
        self.length, self.width, self.draft, self.cruise = length, width, draft, cruise
        self.loop, self.stay, self.imo, self.call, self.grounds = loop, stay, imo, call, grounds
        self.jit = {k: (random.uniform(-.05, .05), random.uniform(-.05, .05)) for k in NODES}
        self.berth = {k: (random.uniform(-.014, .014), random.uniform(-.014, .014)) for k in PORTS}
        self.rows = []

    def berth_pos(self, port):
        c, b = COORD[port], self.berth[port]
        return (c[0] + b[0], c[1] + b[1])

    def waypoints(self, keys):
        pts = []
        for k in keys:
            if k in PORTS:
                pts.append(self.berth_pos(k))
            else:
                j, s = self.jit[k], (0.2 if k in TIGHT else 1.0)
                pts.append((COORD[k][0] + j[0] * s, COORD[k][1] + j[1] * s))
        return pts

    def emit(self, t, pos, sog, cog, status):
        if START <= t < END:
            hdg = 511 if random.random() < 0.02 else int((cog + random.uniform(-3, 3)) % 360)
            self.rows.append((t, pos[0], pos[1], max(0.0, sog), cog % 360, hdg, status))

    # ---- 靠港 ----
    def moor(self, t, port, hours):
        pos, end = self.berth_pos(port), t + dt.timedelta(hours=hours)
        while t < end and t < END:
            p = (pos[0] + random.gauss(0, .00015), pos[1] + random.gauss(0, .00015))
            self.emit(t, p, random.uniform(0, .2), random.uniform(0, 360), 5)
            t += dt.timedelta(minutes=15)
        return t

    # ---- 沿航路航行 ----
    def sail(self, t, pts, status=0, allow_anomaly=True):
        path = Path_(chaikin(pts))
        L, s, tick = path.length, 0.0, 0
        cruise = self.cruise * random.uniform(.94, 1.04)
        speeding = allow_anomaly and cruise > 14 and random.random() < 0.14
        gap_at = random.uniform(.25, .7) * L if allow_anomaly and L > 150 and random.random() < 0.045 else None
        gap_left = 0
        stop_at = random.uniform(.3, .7) * L if allow_anomaly and L > 200 and self.vtype != 30 and random.random() < 0.03 else None
        stop_left = 0
        drift = (0.0, 0.0)
        while s < L and t < END:
            pos, brg = path.at(s)
            pos = (pos[0] + drift[0], pos[1] + drift[1])
            v = cruise + 0.6 * math.sin(tick / 47.0) + random.gauss(0, .15)
            edge = min(s, L - s)
            if edge < 6:
                v = min(v, 3.5 + edge * 1.8)
            if not speeding:
                for limit, poly in ZONES:
                    if in_poly(pos, poly):
                        v = min(v, limit - 1.2 + random.gauss(0, .3))
            if stop_at is not None and s >= stop_at:
                stop_at, stop_left = None, int(random.uniform(5.5, 11) * 60)
            if stop_left > 0:
                stop_left -= 1
                v = random.uniform(.05, .35)
                drift = (drift[0] + random.gauss(0, .00004), drift[1] + random.gauss(0, .00004))
            if gap_at is not None and s >= gap_at:
                gap_at, gap_left = None, int(random.uniform(80, 260))
            if gap_left > 0:
                gap_left -= 1
            elif tick % 3 == 0:
                st = 1 if stop_left > 0 and status == 0 else status
                self.emit(t, pos, v, brg + random.gauss(0, 1.2), st)
            s += max(v, .05) / 60.0
            t += dt.timedelta(minutes=1)
            tick += 1
        return t

    # ---- 渔场作业：随机游走 ----
    def fish(self, t, center, hours):
        pos, hdg = center, random.uniform(0, 360)
        for i in range(int(hours * 60)):
            if t >= END:
                break
            if nm(pos, center) > 16:
                hdg = bearing(pos, center) + random.uniform(-25, 25)
            else:
                hdg += random.gauss(0, 7)
            v = max(.6, random.gauss(3.1, .7))
            k = math.cos(math.radians(pos[1]))
            pos = (pos[0] + math.sin(math.radians(hdg)) * v / 3600 / k,
                   pos[1] + math.cos(math.radians(hdg)) * v / 3600)
            if i % 4 == 0:
                self.emit(t, pos, v, hdg, 7)
            t += dt.timedelta(minutes=1)
        return t, pos

    def run(self):
        idx = random.randrange(len(self.loop))
        port = self.loop[idx]
        t = START - dt.timedelta(hours=random.uniform(0, self.stay[1]))
        while t < END:
            t = self.moor(t, port, random.uniform(*self.stay))
            if t >= END:
                break
            if self.grounds:
                name, entry = random.choice(self.grounds)
                g = FISHING_GROUNDS[name]
                g = (g[0] + random.uniform(-.25, .25), g[1] + random.uniform(-.25, .25))
                keys = shortest(port, entry)
                t = self.sail(t, self.waypoints(keys) + [g], allow_anomaly=False)
                t, pos = self.fish(t, g, random.uniform(22, 70))
                t = self.sail(t, [pos] + self.waypoints(keys[::-1]), allow_anomaly=False)
            else:
                idx = (idx + 1) % len(self.loop)
                nxt = self.loop[idx]
                t = self.sail(t, self.waypoints(shortest(port, nxt)))
                port = nxt


# --------------------------------------------------------------------- 船队
MIDS = {"CN": [412, 413, 414], "HK": [477], "PA": [351, 352, 353, 354], "LR": [636], "SG": [563, 564],
        "KR": [440, 441], "JP": [431, 432], "MH": [538], "TW": [416]}
_used = set()


def mmsi(cc):
    while True:
        m = f"{random.choice(MIDS[cc])}{random.randrange(100000, 999999)}"
        if m not in _used:
            _used.add(m)
            return m


def imo():
    return f"IMO9{random.randrange(100000, 999999)}"


def call(cc):
    pre = {"CN": "B", "HK": "VR", "PA": "3E", "LR": "D5", "SG": "9V", "KR": "DS", "JP": "7J", "MH": "V7", "TW": "BN"}[cc]
    return pre + "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(2)) + str(random.randrange(2, 9))


FLEET = []


def add(cc, name, vtype, dims, cruise, loop, stay, grounds=None, merchant=True):
    L = random.uniform(*dims)
    FLEET.append(Vessel(mmsi(cc), name, vtype, round(L), round(L / random.uniform(6.2, 7.4), 1),
                        round(L / random.uniform(22, 30) + 1.5, 1), cruise, loop, stay,
                        imo() if merchant else "", call(cc), grounds))


CONTAINER = [
    ("CN", "XIN DONG HAI", ["CNSHA", "CNNGB", "CNXMN", "CNYTN", "HKHKG"]),
    ("CN", "XIN YANG SHAN", ["CNSHA", "CNTAO", "CNTXG", "CNDLC"]),
    ("CN", "ZHONG YUAN XING CHEN", ["CNSHA", "KRPUS", "JPFUK"]),
    ("CN", "HAI FENG NING BO", ["CNNGB", "TWKHH", "HKHKG", "CNXMN"]),
    ("HK", "ORIENT PEARL", ["HKHKG", "CNYTN", "CNSHA", "KRPUS"]),
    ("HK", "VICTORIA HARMONY", ["HKHKG", "TWKHH", "CNNGB", "CNSHA"]),
    ("PA", "PACIFIC VOYAGER", ["CNSHA", "CNNGB", "CNYTN"]),
    ("PA", "EASTERN GLORY", ["CNTAO", "CNSHA", "CNXMN", "HKHKG"]),
    ("LR", "NORTHERN SPIRIT", ["CNDLC", "CNTAO", "KRPUS", "CNSHA"]),
    ("LR", "ATLANTIC BRIDGE", ["CNYTN", "CNXMN", "CNNGB", "CNTAO"]),
    ("SG", "STRAITS FORTUNE", ["HKHKG", "CNXMN", "CNSHA"]),
    ("SG", "MERLION EXPRESS", ["CNYTN", "TWKHH", "CNSHA", "CNTXG"]),
    ("KR", "HANBADA BUSAN", ["KRPUS", "CNSHA", "CNNGB"]),
    ("KR", "SEOUL TRADER", ["KRINC", "CNTAO", "CNDLC", "CNTXG"]),
    ("JP", "HAKATA MARU", ["JPFUK", "KRPUS", "CNTAO", "CNSHA"]),
    ("MH", "CORAL HORIZON", ["CNSHA", "CNFOC", "CNXMN", "CNYTN"]),
    ("TW", "FORMOSA LIBERTY", ["TWKHH", "CNXMN", "CNFOC", "CNNGB"]),
    ("CN", "MIN TAI YI HAO", ["CNFOC", "TWKHH", "CNXMN"]),
    ("CN", "BO HAI ZHI XING", ["CNTXG", "CNDLC", "CNTAO", "CNLYG"]),
    ("CN", "ZHE HAI 518", ["CNNGB", "CNWNZ", "CNFOC", "CNXMN"]),
]
for cc, name, loop in CONTAINER:
    add(cc, name, 70, (170, 366), random.uniform(15, 20.5), loop, (8, 20))

BULK = [
    ("CN", "CHANG HANG HAI 16", ["CNTXG", "CNSHA", "CNWNZ"]),
    ("CN", "JIN HAI HUI", ["CNDLC", "CNLYG", "CNNGB"]),
    ("CN", "HUA SHENG 9", ["CNLYG", "CNSHA", "CNFOC"]),
    ("CN", "YUE HAI TIE 3", ["CNYTN", "CNXMN", "CNWNZ", "CNNGB"]),
    ("CN", "LU HAI SHUN", ["CNTAO", "CNLYG", "CNSHA"]),
    ("PA", "GOLDEN CRANE", ["CNTAO", "CNNGB", "TWKHH"]),
    ("LR", "IRON MONARCH", ["CNDLC", "CNTAO", "CNNGB", "CNYTN"]),
    ("MH", "OCEAN HARVEST", ["CNTXG", "KRINC", "CNLYG"]),
    ("CN", "SU HAI 208", ["CNLYG", "CNTAO", "CNDLC"]),
    ("CN", "DONG FANG HONG 7", ["CNSHA", "CNWNZ", "CNXMN"]),
]
for cc, name, loop in BULK:
    add(cc, name, 70, (110, 229), random.uniform(10.5, 13.5), loop, (16, 38))

TANKER = [
    ("CN", "LIAN HUA HU", ["CNDLC", "CNNGB"]),
    ("CN", "BAI LU ZHOU", ["CNTAO", "CNXMN", "CNYTN"]),
    ("CN", "DA QING 435", ["CNDLC", "CNTXG", "CNTAO"]),
    ("CN", "NING HUA 417", ["CNNGB", "CNWNZ", "CNFOC"]),
    ("SG", "SILVER DOLPHIN", ["CNNGB", "HKHKG", "TWKHH"]),
    ("PA", "CRYSTAL TIDE", ["CNTAO", "KRPUS", "CNSHA"]),
    ("LR", "POLAR AURORA", ["CNYTN", "CNNGB", "CNDLC"]),
    ("MH", "JADE FALCON", ["CNXMN", "CNSHA", "CNTXG"]),
    ("HK", "LANTAU ENERGY", ["HKHKG", "CNXMN", "CNNGB"]),
]
for cc, name, loop in TANKER:
    add(cc, name, 80, (120, 274), random.uniform(11, 14.5), loop, (14, 30))

FERRY = [
    ("CN", "XIN JIAN ZHEN", ["CNSHA", "JPFUK"], 20.5),
    ("KR", "NEW GOLDEN BRIDGE", ["CNTAO", "KRINC"], 19.5),
    ("CN", "BO HAI MING ZHU", ["CNDLC", "CNTXG"], 18.0),
    ("CN", "HE XIE YUN GANG", ["CNLYG", "KRINC"], 18.5),
]
for cc, name, loop, sp in FERRY:
    add(cc, name, 60, (140, 196), sp, loop, (5, 9))

FISH = [("CNZOS", "ZHE PU YU", [("舟山渔场", "E2"), ("长江口渔场", "E1"), ("鱼山渔场", "E2")], 5),
        ("CNWNZ", "ZHE RUI YU", [("温台渔场", "E3"), ("鱼山渔场", "E3")], 3),
        ("CNFOC", "MIN LIAN YU", [("闽东渔场", "E4")], 2),
        ("CNXMN", "MIN LONG YU", [("闽南渔场", "T2")], 2)]
for port, prefix, grounds, n in FISH:
    for _ in range(n):
        add("CN", f"{prefix} {random.randrange(10000, 99999)}", 30, (28, 46), random.uniform(8, 10.5),
            [port], (9, 28), grounds=grounds, merchant=False)

for name in ["HAI GANG TUO 12", "YANG SHAN TUO 6", "ZHOU GANG TUO 21"]:
    add("CN", name, 52, (32, 42), random.uniform(9, 11.5), ["CNSHA", "CNNGB", "CNZOS"], (2, 8), merchant=False)
for name in ["HAI XUN 0107", "HAI XUN 0721"]:
    add("CN", name, 55, (60, 112), random.uniform(15, 18), ["CNSHA", "CNZOS", "CNNGB"], (3, 10), merchant=False)


# --------------------------------------------------------------------- 输出
HEADER = ["MMSI", "BaseDateTime", "LAT", "LON", "SOG", "COG", "Heading", "VesselName", "IMO", "CallSign",
          "VesselType", "Status", "Length", "Width", "Draft"]


def main():
    OUT.mkdir(exist_ok=True)
    by_day = defaultdict(list)
    for v in FLEET:
        v.run()
        for (t, lon, lat, sog, cog, hdg, st) in v.rows:
            by_day[t.date()].append([
                v.mmsi, t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                f"{lat:.5f}", f"{lon:.5f}", f"{sog:.1f}", f"{cog:.1f}", hdg,
                v.name, v.imo, v.call, v.vtype, st, v.length, v.width, v.draft])
    total = dirty = 0
    for day in sorted(by_day):
        rows = sorted(by_day[day], key=lambda r: (r[1], r[0]))
        out = []
        for r in rows:
            x = random.random()
            if x < .0025:            # 非法坐标
                r = r.copy(); r[2], r[3] = random.choice([("91.00000", "181.00000"), ("0.00000", "0.00000")]); dirty += 1
            elif x < .0040:          # 位置跳变（漂移）
                r = r.copy(); r[2] = f"{float(r[2]) + random.choice([-1, 1]) * random.uniform(.8, 2):.5f}"; dirty += 1
            elif x < .0046:          # 格式错误
                r = r.copy(); r[random.choice([1, 2, 0])] = random.choice(["", "NaN?", "2026-13-40T99:00:00", "41X"]); dirty += 1
            elif x < .0055:          # 航速不可用
                r = r.copy(); r[4] = "102.3"
            out.append(r)
            if random.random() < .003:   # 重复报文
                out.append(r); dirty += 1
        with open(OUT / f"ais_{day:%Y%m%d}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(HEADER)
            w.writerows(out)
        total += len(out)
    print(f"vessels={len(FLEET)} days={len(by_day)} rows={total} dirty={dirty}")


if __name__ == "__main__":
    main()
