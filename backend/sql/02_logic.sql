-- =====================================================================
--  库内逻辑：资料历史化触发器 · 行级安全 · 轨迹段 / 航次 / 异常事件
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. 会话上下文：应用在每个事务开头 set_config('app.user_id' / 'app.role_id')
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION app_user_id() RETURNS int LANGUAGE sql STABLE AS
$$ SELECT NULLIF(current_setting('app.user_id', true), '')::int $$;

CREATE OR REPLACE FUNCTION app_role_id() RETURNS int LANGUAGE sql STABLE AS
$$ SELECT NULLIF(current_setting('app.role_id', true), '')::int $$;

-- 当前角色的辖区几何：NULL 表示不受限；未登录上下文得到空几何（默认拒绝）
CREATE OR REPLACE FUNCTION app_scope_geom() RETURNS geometry
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
    SELECT CASE
        WHEN (SELECT all_areas FROM user_role WHERE role_id = app_role_id()) THEN NULL
        ELSE COALESCE(
            (SELECT ST_Union(sa.geom) FROM role_area ra JOIN sea_area sa USING (area_id)
              WHERE ra.role_id = app_role_id()),
            'SRID=4326;POLYGON EMPTY'::geometry)
    END
$$;

-- ---------------------------------------------------------------------
-- 2. 行级安全：轨迹点 / 轨迹段 / 异常事件 按辖区过滤
--    (SELECT app_scope_geom()) 写成子查询，使其作为 InitPlan 只计算一次
-- ---------------------------------------------------------------------
ALTER TABLE trajectory_point ENABLE ROW LEVEL SECURITY;
CREATE POLICY tp_scope_select ON trajectory_point FOR SELECT
    USING ((SELECT app_scope_geom()) IS NULL OR ST_Intersects(geom, (SELECT app_scope_geom())));
CREATE POLICY tp_insert ON trajectory_point FOR INSERT WITH CHECK (true);
CREATE POLICY tp_delete ON trajectory_point FOR DELETE USING (true);

ALTER TABLE track_segment ENABLE ROW LEVEL SECURITY;
CREATE POLICY seg_scope_select ON track_segment FOR SELECT
    USING ((SELECT app_scope_geom()) IS NULL OR ST_Intersects(track, (SELECT app_scope_geom())));

ALTER TABLE alarm_event ENABLE ROW LEVEL SECURITY;
CREATE POLICY evt_scope_select ON alarm_event FOR SELECT
    USING ((SELECT app_scope_geom()) IS NULL OR ST_Intersects(geom, (SELECT app_scope_geom())));
CREATE POLICY evt_scope_update ON alarm_event FOR UPDATE
    USING ((SELECT app_scope_geom()) IS NULL OR ST_Intersects(geom, (SELECT app_scope_geom())));

-- ---------------------------------------------------------------------
-- 3. 船舶资料历史化：关键资料变更时，把旧版本写入 vessel_profile_hist
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION trg_vessel_history() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (OLD.vessel_name, OLD.call_sign, OLD.type_code, OLD.country_code)
       IS DISTINCT FROM (NEW.vessel_name, NEW.call_sign, NEW.type_code, NEW.country_code) THEN
        INSERT INTO vessel_profile_hist
            (vessel_id, vessel_name, call_sign, type_code, country_code, valid_from, valid_to, changed_by)
        VALUES
            (OLD.vessel_id, OLD.vessel_name, OLD.call_sign, OLD.type_code, OLD.country_code,
             OLD.updated_at, now(), app_user_id());
        NEW.updated_at := now();
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER vessel_history BEFORE UPDATE ON vessel
    FOR EACH ROW EXECUTE FUNCTION trg_vessel_history();

-- 某一时刻的船舶资料（历史轨迹与“当时的资料”对应）
CREATE OR REPLACE FUNCTION vessel_profile_at(p_vessel int, p_time timestamptz)
RETURNS TABLE (vessel_name varchar, call_sign varchar, type_code smallint, country_code char(2))
LANGUAGE sql STABLE AS $$
    SELECT h.vessel_name, h.call_sign, h.type_code, h.country_code
      FROM vessel_profile_hist h
     WHERE h.vessel_id = p_vessel AND p_time >= h.valid_from AND p_time < h.valid_to
    UNION ALL
    SELECT v.vessel_name, v.call_sign, v.type_code, v.country_code
      FROM vessel v WHERE v.vessel_id = p_vessel
     LIMIT 1
