-- =====================================================================
--  船舶轨迹查询系统 · 物理设计（PostgreSQL 16 + PostGIS 3）
--  18 张关系表，按 5 个数据域组织
-- =====================================================================
CREATE EXTENSION IF NOT EXISTS postgis;

-- ---------------------------------------------------------------------
-- 一、字典域（4）
-- ---------------------------------------------------------------------
CREATE TABLE vessel_type (
    type_code   smallint PRIMARY KEY,              -- AIS 船舶类型编码
    type_name   varchar(40) NOT NULL,
    category    varchar(20) NOT NULL               -- CARGO / TANKER / PASSENGER / FISHING / TUG / OTHER
);

CREATE TABLE country (
    country_code char(2) PRIMARY KEY,              -- ISO 3166-1 alpha-2
    name_cn      varchar(40) NOT NULL,
    name_en      varchar(60) NOT NULL,
    mids         smallint[] NOT NULL DEFAULT '{}'  -- MMSI 前三位（海上识别码 MID）
);

CREATE TABLE nav_status (
    status_code smallint PRIMARY KEY,              -- AIS 航行状态 0~15
    status_name varchar(40) NOT NULL,
    is_moving   boolean NOT NULL DEFAULT false
);

CREATE TABLE event_type (
    event_code       varchar(20) PRIMARY KEY,
    event_name       varchar(40) NOT NULL,
    default_severity smallint NOT NULL DEFAULT 2 CHECK (default_severity BETWEEN 1 AND 3),
    description      text,
    rule_params      jsonb NOT NULL DEFAULT '{}'   -- 判定规则参数，可在线调整
);

-- ---------------------------------------------------------------------
-- 二、安全审计域（4）
-- ---------------------------------------------------------------------
CREATE TABLE user_role (
    role_id     serial PRIMARY KEY,
    role_code   varchar(20) NOT NULL UNIQUE,
    role_name   varchar(40) NOT NULL,
    description text,
    all_areas   boolean NOT NULL DEFAULT false,    -- true: 不受辖区限制
    can_import  boolean NOT NULL DEFAULT false,
    can_manage  boolean NOT NULL DEFAULT false,    -- 基础资料维护
    can_audit   boolean NOT NULL DEFAULT false
);

