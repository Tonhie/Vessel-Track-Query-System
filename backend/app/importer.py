"""AIS CSV 批量导入：COPY 进暂存表 → 库内校验清洗 → 入分区表 → 按批次记录质量。"""
from typing import BinaryIO

STG_DDL = """
CREATE TEMP TABLE stg (
    mmsi text, ts text, lat text, lon text, sog text, cog text, heading text, vname text,
    imo text, callsign text, vtype text, status text, length text, width text, draft text
) ON COMMIT DROP
"""

# 类型转换 + 质量分类：FORMAT 格式错误 / COORD 坐标非法 / DUP 文件内重复 / OK
CLASSIFY = """
CREATE TEMP TABLE cls ON COMMIT DROP AS
WITH par AS (
    SELECT row_number() OVER () AS rn, btrim(mmsi) AS mmsi, try_ts(ts) AS t,
           try_num(lat) AS lat, try_num(lon) AS lon, try_num(sog) AS sog, try_num(cog) AS cog,
           try_num(heading) AS hdg, NULLIF(btrim(vname), '') AS vname, NULLIF(btrim(imo), '') AS imo,
           NULLIF(btrim(callsign), '') AS callsign, try_num(vtype) AS vtype, try_num(status) AS status,
           try_num(length) AS len, try_num(width) AS wid, try_num(draft) AS draft
      FROM stg
)
SELECT *, CASE
           WHEN COALESCE(mmsi, '') !~ '^[0-9]{9}$' OR t IS NULL OR lat IS NULL OR lon IS NULL THEN 'FORMAT'
           WHEN NOT (abs(lat) <= 90 AND abs(lon) <= 180) OR (lat = 0 AND lon = 0) THEN 'COORD'
           WHEN row_number() OVER (PARTITION BY mmsi, t ORDER BY rn) > 1 THEN 'DUP'
           ELSE 'OK' END AS cls
  FROM par
"""

# 静态信息：首次出现的 MMSI 自动建档，船旗由 MMSI 前三位（MID）推断
UPSERT_VESSEL = """
WITH latest AS (
    SELECT DISTINCT ON (mmsi) mmsi, vname, imo, callsign, vtype, len, wid, draft
      FROM cls WHERE cls = 'OK' ORDER BY mmsi, t DESC
)
INSERT INTO vessel (mmsi, imo, vessel_name, call_sign, type_code, country_code, length_m, width_m, draught_m)
SELECT l.mmsi, l.imo, COALESCE(l.vname, 'UNKNOWN ' || l.mmsi), l.callsign,
       COALESCE((SELECT type_code FROM vessel_type WHERE type_code = l.vtype::int),
                (SELECT type_code FROM vessel_type WHERE type_code = (l.vtype::int / 10) * 10), 90),
       (SELECT country_code FROM country WHERE left(l.mmsi, 3)::smallint = ANY (mids) LIMIT 1),
       NULLIF(l.len, 0), NULLIF(l.wid, 0), l.draft
  FROM latest l
ON CONFLICT (mmsi) DO NOTHING
"""

# 时序校验：与前后两点的推算航速都超过 50 kn 的孤立点，标记为 SUSPECT（位置跳变）
INSERT_POINTS = """
WITH ok AS (
    SELECT v.vessel_id, c.t, ST_SetSRID(ST_MakePoint(c.lon, c.lat), 4326) AS g, c.sog, c.cog, c.hdg, c.status
      FROM cls c JOIN vessel v USING (mmsi) WHERE c.cls = 'OK'
), w AS (
    SELECT *, lag(g) OVER x AS pg, lag(t) OVER x AS pt, lead(g) OVER x AS ng, lead(t) OVER x AS nt
      FROM ok WINDOW x AS (PARTITION BY vessel_id ORDER BY t)
)
INSERT INTO trajectory_point (vessel_id, sample_time, geom, sog, cog, heading, nav_status, quality_flag, batch_id)
SELECT vessel_id, t, g,
       CASE WHEN sog >= 0 AND sog < 102.2 THEN sog END,
       CASE WHEN cog >= 0 AND cog < 360 THEN cog END,
       CASE WHEN hdg >= 0 AND hdg < 360 THEN hdg::smallint END,
       CASE WHEN status BETWEEN 0 AND 15 THEN status::smallint END,
       CASE WHEN pg IS NOT NULL AND ng IS NOT NULL
             AND ST_DistanceSphere(pg, g) / 1852 / GREATEST(extract(epoch FROM t - pt) / 3600, 0.01) > 50
             AND ST_DistanceSphere(g, ng) / 1852 / GREATEST(extract(epoch FROM nt - t) / 3600, 0.01) > 50
            THEN 'SUSPECT' ELSE 'VALID' END,
       %s
  FROM w
ON CONFLICT (vessel_id, sample_time) DO NOTHING
"""