$$;

-- ---------------------------------------------------------------------
-- 4. 安全转换函数（导入清洗用）：非法文本返回 NULL 而不是报错
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION try_num(t text) RETURNS double precision LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN RETURN t::double precision; EXCEPTION WHEN others THEN RETURN NULL; END $$;

CREATE OR REPLACE FUNCTION try_ts(t text) RETURNS timestamptz LANGUAGE plpgsql STABLE AS $$
BEGIN RETURN (t || '+00')::timestamptz; EXCEPTION WHEN others THEN RETURN NULL; END $$;

-- 按需创建月分区
CREATE OR REPLACE FUNCTION ensure_partitions(p_from timestamptz, p_to timestamptz) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE m date := date_trunc('month', p_from AT TIME ZONE 'Asia/Shanghai')::date; nm text;
BEGIN
    WHILE m <= (p_to AT TIME ZONE 'Asia/Shanghai')::date LOOP
        nm := 'trajectory_point_' || to_char(m, 'YYYY_MM');
        IF to_regclass(nm) IS NULL THEN
            -- 先把默认分区中属于该月的数据搬走，否则无法创建分区
            CREATE TEMP TABLE _mv ON COMMIT DROP AS
                SELECT * FROM trajectory_point_default
                 WHERE sample_time >= (m::text || '+08')::timestamptz
                   AND sample_time < ((m + interval '1 month')::date::text || '+08')::timestamptz;
            DELETE FROM trajectory_point_default d USING _mv WHERE d.point_id = _mv.point_id;
            EXECUTE format('CREATE TABLE %I PARTITION OF trajectory_point FOR VALUES FROM (%L) TO (%L)',
                           nm, m::text || '+08', (m + interval '1 month')::date::text || '+08');
            INSERT INTO trajectory_point (vessel_id, sample_time, geom, sog, cog, heading, nav_status, quality_flag, batch_id)
                SELECT vessel_id, sample_time, geom, sog, cog, heading, nav_status, quality_flag, batch_id FROM _mv;
            DROP TABLE _mv;
        END IF;
        m := (m + interval '1 month')::date;
    END LOOP;
END $$;

-- ---------------------------------------------------------------------
-- 5. 轨迹段刷新：按船按天聚合航迹线（ST_MakeLine）与包围盒
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION refresh_track_segment(p_from date, p_to date) RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE n int;
BEGIN
    DELETE FROM track_segment WHERE seg_date BETWEEN p_from AND p_to;
    INSERT INTO track_segment
        (vessel_id, seg_date, track, bbox, point_count, start_time, end_time, distance_nm, avg_sog, max_sog)
    SELECT vessel_id, d, line, ST_Expand(ST_Envelope(line), 0.002), n_pts, t0, t1,
           ST_Length(line::geography) / 1852.0, a_sog, m_sog
      FROM (SELECT vessel_id,
                   (sample_time AT TIME ZONE 'Asia/Shanghai')::date AS d,
                   ST_MakeLine(geom ORDER BY sample_time) AS line,
                   count(*) AS n_pts, min(sample_time) AS t0, max(sample_time) AS t1,
                   avg(sog) AS a_sog, max(sog) AS m_sog
              FROM trajectory_point
             WHERE sample_time >= (p_from::text || '+08')::timestamptz
               AND sample_time <  ((p_to + 1)::text || '+08')::timestamptz
               AND quality_flag = 'VALID'
             GROUP BY 1, 2
            HAVING count(*) >= 2) s;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END $$;