-- 注：SYSTEM_USER 自 PostgreSQL 16 起是保留字（SQL 标准函数），故表名取 sys_user
CREATE TABLE sys_user (
    user_id       serial PRIMARY KEY,
    username      varchar(40) NOT NULL UNIQUE,
    password_hash varchar(128) NOT NULL,
    salt          varchar(32) NOT NULL,
    display_name  varchar(40) NOT NULL,
    org           varchar(80),
    role_id       int NOT NULL REFERENCES user_role,
    is_active     boolean NOT NULL DEFAULT true,
    last_login    timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE query_log (
    log_id       bigserial PRIMARY KEY,
    user_id      int NOT NULL REFERENCES sys_user,
    query_time   timestamptz NOT NULL DEFAULT now(),
    query_type   varchar(30) NOT NULL,
    params       jsonb NOT NULL DEFAULT '{}',
    result_count int,
    elapsed_ms   real,
    client_ip    varchar(45)
);
CREATE INDEX idx_query_log_user_time ON query_log (user_id, query_time DESC);

-- ---------------------------------------------------------------------
-- 三、船舶与来源域（4）
-- ---------------------------------------------------------------------
CREATE TABLE vessel (
    vessel_id     serial PRIMARY KEY,
    mmsi          char(9) NOT NULL UNIQUE CHECK (mmsi ~ '^[0-9]{9}$'),
    imo           varchar(10),
    vessel_name   varchar(80) NOT NULL,
    call_sign     varchar(12),
    type_code     smallint NOT NULL REFERENCES vessel_type,
    country_code  char(2) REFERENCES country,
    length_m      real CHECK (length_m > 0),
    width_m       real CHECK (width_m > 0),
    draught_m     real,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_vessel_name ON vessel (upper(vessel_name) varchar_pattern_ops);

-- 船舶资料历史：valid_from / valid_to 记录每一版资料的有效区间
CREATE TABLE vessel_profile_hist (
    hist_id      bigserial PRIMARY KEY,
    vessel_id    int NOT NULL REFERENCES vessel ON DELETE CASCADE,
    vessel_name  varchar(80) NOT NULL,
    call_sign    varchar(12),
    type_code    smallint NOT NULL,
    country_code char(2),
    valid_from   timestamptz NOT NULL,
    valid_to     timestamptz NOT NULL,
    changed_by   int REFERENCES sys_user,
    CHECK (valid_to >= valid_from)
);
CREATE INDEX idx_vph_vessel ON vessel_profile_hist (vessel_id, valid_from);

CREATE TABLE receiver_source (
    source_id   serial PRIMARY KEY,
    source_code varchar(20) NOT NULL UNIQUE,
    source_name varchar(60) NOT NULL,
    source_type varchar(20) NOT NULL CHECK (source_type IN ('SHORE', 'SATELLITE', 'FILE')),
    geom        geometry(Point, 4326)
);

CREATE TABLE import_batch (
    batch_id       serial PRIMARY KEY,
    source_id      int REFERENCES receiver_source,
    file_name      varchar(200) NOT NULL,
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    status         varchar(12) NOT NULL DEFAULT 'RUNNING'
                   CHECK (status IN ('RUNNING', 'DONE', 'FAILED', 'ROLLED_BACK')),
    total_rows     int NOT NULL DEFAULT 0,
    valid_rows     int NOT NULL DEFAULT 0,
    suspect_rows   int NOT NULL DEFAULT 0,   -- 入库但标记为可疑（位置跳变）
    invalid_rows   int NOT NULL DEFAULT 0,   -- 格式 / 坐标非法，拒绝入库
    duplicate_rows int NOT NULL DEFAULT 0,
    new_vessels    int NOT NULL DEFAULT 0,
    time_min       timestamptz,
    time_max       timestamptz,
    message        text,
    imported_by    int REFERENCES sys_user
);

-- ---------------------------------------------------------------------
-- 四、时空数据域（4）
-- ---------------------------------------------------------------------
CREATE TABLE port (
    port_id      serial PRIMARY KEY,
    port_code    char(5) NOT NULL UNIQUE,          -- UN/LOCODE
    port_name    varchar(40) NOT NULL,
    name_en      varchar(60),
    country_code char(2) REFERENCES country,
    geom         geometry(Point, 4326) NOT NULL
);
CREATE INDEX idx_port_geom ON port USING gist (geom);

CREATE TABLE sea_area (
    area_id        serial PRIMARY KEY,
    area_code      varchar(20) NOT NULL UNIQUE,
    area_name      varchar(40) NOT NULL,
    area_type      varchar(12) NOT NULL CHECK (area_type IN ('SEA', 'WATERS', 'SPEED_ZONE')),
    parent_id      int REFERENCES sea_area,        -- 自关联：海域层级
    speed_limit_kn real,
    geom           geometry(Polygon, 4326) NOT NULL,
    CHECK (area_type <> 'SPEED_ZONE' OR speed_limit_kn IS NOT NULL)
);
CREATE INDEX idx_sea_area_geom ON sea_area USING gist (geom);

-- 角色—海域（N:M）：辖区权限入库，配合 RLS 在库内过滤
CREATE TABLE role_area (
    role_id int NOT NULL REFERENCES user_role ON DELETE CASCADE,
    area_id int NOT NULL REFERENCES sea_area ON DELETE CASCADE,
    PRIMARY KEY (role_id, area_id)
);

-- 轨迹点：按月范围分区。主键、唯一键都必须包含分区键 sample_time
CREATE TABLE trajectory_point (
    point_id     bigint GENERATED ALWAYS AS IDENTITY,
    vessel_id    int NOT NULL REFERENCES vessel,
    sample_time  timestamptz NOT NULL,
    geom         geometry(Point, 4326) NOT NULL,
    sog          real,                              -- 对地航速 kn
    cog          real,                              -- 对地航向 °
    heading      smallint,
    nav_status   smallint REFERENCES nav_status,
    quality_flag varchar(8) NOT NULL DEFAULT 'VALID' CHECK (quality_flag IN ('VALID', 'SUSPECT')),
    batch_id     int REFERENCES import_batch,
    PRIMARY KEY (point_id, sample_time),
    CONSTRAINT uq_tp_vessel_time UNIQUE (vessel_id, sample_time)   -- 去重键，同时服务“单船时段”查询
) PARTITION BY RANGE (sample_time);

CREATE TABLE trajectory_point_2026_07 PARTITION OF trajectory_point FOR VALUES FROM ('2026-07-01+08') TO ('2026-08-01+08');
CREATE TABLE trajectory_point_2026_08 PARTITION OF trajectory_point FOR VALUES FROM ('2026-08-01+08') TO ('2026-09-01+08');
CREATE TABLE trajectory_point_2026_09 PARTITION OF trajectory_point FOR VALUES FROM ('2026-09-01+08') TO ('2026-10-01+08');
CREATE TABLE trajectory_point_2026_10 PARTITION OF trajectory_point FOR VALUES FROM ('2026-10-01+08') TO ('2026-11-01+08');
CREATE TABLE trajectory_point_2026_11 PARTITION OF trajectory_point FOR VALUES FROM ('2026-11-01+08') TO ('2026-12-01+08');
CREATE TABLE trajectory_point_2026_12 PARTITION OF trajectory_point FOR VALUES FROM ('2026-12-01+08') TO ('2027-01-01+08');
CREATE TABLE trajectory_point_default PARTITION OF trajectory_point DEFAULT;

CREATE INDEX idx_tp_geom  ON trajectory_point USING gist (geom);          -- 多边形 / 矩形 / 半径空间查询
CREATE INDEX idx_tp_time  ON trajectory_point USING brin (sample_time);   -- 大范围历史扫描
CREATE INDEX idx_tp_batch ON trajectory_point (batch_id);                 -- 整批回滚

-- 轨迹段：按船按天聚合的航迹线与包围盒（派生数据，可由轨迹点重建）
CREATE TABLE track_segment (
    segment_id  bigserial PRIMARY KEY,
    vessel_id   int NOT NULL REFERENCES vessel,
    seg_date    date NOT NULL,
    track       geometry(LineString, 4326) NOT NULL,
    bbox        geometry(Polygon, 4326) NOT NULL,
    point_count int NOT NULL,
    start_time  timestamptz NOT NULL,
    end_time    timestamptz NOT NULL,
    distance_nm real,
    avg_sog     real,
    max_sog     real,
    UNIQUE (vessel_id, seg_date)
);
CREATE INDEX idx_seg_bbox ON track_segment USING gist (bbox);            -- 段级预筛
CREATE INDEX idx_seg_date ON track_segment (seg_date);

-- ---------------------------------------------------------------------
-- 五、业务事件域（2）
-- ---------------------------------------------------------------------
CREATE TABLE voyage (
    voyage_id      serial PRIMARY KEY,
    vessel_id      int NOT NULL REFERENCES vessel,
    depart_port_id int NOT NULL REFERENCES port,
    arrive_port_id int REFERENCES port,
    depart_time    timestamptz NOT NULL,
    arrive_time    timestamptz,
    status         varchar(10) NOT NULL CHECK (status IN ('UNDERWAY', 'COMPLETED')),
    distance_nm    real,
    avg_sog        real,
    CHECK (arrive_time IS NULL OR arrive_time > depart_time)
);
CREATE INDEX idx_voyage_vessel ON voyage (vessel_id, depart_time);

CREATE TABLE alarm_event (
    event_id    bigserial PRIMARY KEY,
    vessel_id   int NOT NULL REFERENCES vessel,
    event_code  varchar(20) NOT NULL REFERENCES event_type,
    start_time  timestamptz NOT NULL,
    end_time    timestamptz,
    geom        geometry(Point, 4326) NOT NULL,
    severity    smallint NOT NULL CHECK (severity BETWEEN 1 AND 3),
    detail      jsonb NOT NULL DEFAULT '{}',
    status      varchar(10) NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'HANDLED', 'IGNORED')),
    handled_by  int REFERENCES sys_user,
    handled_at  timestamptz,
    handle_note text,
    UNIQUE (vessel_id, event_code, start_time)
);
CREATE INDEX idx_event_time ON alarm_event (start_time DESC);
CREATE INDEX idx_event_geom ON alarm_event USING gist (geom);