def import_csv(cur, stream: BinaryIO, file_name: str, user_id: int | None, finalize: bool = True) -> dict:
    """在调用方的事务内完成一个批次的导入；任何一步失败，整批不落库。"""
    cur.execute(
        """INSERT INTO import_batch (source_id, file_name, imported_by)
           VALUES ((SELECT source_id FROM receiver_source WHERE source_code = 'FILE'), %s, %s)
           RETURNING batch_id""",
        (file_name, user_id),
    )
    batch_id = cur.fetchone()["batch_id"]

    cur.execute(STG_DDL)
    with cur.copy("COPY stg FROM STDIN WITH (FORMAT csv, HEADER true)") as cp:
        while chunk := stream.read(1 << 16):
            cp.write(chunk)

    cur.execute(CLASSIFY)
    cur.execute(
        """SELECT count(*) AS total,
                  count(*) FILTER (WHERE cls = 'OK') AS ok,
                  count(*) FILTER (WHERE cls IN ('FORMAT', 'COORD')) AS invalid,
                  count(*) FILTER (WHERE cls = 'FORMAT') AS bad_format,
                  count(*) FILTER (WHERE cls = 'COORD') AS bad_coord,
                  count(*) FILTER (WHERE cls = 'DUP') AS dup,
                  min(t) FILTER (WHERE cls = 'OK') AS t_min,
                  max(t) FILTER (WHERE cls = 'OK') AS t_max
             FROM cls"""
    )
    c = cur.fetchone()
    if c["total"] == 0 or c["ok"] == 0:
        raise ValueError("文件中没有可导入的有效轨迹点")

    cur.execute(UPSERT_VESSEL)
    new_vessels = cur.rowcount
    cur.execute("SELECT ensure_partitions(%s, %s)", (c["t_min"], c["t_max"]))
    cur.execute(INSERT_POINTS, (batch_id,))
    inserted = cur.rowcount
    cur.execute(
        "SELECT count(*) AS n FROM trajectory_point WHERE batch_id = %s AND quality_flag = 'SUSPECT'", (batch_id,)
    )
    suspect = cur.fetchone()["n"]
    dup = c["dup"] + (c["ok"] - inserted)

    derived = None
    if finalize:
        cur.execute("SELECT finalize_import(%s, %s) AS r", (c["t_min"], c["t_max"]))
        derived = cur.fetchone()["r"]

    msg = f"格式错误 {c['bad_format']} · 坐标非法 {c['bad_coord']} · 重复 {dup} · 位置跳变 {suspect}"
    cur.execute(
        """UPDATE import_batch
              SET finished_at = clock_timestamp(), status = 'DONE', total_rows = %s, valid_rows = %s,
                  suspect_rows = %s, invalid_rows = %s, duplicate_rows = %s, new_vessels = %s,
                  time_min = %s, time_max = %s, message = %s
            WHERE batch_id = %s""",
        (c["total"], inserted - suspect, suspect, c["invalid"], dup, new_vessels, c["t_min"], c["t_max"], msg, batch_id),
    )
    return {
        "batch_id": batch_id, "file_name": file_name, "total_rows": c["total"], "valid_rows": inserted - suspect,
        "suspect_rows": suspect, "invalid_rows": c["invalid"], "duplicate_rows": dup,
        "new_vessels": new_vessels, "derived": derived, "t_min": c["t_min"], "t_max": c["t_max"],
    }