-- ---------------------------------------------------------------------
-- 6. 航次重建：靠港停留（间隙-孤岛法）→ 相邻两次停留之间即一个航次
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION rebuild_voyages() RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE n int;
BEGIN
    TRUNCATE voyage RESTART IDENTITY;
    WITH stop AS (
        SELECT tp.vessel_id, tp.sample_time, p.port_id
          FROM trajectory_point tp
          JOIN port p ON ST_DWithin(tp.geom, p.geom, 0.08)
         WHERE tp.sog < 1.0 AND tp.quality_flag = 'VALID'
    ), mark AS (
        SELECT *, CASE WHEN lag(port_id) OVER w IS DISTINCT FROM port_id
                         OR sample_time - lag(sample_time) OVER w > interval '3 hours'
                       THEN 1 ELSE 0 END AS is_new
          FROM stop WINDOW w AS (PARTITION BY vessel_id ORDER BY sample_time)
    ), grp AS (
        SELECT *, sum(is_new) OVER (PARTITION BY vessel_id ORDER BY sample_time) AS g FROM mark
    ), stay AS (
        SELECT vessel_id, port_id, min(sample_time) AS arr, max(sample_time) AS dep
          FROM grp GROUP BY vessel_id, port_id, g
        HAVING max(sample_time) - min(sample_time) >= interval '30 minutes'
    ), seq AS (
        SELECT *, lead(port_id) OVER w AS next_port, lead(arr) OVER w AS next_arr
          FROM stay WINDOW w AS (PARTITION BY vessel_id ORDER BY arr)
    )
    INSERT INTO voyage (vessel_id, depart_port_id, arrive_port_id, depart_time, arrive_time, status, distance_nm, avg_sog)
    SELECT s.vessel_id, s.port_id, s.next_port, s.dep, s.next_arr,
           CASE WHEN s.next_arr IS NULL THEN 'UNDERWAY' ELSE 'COMPLETED' END, d.dist, d.avg_sog
      FROM seq s
     CROSS JOIN LATERAL (
            SELECT ST_Length(ST_MakeLine(tp.geom ORDER BY tp.sample_time)::geography) / 1852.0 AS dist,
                   avg(tp.sog) FILTER (WHERE tp.sog > 1) AS avg_sog, count(*) AS n
              FROM trajectory_point tp
             WHERE tp.vessel_id = s.vessel_id AND tp.quality_flag = 'VALID'
               AND tp.sample_time >= s.dep
               AND tp.sample_time <= COALESCE(s.next_arr, 'infinity')) d
     WHERE s.next_arr IS NOT NULL OR d.n > 5
     ORDER BY s.dep;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END $$;

-- ---------------------------------------------------------------------
-- 7. 异常事件判定：超速 / 异常停留 / 信号缺失 → alarm_event
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION detect_events(p_from timestamptz, p_to timestamptz) RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
    n int; total int := 0;
    stop_hours numeric := COALESCE((SELECT (rule_params->>'min_hours')::numeric FROM event_type WHERE event_code = 'ABNORMAL_STOP'), 4);
    stop_sog   numeric := COALESCE((SELECT (rule_params->>'max_sog')::numeric   FROM event_type WHERE event_code = 'ABNORMAL_STOP'), 0.5);
    gap_min    numeric := COALESCE((SELECT (rule_params->>'min_gap_min')::numeric FROM event_type WHERE event_code = 'SIGNAL_LOSS'), 60);
    tol        numeric := COALESCE((SELECT (rule_params->>'tolerance')::numeric FROM event_type WHERE event_code = 'OVERSPEED'), 1.05);
