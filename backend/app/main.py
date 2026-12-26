"""船舶轨迹查询系统 · 服务层（FastAPI）

登录鉴权 · 参数校验 · 查询编排 · 审计日志。所有时间参数均为 Unix 秒。
"""
import json
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

import jwt
import psycopg
from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from .config import DATA_DIR, FRONTEND_DIR, TOKEN_HOURS, jwt_secret
from .db import hash_password, pool, session
from .importer import import_csv

SECRET = jwt_secret()


@asynccontextmanager
async def lifespan(_: FastAPI):
    pool.open(wait=True, timeout=15)
    yield
    pool.close()


app = FastAPI(title="船舶轨迹查询系统 API", version="1.0", lifespan=lifespan)


@app.exception_handler(psycopg.Error)
async def db_error(_: Request, exc: psycopg.Error):
    msg = getattr(getattr(exc, "diag", None), "message_primary", None) or str(exc)
    return JSONResponse(status_code=400 if isinstance(exc, psycopg.errors.RaiseException) else 500,
                        content={"detail": f"数据库错误：{msg}"})


@app.middleware("http")
async def no_stale_frontend(request: Request, call_next):
    """前端静态文件每次都向服务器校验，避免浏览器拿旧版本。"""
    response = await call_next(request)
    if not request.url.path.startswith("/api"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# ------------------------------------------------------------------ 鉴权
def current_user(request: Request) -> dict:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "未登录")
    try:
        user = jwt.decode(auth[7:], SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "登录已过期，请重新登录")
    user["ip"] = request.client.host if request.client else None
    return user


def require(perm: str):
    def dep(user: dict = Depends(current_user)) -> dict:
        if not user.get(perm):
            raise HTTPException(403, "当前角色没有此项权限")
        return user
    return dep


def audit(cur, user: dict, qtype: str, params: dict, count: int | None, t0: float) -> float:
    ms = round((time.perf_counter() - t0) * 1000, 1)
    cur.execute(
        "INSERT INTO query_log (user_id, query_type, params, result_count, elapsed_ms, client_ip) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (user["uid"], qtype, Jsonb(params), count, ms, user.get("ip")),
    )
    return ms


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=100)


@app.post("/api/auth/login")
def login(body: LoginIn, request: Request):
    with session() as cur:
        cur.execute(
            """SELECT u.user_id, u.username, u.password_hash, u.salt, u.display_name, u.org, u.is_active,
                      r.role_id, r.role_code, r.role_name, r.all_areas, r.can_import, r.can_manage, r.can_audit,
                      (SELECT COALESCE(array_agg(a.area_name ORDER BY a.area_id), '{}')
                         FROM role_area ra JOIN sea_area a USING (area_id) WHERE ra.role_id = r.role_id) AS areas
                 FROM sys_user u JOIN user_role r USING (role_id) WHERE u.username = %s""",
            (body.username.strip(),),
        )
        u = cur.fetchone()
        if not u or not u["is_active"] or hash_password(body.password, u["salt"])[0] != u["password_hash"]:
            raise HTTPException(401, "用户名或密码错误")
        cur.execute("UPDATE sys_user SET last_login = now() WHERE user_id = %s", (u["user_id"],))
        profile = {
            "uid": u["user_id"], "rid": u["role_id"], "username": u["username"], "name": u["display_name"],
            "org": u["org"], "role": u["role_code"], "role_name": u["role_name"], "all_areas": u["all_areas"],
            "areas": u["areas"], "can_import": u["can_import"], "can_manage": u["can_manage"], "can_audit": u["can_audit"],
        }
        t0 = time.perf_counter()
        audit(cur, {**profile, "ip": request.client.host if request.client else None}, "LOGIN", {}, None, t0)
    token = jwt.encode({**profile, "exp": datetime.now(timezone.utc) + timedelta(hours=TOKEN_HOURS)}, SECRET, "HS256")
    return {"token": token, "user": profile}