BEGIN
    -- ① 超速：限速区内航速超过限速
    WITH hit AS (
        SELECT tp.vessel_id, tp.sample_time, tp.sog, tp.geom, sa.area_id, sa.area_name, sa.speed_limit_kn,
               lag(tp.sample_time) OVER (PARTITION BY tp.vessel_id, sa.area_id ORDER BY tp.sample_time) AS prev_t
          FROM trajectory_point tp
          JOIN sea_area sa ON sa.area_type = 'SPEED_ZONE' AND ST_Intersects(tp.geom, sa.geom)
         WHERE tp.sample_time >= p_from AND tp.sample_time < p_to
           AND tp.quality_flag = 'VALID' AND tp.sog > sa.speed_limit_kn * tol
    ), grp AS (
        SELECT *, sum(CASE WHEN prev_t IS NULL OR sample_time - prev_t > interval '20 minutes' THEN 1 ELSE 0 END)
                  OVER (PARTITION BY vessel_id, area_id ORDER BY sample_time) AS g
          FROM hit
    )
    INSERT INTO alarm_event (vessel_id, event_code, start_time, end_time, geom, severity, detail)
    SELECT vessel_id, 'OVERSPEED', min(sample_time), max(sample_time),
           (array_agg(geom ORDER BY sog DESC))[1],
           CASE WHEN max(sog) > max(speed_limit_kn) * 1.3 THEN 3 ELSE 2 END,
           jsonb_build_object('area', max(area_name), 'limit_kn', max(speed_limit_kn),
                              'max_sog', round(max(sog)::numeric, 1), 'points', count(*))
      FROM grp GROUP BY vessel_id, area_id, g HAVING count(*) >= 2
    ON CONFLICT (vessel_id, event_code, start_time) DO NOTHING;
    GET DIAGNOSTICS n = ROW_COUNT; total := total + n;

    -- ② 异常停留：港口范围以外长时间低速
    WITH pts AS (
        SELECT vessel_id, sample_time, geom, (sog < stop_sog) AS slow,
               row_number() OVER (PARTITION BY vessel_id ORDER BY sample_time)
             - row_number() OVER (PARTITION BY vessel_id, (sog < stop_sog) ORDER BY sample_time) AS g
          FROM trajectory_point
         WHERE sample_time >= p_from AND sample_time < p_to
           AND quality_flag = 'VALID' AND sog IS NOT NULL
    ), st AS (
        SELECT vessel_id, min(sample_time) AS t0, max(sample_time) AS t1,
               ST_Centroid(ST_Collect(geom)) AS c, count(*) AS n
          FROM pts WHERE slow GROUP BY vessel_id, g
        HAVING max(sample_time) - min(sample_time) >= stop_hours * interval '1 hour'
    )
    INSERT INTO alarm_event (vessel_id, event_code, start_time, end_time, geom, severity, detail)
    SELECT st.vessel_id, 'ABNORMAL_STOP', st.t0, st.t1, st.c,
           CASE WHEN st.t1 - st.t0 > interval '8 hours' THEN 3 ELSE 2 END,
           jsonb_build_object('hours', round((extract(epoch FROM st.t1 - st.t0) / 3600)::numeric, 1), 'points', st.n)
      FROM st
     WHERE NOT EXISTS (SELECT 1 FROM port p WHERE ST_DWithin(p.geom, st.c, 0.12))
    ON CONFLICT (vessel_id, event_code, start_time) DO NOTHING;
    GET DIAGNOSTICS n = ROW_COUNT; total := total + n;

    -- ③ 信号缺失：在航状态下相邻两点间隔过长
    WITH s AS (
        SELECT vessel_id, sample_time, geom,
               lag(sample_time) OVER w AS prev_t, lag(geom) OVER w AS prev_g, lag(sog) OVER w AS prev_sog
          FROM trajectory_point
         WHERE sample_time >= p_from AND sample_time < p_to AND quality_flag = 'VALID'
        WINDOW w AS (PARTITION BY vessel_id ORDER BY sample_time)
    )
    INSERT INTO alarm_event (vessel_id, event_code, start_time, end_time, geom, severity, detail)
    SELECT vessel_id, 'SIGNAL_LOSS', prev_t, sample_time, prev_g,
           CASE WHEN sample_time - prev_t > interval '3 hours' THEN 3 ELSE 2 END,
           jsonb_build_object('gap_min', round((extract(epoch FROM sample_time - prev_t) / 60)::numeric),
                              'gap_nm', round((ST_Distance(prev_g::geography, geom::geography) / 1852)::numeric, 1))
      FROM s
     WHERE sample_time - prev_t > gap_min * interval '1 minute' AND prev_sog > 3
    ON CONFLICT (vessel_id, event_code, start_time) DO NOTHING;
    GET DIAGNOSTICS n = ROW_COUNT; total := total + n;

    RETURN total;
END $$;

-- ---------------------------------------------------------------------
-- 8. 应用账号授权（应用以非属主账号连接，RLS 才会生效）
-- ---------------------------------------------------------------------
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vtqs_app') THEN
        CREATE ROLE vtqs_app LOGIN PASSWORD 'vtqs_app';
    END IF;
END $$;
GRANT USAGE ON SCHEMA public TO vtqs_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO vtqs_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO vtqs_app;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO vtqs_app;