# ------------------------------------------------------------------ 基础元数据
@app.get("/api/meta")
def meta(user: dict = Depends(current_user)):
    with session(user) as cur:
        out = {}
        cur.execute("SELECT type_code AS code, type_name AS name, category FROM vessel_type ORDER BY 1")
        out["types"] = cur.fetchall()
        cur.execute("SELECT country_code AS code, name_cn AS name, name_en FROM country ORDER BY 1")
        out["countries"] = cur.fetchall()
        cur.execute("SELECT status_code AS code, status_name AS name FROM nav_status ORDER BY 1")
        out["nav_status"] = cur.fetchall()
        cur.execute("SELECT event_code AS code, event_name AS name, description, rule_params FROM event_type ORDER BY 1")
        out["event_types"] = cur.fetchall()
        cur.execute(
            "SELECT port_id AS id, port_code AS code, port_name AS name, name_en, country_code AS country, "
            "ST_X(geom) AS lon, ST_Y(geom) AS lat FROM port ORDER BY port_id")
        out["ports"] = cur.fetchall()
        cur.execute(
            "SELECT area_id AS id, area_code AS code, area_name AS name, area_type AS type, parent_id, "
            "speed_limit_kn AS speed_limit, ST_AsGeoJSON(geom, 4)::json -> 'coordinates' -> 0 AS ring, "
            "area_id IN (SELECT area_id FROM role_area WHERE role_id = app_role_id()) AS mine "
            "FROM sea_area ORDER BY area_id")
        out["areas"] = cur.fetchall()
        cur.execute("SELECT extract(epoch FROM min(start_time))::bigint AS t_min, "
                    "extract(epoch FROM max(end_time))::bigint AS t_max FROM track_segment")
        out["range"] = cur.fetchone()
    return out


# ------------------------------------------------------------------ 态势总览
@app.get("/api/overview")
def overview(at: int | None = None, lite: bool = False, user: dict = Depends(current_user)):
    with session(user) as cur:
        if at is None:
            cur.execute("SELECT extract(epoch FROM max(end_time))::bigint AS t FROM track_segment")
            at = cur.fetchone()["t"] or int(time.time())
        cur.execute(
            """SELECT DISTINCT ON (tp.vessel_id) tp.vessel_id AS id, v.mmsi, v.vessel_name AS name,
                      vt.type_name AS type, vt.category AS cat, v.country_code AS flag,
                      round(ST_X(tp.geom)::numeric, 5)::float AS lon, round(ST_Y(tp.geom)::numeric, 5)::float AS lat,
                      tp.sog, tp.cog, tp.nav_status AS status, extract(epoch FROM tp.sample_time)::bigint AS t
                 FROM trajectory_point tp
                 JOIN vessel v USING (vessel_id) JOIN vessel_type vt USING (type_code)
                WHERE tp.sample_time > to_timestamp(%s) - interval '45 minutes'
                  AND tp.sample_time <= to_timestamp(%s) AND tp.quality_flag = 'VALID'
                ORDER BY tp.vessel_id, tp.sample_time DESC""",
            (at, at),
        )
        vessels = cur.fetchall()
        if lite:
            return {"at": at, "vessels": vessels}
        cur.execute(
            """SELECT (SELECT count(*) FROM vessel) AS vessels,
                      (SELECT COALESCE(sum(point_count), 0) FROM track_segment) AS points,
                      (SELECT count(*) FROM track_segment) AS segments,
                      (SELECT count(*) FROM voyage) AS voyages,
                      (SELECT count(*) FROM alarm_event WHERE status = 'OPEN') AS open_events,
                      (SELECT count(*) FROM import_batch WHERE status = 'DONE') AS batches""")
        stats = cur.fetchone()
        cur.execute("SELECT to_char(seg_date, 'MM-DD') AS d, sum(point_count)::int AS n, count(*)::int AS v "
                    "FROM track_segment GROUP BY seg_date ORDER BY seg_date")
        daily = cur.fetchall()
    return {"at": at, "vessels": vessels, "stats": stats, "daily": daily}


# ------------------------------------------------------------------ 船舶资料
@app.get("/api/vessels")
def vessels(q: str = "", category: str = "", flag: str = "", limit: int = Query(200, le=500),
            user: dict = Depends(current_user)):
    with session(user) as cur:
        cur.execute(
            """SELECT v.vessel_id AS id, v.mmsi, v.imo, v.vessel_name AS name, v.call_sign, v.type_code,
                      vt.type_name AS type, vt.category AS cat, v.country_code AS flag, c.name_cn AS flag_name,
                      v.length_m, v.width_m, v.draught_m,
                      s.points, s.distance_nm, extract(epoch FROM s.last_seen)::bigint AS last_seen
                 FROM vessel v
                 JOIN vessel_type vt USING (type_code)
                 LEFT JOIN country c USING (country_code)
                 LEFT JOIN LATERAL (SELECT sum(point_count)::int AS points, round(sum(distance_nm)::numeric)::int AS distance_nm,
                                           max(end_time) AS last_seen
                                      FROM track_segment ts WHERE ts.vessel_id = v.vessel_id) s ON true
                WHERE (%(q)s = '' OR v.mmsi LIKE %(q)s || '%%' OR upper(v.vessel_name) LIKE '%%' || upper(%(q)s) || '%%'
                       OR v.imo ILIKE '%%' || %(q)s || '%%' OR v.call_sign ILIKE %(q)s || '%%')
                  AND (%(cat)s = '' OR vt.category = %(cat)s)
                  AND (%(flag)s = '' OR v.country_code = %(flag)s)
                ORDER BY v.vessel_name LIMIT %(limit)s""",
            {"q": q.strip(), "cat": category, "flag": flag, "limit": limit},
        )
        return cur.fetchall()


@app.get("/api/vessels/{vessel_id}")
def vessel_detail(vessel_id: int, user: dict = Depends(current_user)):
    with session(user) as cur:
        cur.execute(
            """SELECT v.vessel_id AS id, v.mmsi, v.imo, v.vessel_name AS name, v.call_sign, v.type_code,
                      vt.type_name AS type, vt.category AS cat, v.country_code AS flag, c.name_cn AS flag_name,
                      v.length_m, v.width_m, v.draught_m,
                      extract(epoch FROM v.created_at)::bigint AS created_at,
                      extract(epoch FROM v.updated_at)::bigint AS updated_at
                 FROM vessel v JOIN vessel_type vt USING (type_code) LEFT JOIN country c USING (country_code)
                WHERE v.vessel_id = %s""", (vessel_id,))
        v = cur.fetchone()
        if not v:
            raise HTTPException(404, "船舶不存在")
        cur.execute(
            """SELECT h.vessel_name AS name, h.call_sign, vt.type_name AS type, c.name_cn AS flag_name,
                      extract(epoch FROM h.valid_from)::bigint AS valid_from,
                      extract(epoch FROM h.valid_to)::bigint AS valid_to, u.display_name AS changed_by
                 FROM vessel_profile_hist h
                 LEFT JOIN vessel_type vt USING (type_code) LEFT JOIN country c USING (country_code)
                 LEFT JOIN sys_user u ON u.user_id = h.changed_by
                WHERE h.vessel_id = %s ORDER BY h.valid_from DESC""", (vessel_id,))
        v["history"] = cur.fetchall()
        cur.execute(
            """SELECT y.voyage_id AS id, dp.port_name AS from_port, ap.port_name AS to_port, y.status,
                      extract(epoch FROM y.depart_time)::bigint AS depart, extract(epoch FROM y.arrive_time)::bigint AS arrive,
                      round(y.distance_nm::numeric, 1)::float AS distance_nm, round(y.avg_sog::numeric, 1)::float AS avg_sog
                 FROM voyage y JOIN port dp ON dp.port_id = y.depart_port_id
                 LEFT JOIN port ap ON ap.port_id = y.arrive_port_id
                WHERE y.vessel_id = %s ORDER BY y.depart_time DESC LIMIT 40""", (vessel_id,))
        v["voyages"] = cur.fetchall()
        cur.execute(
            """SELECT COALESCE(sum(point_count), 0)::int AS points, COALESCE(round(sum(distance_nm)::numeric), 0)::int AS distance_nm,
                      round(max(max_sog)::numeric, 1)::float AS max_sog, count(*)::int AS days,
                      extract(epoch FROM min(start_time))::bigint AS first_seen,
                      extract(epoch FROM max(end_time))::bigint AS last_seen
                 FROM track_segment WHERE vessel_id = %s""", (vessel_id,))
        v["stats"] = cur.fetchone()
        cur.execute("SELECT count(*)::int AS n FROM alarm_event WHERE vessel_id = %s", (vessel_id,))
        v["stats"]["events"] = cur.fetchone()["n"]
    return v


class VesselIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    call_sign: str | None = Field(None, max_length=12)
    imo: str | None = Field(None, max_length=10)
    type_code: int
    flag: str | None = Field(None, min_length=2, max_length=2)
    length_m: float | None = Field(None, gt=0, lt=500)
    width_m: float | None = Field(None, gt=0, lt=100)
    draught_m: float | None = Field(None, ge=0, lt=40)


@app.put("/api/vessels/{vessel_id}")
def vessel_update(vessel_id: int, body: VesselIn, user: dict = Depends(require("can_manage"))):
    with session(user) as cur:
        # 名称 / 呼号 / 类型 / 船旗的变更由触发器自动写入 vessel_profile_hist
        cur.execute(
            """UPDATE vessel SET vessel_name = %s, call_sign = NULLIF(%s, ''), imo = NULLIF(%s, ''), type_code = %s,
                      country_code = %s, length_m = %s, width_m = %s, draught_m = %s
                WHERE vessel_id = %s""",
            (body.name.strip().upper(), body.call_sign or "", body.imo or "", body.type_code, body.flag,
             body.length_m, body.width_m, body.draught_m, vessel_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "船舶不存在")
    return {"ok": True}


# ------------------------------------------------------------------ 轨迹查询与航迹重建
@app.get("/api/track")
def track(vessel_id: int, t1: int, t2: int, max_points: int = Query(3000, ge=100, le=20000),
          user: dict = Depends(current_user)):
    if t2 <= t1:
        raise HTTPException(422, "结束时间必须晚于开始时间")
    t0 = time.perf_counter()
    with session(user) as cur:
        cur.execute(
            """WITH p AS (
                   SELECT sample_time, geom, sog, cog,
                          row_number() OVER (ORDER BY sample_time) AS rn, count(*) OVER () AS n
                     FROM trajectory_point
                    WHERE vessel_id = %(v)s AND sample_time >= to_timestamp(%(t1)s) AND sample_time < to_timestamp(%(t2)s)
                      AND quality_flag = 'VALID')
               SELECT extract(epoch FROM sample_time)::bigint AS t, round(ST_X(geom)::numeric, 5)::float AS lon,
                      round(ST_Y(geom)::numeric, 5)::float AS lat, round(sog::numeric, 1)::float AS sog,
                      round(cog::numeric)::int AS cog
                 FROM p
                WHERE n <= %(m)s OR (rn - 1) %% ceil(n::numeric / %(m)s)::int = 0 OR rn = n
                ORDER BY sample_time""",
            {"v": vessel_id, "t1": t1, "t2": t2, "m": max_points})
        points = [[r["t"], r["lon"], r["lat"], r["sog"], r["cog"]] for r in cur.fetchall()]
        # 航迹重建：ST_MakeLine 按采样时间连线，球面长度换算海里
        cur.execute(
            """SELECT count(*)::int AS points,
                      round((ST_Length(ST_MakeLine(geom ORDER BY sample_time)::geography) / 1852)::numeric, 1)::float AS distance_nm,
                      round(avg(sog) FILTER (WHERE sog > 1)::numeric, 1)::float AS avg_sog,
                      round(max(sog)::numeric, 1)::float AS max_sog,
                      extract(epoch FROM min(sample_time))::bigint AS t_first,
                      extract(epoch FROM max(sample_time))::bigint AS t_last
                 FROM trajectory_point
                WHERE vessel_id = %s AND sample_time >= to_timestamp(%s) AND sample_time < to_timestamp(%s)
                  AND quality_flag = 'VALID'""", (vessel_id, t1, t2))
        stats = cur.fetchone()
        cur.execute(
            """SELECT extract(epoch FROM sample_time)::bigint AS t, ST_X(geom) AS lon, ST_Y(geom) AS lat
                 FROM trajectory_point
                WHERE vessel_id = %s AND sample_time >= to_timestamp(%s) AND sample_time < to_timestamp(%s)
                  AND quality_flag = 'SUSPECT' ORDER BY sample_time LIMIT 500""", (vessel_id, t1, t2))
        suspect = cur.fetchall()
        cur.execute(
            """SELECT y.voyage_id AS id, dp.port_name AS from_port, ap.port_name AS to_port, y.status,
                      extract(epoch FROM y.depart_time)::bigint AS depart, extract(epoch FROM y.arrive_time)::bigint AS arrive,
                      round(y.distance_nm::numeric, 1)::float AS distance_nm
                 FROM voyage y JOIN port dp ON dp.port_id = y.depart_port_id
                 LEFT JOIN port ap ON ap.port_id = y.arrive_port_id
                WHERE y.vessel_id = %s AND y.depart_time < to_timestamp(%s)
                  AND COALESCE(y.arrive_time, 'infinity') > to_timestamp(%s)
                ORDER BY y.depart_time""", (vessel_id, t2, t1))
        voyages = cur.fetchall()
        cur.execute(
            """SELECT e.event_id AS id, e.event_code AS code, et.event_name AS name, e.severity, e.status, e.detail,
                      extract(epoch FROM e.start_time)::bigint AS t1, extract(epoch FROM e.end_time)::bigint AS t2,
                      ST_X(e.geom) AS lon, ST_Y(e.geom) AS lat
                 FROM alarm_event e JOIN event_type et USING (event_code)
                WHERE e.vessel_id = %s AND e.start_time < to_timestamp(%s) AND e.end_time > to_timestamp(%s)
                ORDER BY e.start_time""", (vessel_id, t2, t1))
        events = cur.fetchall()
        ms = audit(cur, user, "TRACK", {"vessel_id": vessel_id, "t1": t1, "t2": t2}, stats["points"], t0)
    return {"points": points, "stats": stats, "suspect": suspect, "voyages": voyages, "events": events, "elapsed_ms": ms}


# ------------------------------------------------------------------ 区域查询
class RegionIn(BaseModel):
    shape: Literal["rect", "polygon", "circle", "area"]
    coords: list[tuple[float, float]] | None = None     # rect: 两个对角点；polygon: 顶点序列（lon, lat）
    center: tuple[float, float] | None = None
    radius_nm: float | None = Field(None, gt=0, le=600)
    area_id: int | None = None
    t1: int
    t2: int
    explain: bool = False


REGION_CORE = """
WITH cand AS (                                   -- ① 分区裁剪 ② 段级预筛：包围盒与区域相交的候选船舶
    SELECT DISTINCT vessel_id
      FROM track_segment
     WHERE seg_date BETWEEN (to_timestamp(%(t1)s) AT TIME ZONE 'Asia/Shanghai')::date
                        AND (to_timestamp(%(t2)s) AT TIME ZONE 'Asia/Shanghai')::date
       AND bbox && %(g)s::geometry
), hit AS (                                      -- ③ 点级精算：仅对候选船舶做 ST_Intersects
    SELECT tp.vessel_id, tp.sample_time, tp.geom, tp.sog
      FROM trajectory_point tp
      JOIN cand USING (vessel_id)
     WHERE tp.sample_time >= to_timestamp(%(t1)s)
       AND tp.sample_time <  to_timestamp(%(t2)s)
       AND tp.quality_flag = 'VALID'
       AND ST_Intersects(tp.geom, %(g)s::geometry)
)
"""


def region_geometry(cur, body: RegionIn) -> str:
    if body.shape == "area":
        cur.execute("SELECT geom::text AS g FROM sea_area WHERE area_id = %s", (body.area_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "海域不存在")
        return row["g"]
    if body.shape == "circle":
        if not body.center or not body.radius_nm:
            raise HTTPException(422, "圆形区域需要圆心与半径")
        cur.execute(
            "SELECT ST_Buffer(ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)::geometry::text AS g",
            (body.center[0], body.center[1], body.radius_nm * 1852))
        return cur.fetchone()["g"]
    pts = body.coords or []
    if body.shape == "rect":
        if len(pts) != 2:
            raise HTTPException(422, "矩形区域需要两个对角点")
        (x1, y1), (x2, y2) = pts
        pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    if len(pts) < 3:
        raise HTTPException(422, "多边形至少需要三个顶点")
    if any(not (-180 <= x <= 180 and -90 <= y <= 90) for x, y in pts):
        raise HTTPException(422, "坐标超出范围")
    gj = json.dumps({"type": "Polygon", "coordinates": [[*pts, pts[0]]]})
    cur.execute("SELECT ST_CollectionExtract(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), 3)::text AS g", (gj,))
    return cur.fetchone()["g"]


@app.post("/api/region")
def region(body: RegionIn, user: dict = Depends(current_user)):
    if body.t2 <= body.t1:
        raise HTTPException(422, "结束时间必须晚于开始时间")
    per_vessel = 400
    with session(user) as cur:
        g = region_geometry(cur, body)
        p = {"g": g, "t1": body.t1, "t2": body.t2, "m": per_vessel}
        t0 = time.perf_counter()
        cur.execute(
            REGION_CORE + """
            , num AS (
                SELECT *, row_number() OVER w AS rn, count(*) OVER (PARTITION BY vessel_id) AS n
                  FROM hit WINDOW w AS (PARTITION BY vessel_id ORDER BY sample_time)
            )
            SELECT vessel_id, n::int, ceil(n::numeric / %(m)s)::int AS step,
                   extract(epoch FROM sample_time)::bigint AS t,
                   round(ST_X(geom)::numeric, 5)::float AS lon, round(ST_Y(geom)::numeric, 5)::float AS lat,
                   round(sog::numeric, 1)::float AS sog
              FROM num
             WHERE n <= %(m)s OR (rn - 1) %% ceil(n::numeric / %(m)s)::int = 0 OR rn = n
             ORDER BY vessel_id, sample_time""", p)
        rows = cur.fetchall()
        query_ms = round((time.perf_counter() - t0) * 1000, 1)

        cur.execute(
            REGION_CORE + """
            SELECT h.vessel_id AS id, v.mmsi, v.vessel_name AS name, vt.type_name AS type, vt.category AS cat,
                   v.country_code AS flag, count(*)::int AS n,
                   extract(epoch FROM min(h.sample_time))::bigint AS t_in,
                   extract(epoch FROM max(h.sample_time))::bigint AS t_out,
                   round(avg(h.sog)::numeric, 1)::float AS avg_sog, round(max(h.sog)::numeric, 1)::float AS max_sog
              FROM hit h JOIN vessel v USING (vessel_id) JOIN vessel_type vt USING (type_code)
             GROUP BY h.vessel_id, v.mmsi, v.vessel_name, vt.type_name, vt.category, v.country_code
             ORDER BY min(h.sample_time)""", p)
        vessels_ = cur.fetchall()
        by_id = {v["id"]: v for v in vessels_}
        for v in vessels_:
            v["pts"], v["step"] = [], 1
        for r in rows:
            v = by_id.get(r["vessel_id"])
            if v:
                v["step"] = r["step"]
                v["pts"].append([r["t"], r["lon"], r["lat"], r["sog"]])

        cur.execute(
            """SELECT count(*)::int AS seg_total, count(*) FILTER (WHERE bbox && %(g)s::geometry)::int AS seg_cand,
                      count(DISTINCT vessel_id)::int AS vessel_total,
                      count(DISTINCT vessel_id) FILTER (WHERE bbox && %(g)s::geometry)::int AS vessel_cand
                 FROM track_segment
                WHERE seg_date BETWEEN (to_timestamp(%(t1)s) AT TIME ZONE 'Asia/Shanghai')::date
                                   AND (to_timestamp(%(t2)s) AT TIME ZONE 'Asia/Shanghai')::date""", p)
        stats = cur.fetchone()
        stats.update(vessel_hit=len(vessels_), points_hit=sum(v["n"] for v in vessels_), query_ms=query_ms)

        plan = None
        if body.explain:
            cur.execute("EXPLAIN (ANALYZE, COSTS OFF, TIMING ON, SUMMARY ON) " + REGION_CORE +
                        "SELECT vessel_id, count(*) FROM hit GROUP BY vessel_id", p)
            plan = [r["QUERY PLAN"] for r in cur.fetchall()]
            plan = [re.sub(r"'0[0-9A-F]{60,}'", "'<区域几何>'", ln) for ln in plan]

        cur.execute("SELECT ST_AsGeoJSON(%s::geometry, 5)::json AS gj", (g,))
        outline = cur.fetchone()["gj"]
        log = body.model_dump(exclude={"explain"}, exclude_none=True)
        audit(cur, user, "REGION", log, stats["points_hit"], t0)
    return {"vessels": vessels_, "stats": stats, "plan": plan, "outline": outline}


# ------------------------------------------------------------------ 异常事件
@app.get("/api/events")
def events(code: str = "", status: str = "", vessel_id: int | None = None, t1: int | None = None,
           t2: int | None = None, limit: int = Query(300, le=1000), user: dict = Depends(current_user)):
    with session(user) as cur:
        cur.execute(
            """SELECT e.event_id AS id, e.event_code AS code, et.event_name AS name, e.severity, e.status, e.detail,
                      extract(epoch FROM e.start_time)::bigint AS t1, extract(epoch FROM e.end_time)::bigint AS t2,
                      round(ST_X(e.geom)::numeric, 4)::float AS lon, round(ST_Y(e.geom)::numeric, 4)::float AS lat,
                      e.vessel_id, v.vessel_name AS vessel, v.mmsi, vt.category AS cat, vt.type_name AS type,
                      u.display_name AS handled_by, extract(epoch FROM e.handled_at)::bigint AS handled_at, e.handle_note
                 FROM alarm_event e
                 JOIN event_type et USING (event_code)
                 JOIN vessel v USING (vessel_id) JOIN vessel_type vt USING (type_code)
                 LEFT JOIN sys_user u ON u.user_id = e.handled_by
                WHERE (%(code)s = '' OR e.event_code = %(code)s)
                  AND (%(status)s = '' OR e.status = %(status)s)
                  AND (%(vid)s::int IS NULL OR e.vessel_id = %(vid)s)
                  AND (%(t1)s::bigint IS NULL OR e.end_time >= to_timestamp(%(t1)s))
                  AND (%(t2)s::bigint IS NULL OR e.start_time < to_timestamp(%(t2)s))
                ORDER BY e.start_time DESC LIMIT %(limit)s""",
            {"code": code, "status": status, "vid": vessel_id, "t1": t1, "t2": t2, "limit": limit})
        items = cur.fetchall()
        cur.execute("SELECT event_code AS code, status, count(*)::int AS n FROM alarm_event GROUP BY 1, 2")
        summary = cur.fetchall()
    return {"items": items, "summary": summary}


class HandleIn(BaseModel):
    status: Literal["HANDLED", "IGNORED", "OPEN"]
    note: str = Field("", max_length=300)


@app.post("/api/events/{event_id}/handle")
def event_handle(event_id: int, body: HandleIn, user: dict = Depends(require("can_manage"))):
    with session(user) as cur:
        cur.execute(
            """UPDATE alarm_event
                  SET status = %(s)s::varchar,
                      handled_by = CASE WHEN %(s)s::varchar = 'OPEN' THEN NULL ELSE %(u)s END,
                      handled_at = CASE WHEN %(s)s::varchar = 'OPEN' THEN NULL ELSE now() END,
                      handle_note = NULLIF(%(n)s, '')
                WHERE event_id = %(id)s""",
            {"s": body.status, "u": user["uid"], "n": body.note.strip(), "id": event_id})
        if cur.rowcount == 0:
            raise HTTPException(404, "事件不存在，或不在你的辖区内")
    return {"ok": True}


# ------------------------------------------------------------------ 数据导入与批次
FILE_RE = re.compile(r"^[\w\-.]{1,120}\.csv$")


@app.get("/api/batches")
def batches(user: dict = Depends(current_user)):
    with session(user) as cur:
        cur.execute(
            """SELECT b.batch_id AS id, b.file_name, b.status, b.total_rows, b.valid_rows, b.suspect_rows,
                      b.invalid_rows, b.duplicate_rows, b.new_vessels, b.message, s.source_name AS source,
                      u.display_name AS imported_by,
                      extract(epoch FROM b.started_at)::bigint AS started_at,
                      round(extract(epoch FROM b.finished_at - b.started_at)::numeric, 2)::float AS seconds,
                      extract(epoch FROM b.time_min)::bigint AS t_min, extract(epoch FROM b.time_max)::bigint AS t_max
                 FROM import_batch b LEFT JOIN receiver_source s USING (source_id)
                 LEFT JOIN sys_user u ON u.user_id = b.imported_by
                ORDER BY b.batch_id DESC""")
        items = cur.fetchall()
    done = {b["file_name"] for b in items if b["status"] == "DONE"}
    pending = []
    if DATA_DIR.exists():
        for f in sorted(DATA_DIR.glob("*.csv")):
            if f.name not in done:
                pending.append({"file_name": f.name, "size_kb": round(f.stat().st_size / 1024)})
    return {"items": items, "pending": pending}


def run_import(stream, file_name: str, user: dict) -> dict:
    t0 = time.perf_counter()
    try:
        with session(user) as cur:
            result = import_csv(cur, stream, file_name, user["uid"])
            result["elapsed_ms"] = audit(cur, user, "IMPORT", {"file": file_name}, result["total_rows"], t0)
            for k in ("t_min", "t_max"):
                result[k] = int(result[k].timestamp())
            return result
    except (psycopg.Error, ValueError) as exc:
        # 整批已随事务回滚；另起事务留下一条失败记录，便于追溯
        msg = getattr(getattr(exc, "diag", None), "message_primary", None) or str(exc)
        with session(user) as cur:
            cur.execute(
                "INSERT INTO import_batch (source_id, file_name, status, finished_at, message, imported_by) "
                "VALUES ((SELECT source_id FROM receiver_source WHERE source_code = 'FILE'), %s, 'FAILED', now(), %s, %s)",
                (file_name, msg[:500], user["uid"]))
        raise HTTPException(400, f"导入失败，整批未入库：{msg}")


class ImportFileIn(BaseModel):
    file_name: str


@app.post("/api/import/file")
def import_file(body: ImportFileIn, user: dict = Depends(require("can_import"))):
    if not FILE_RE.match(body.file_name):
        raise HTTPException(422, "文件名不合法")
    path = DATA_DIR / body.file_name
    if not path.is_file():
        raise HTTPException(404, "文件不存在")
    with open(path, "rb") as fh:
        return run_import(fh, body.file_name, user)


@app.post("/api/import/upload")
def import_upload(file: UploadFile = File(...), user: dict = Depends(require("can_import"))):
    name = re.sub(r"[^\w\-.]", "_", file.filename or "upload.csv")[:120]
    if not name.lower().endswith(".csv"):
        raise HTTPException(422, "仅支持 CSV 文件")
    return run_import(file.file, name, user)


@app.post("/api/batches/{batch_id}/rollback")
def batch_rollback(batch_id: int, user: dict = Depends(require("can_import"))):
    t0 = time.perf_counter()
    with session(user) as cur:
        cur.execute("SELECT rollback_batch(%s) AS n", (batch_id,))
        n = cur.fetchone()["n"]
        audit(cur, user, "ROLLBACK", {"batch_id": batch_id}, n, t0)
    return {"deleted": n}


# ------------------------------------------------------------------ 审计与系统
@app.get("/api/logs")
def logs(qtype: str = "", user_id: int | None = None, limit: int = Query(200, le=1000),
         user: dict = Depends(require("can_audit"))):
    with session(user) as cur:
        cur.execute(
            """SELECT l.log_id AS id, extract(epoch FROM l.query_time)::bigint AS t, l.query_type AS type, l.params,
                      l.result_count, l.elapsed_ms, l.client_ip, u.display_name AS user, u.username, r.role_name AS role
                 FROM query_log l JOIN sys_user u USING (user_id) JOIN user_role r USING (role_id)
                WHERE (%(t)s = '' OR l.query_type = %(t)s) AND (%(u)s::int IS NULL OR l.user_id = %(u)s)
                ORDER BY l.query_time DESC LIMIT %(n)s""", {"t": qtype, "u": user_id, "n": limit})
        items = cur.fetchall()
        cur.execute(
            """SELECT query_type AS type, count(*)::int AS n, round(avg(elapsed_ms)::numeric, 1)::float AS avg_ms,
                      round(max(elapsed_ms)::numeric, 1)::float AS max_ms
                 FROM query_log GROUP BY 1 ORDER BY 2 DESC""")
        summary = cur.fetchall()
    return {"items": items, "summary": summary}


@app.get("/api/system")
def system(user: dict = Depends(require("can_audit"))):
    with session(user) as cur:
        cur.execute(
            """SELECT r.role_id AS id, r.role_code AS code, r.role_name AS name, r.description, r.all_areas,
                      r.can_import, r.can_manage, r.can_audit,
                      (SELECT COALESCE(json_agg(a.area_name ORDER BY a.area_id), '[]')
                         FROM role_area ra JOIN sea_area a USING (area_id) WHERE ra.role_id = r.role_id) AS areas,
                      (SELECT COALESCE(json_agg(json_build_object('username', u.username, 'name', u.display_name, 'org', u.org,
                                 'last_login', extract(epoch FROM u.last_login)::bigint) ORDER BY u.user_id), '[]')
                         FROM sys_user u WHERE u.role_id = r.role_id) AS users
                 FROM user_role r ORDER BY r.role_id""")
        roles = cur.fetchall()
        cur.execute(
            """SELECT c.relname AS name, c.reltuples::bigint AS rows,
                      pg_size_pretty(pg_total_relation_size(c.oid)) AS size,
                      pg_get_expr(c.relpartbound, c.oid) AS bound
                 FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                WHERE i.inhparent = 'trajectory_point'::regclass ORDER BY c.relname""")
        partitions = cur.fetchall()
        cur.execute(
            """SELECT tablename AS tbl, indexname AS name,
                      upper(substring(indexdef FROM 'USING (\\w+)')) AS method,
                      substring(indexdef FROM '\\((.*)\\)') AS cols
                 FROM pg_indexes
                WHERE schemaname = 'public' AND tablename IN ('trajectory_point', 'track_segment', 'query_log', 'sea_area', 'vessel', 'alarm_event')
                ORDER BY tablename, indexname""")
        indexes = cur.fetchall()
        cur.execute(
            """SELECT c.relname AS name, GREATEST(c.reltuples, 0)::bigint AS rows, pg_size_pretty(pg_total_relation_size(c.oid)) AS size
                 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relispartition
                  AND c.relname <> 'spatial_ref_sys' ORDER BY c.relname""")
        tables = cur.fetchall()
        cur.execute("SELECT version() AS pg, postgis_lib_version() AS postgis")
        ver = cur.fetchone()
    return {"roles": roles, "partitions": partitions, "indexes": indexes, "tables": tables, "version": ver}


@app.get("/api/health")
def health():
    with session() as cur:
        cur.execute("SELECT 1 AS ok")
        return cur.fetchone()


app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
