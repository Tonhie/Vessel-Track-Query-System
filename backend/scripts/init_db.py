"""一键建库：建库 → 建表 / 逻辑 / 种子 → 地理基础数据 → 演示账号 → 导入 AIS 历史数据。

用法:  python backend/scripts/init_db.py [--keep N]
       --keep N  保留最后 N 个数据文件不导入，留给前端“数据导入”页面现场演示（默认 1）
"""
import json
import sys
import time
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(Path(__file__).parent))

from app.config import DATA_DIR, DB_NAME, DSN_ADMIN, DSN_BOOT  # noqa: E402
from app.db import hash_password  # noqa: E402
from app.importer import import_csv  # noqa: E402
from geodata import AREAS, PORTS, RECEIVERS  # noqa: E402

SQL_DIR = ROOT / "backend" / "sql"
DEMO_PASSWORD = "vtqs2026"
USERS = [
    ("admin", "汤皓宇", "系统管理组", "ADMIN"),
    ("msa", "陈海宁", "东海海事局 指挥中心", "MSA"),
    ("port", "周泊远", "上海港 调度中心", "PORT"),
    ("analyst", "林知航", "航运研究所", "ANALYST"),
]
ROLE_AREAS = {"MSA": ["ECS"], "PORT": ["CJK", "ZHOUSHAN"]}


def main():
    keep = int(sys.argv[sys.argv.index("--keep") + 1]) if "--keep" in sys.argv else 1

    with psycopg.connect(DSN_BOOT, autocommit=True) as boot:
        boot.execute(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
        boot.execute(f"CREATE DATABASE {DB_NAME} ENCODING 'UTF8' TEMPLATE template0")
        boot.execute(f"ALTER DATABASE {DB_NAME} SET timezone = 'Asia/Shanghai'")
    print("database created")

    with psycopg.connect(DSN_ADMIN, row_factory=dict_row) as conn:
        cur = conn.cursor()
        for f in sorted(SQL_DIR.glob("*.sql")):
            cur.execute(f.read_text(encoding="utf-8"))
            print("  ran", f.name)

        for code, (name, en, cc, lon, lat) in PORTS.items():
            cur.execute(
                "INSERT INTO port (port_code, port_name, name_en, country_code, geom) "
                "VALUES (%s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))",
                (code, name, en, cc, lon, lat),
            )
        for code, (name, typ, parent, limit, ring) in AREAS.items():
            gj = json.dumps({"type": "Polygon", "coordinates": [[*ring, ring[0]]]})
            cur.execute(
                "INSERT INTO sea_area (area_code, area_name, area_type, parent_id, speed_limit_kn, geom) "
                "VALUES (%s, %s, %s, (SELECT area_id FROM sea_area WHERE area_code = %s), %s, "
                "ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326))",
                (code, name, typ, parent, limit, gj),
            )
        for code, name, typ, lon, lat in RECEIVERS:
            cur.execute(
                "INSERT INTO receiver_source (source_code, source_name, source_type, geom) VALUES (%s, %s, %s, "
                "CASE WHEN %s::float IS NULL THEN NULL ELSE ST_SetSRID(ST_MakePoint(%s, %s), 4326) END)",
                (code, name, typ, lon, lon, lat),
            )
        for username, display, org, role in USERS:
            h, salt = hash_password(DEMO_PASSWORD)
            cur.execute(
                "INSERT INTO sys_user (username, password_hash, salt, display_name, org, role_id) "
                "VALUES (%s, %s, %s, %s, %s, (SELECT role_id FROM user_role WHERE role_code = %s))",
                (username, h, salt, display, org, role),
            )
        for role, areas in ROLE_AREAS.items():
            cur.execute(
                "INSERT INTO role_area SELECT r.role_id, a.area_id FROM user_role r, sea_area a "
                "WHERE r.role_code = %s AND a.area_code = ANY (%s)",
                (role, areas),
            )
        conn.commit()
        print("seed data ready")

        files = sorted(DATA_DIR.glob("ais_*.csv"))
        files = files[: len(files) - keep] if keep else files
        t0, t_min, t_max, rows = time.time(), None, None, 0
        for f in files:
            with open(f, "rb") as fh:
                r = import_csv(cur, fh, f.name, 1, finalize=False)
            conn.commit()
            rows += r["valid_rows"] + r["suspect_rows"]
            t_min = min(t_min or r["t_min"], r["t_min"])
            t_max = max(t_max or r["t_max"], r["t_max"])
            print(f"  {f.name}: total={r['total_rows']} valid={r['valid_rows']} suspect={r['suspect_rows']} "
                  f"invalid={r['invalid_rows']} dup={r['duplicate_rows']}")
        if files:
            cur.execute("SELECT finalize_import(%s, %s) AS r", (t_min, t_max))
            print("  derived:", cur.fetchone()["r"])
        print(f"imported {rows} points in {time.time() - t0:.1f}s")

        # 演示数据：建档时间回拨，并做几次资料变更，使 vessel_profile_hist 有内容
        cur.execute("UPDATE vessel SET created_at = timestamptz '2024-01-01' + random() * interval '600 days'")
        cur.execute("UPDATE vessel SET updated_at = created_at")
        cur.execute("SELECT set_config('app.user_id', '1', true)")
        cur.execute("UPDATE vessel SET vessel_name = 'EASTERN GLORY', country_code = 'PA' WHERE vessel_name = 'EASTERN GLORY'")
        for old, tmp_name, tmp_cc in [("EASTERN GLORY", "DONG FANG RONG YAO", "CN"), ("CORAL HORIZON", "SEA CORAL 7", "LR"),
                                      ("LU HAI SHUN", "LU HAI SHUN 6", "CN")]:
            # 先把现名改成“曾用名”再改回，历史表里即留下一条曾用名记录
            cur.execute("SELECT vessel_name, country_code FROM vessel WHERE vessel_name = %s", (old,))
            v = cur.fetchone()
            if not v:
                continue
            cur.execute("ALTER TABLE vessel DISABLE TRIGGER vessel_history")
            cur.execute("UPDATE vessel SET vessel_name = %s, country_code = %s WHERE vessel_name = %s", (tmp_name, tmp_cc, old))
            cur.execute("ALTER TABLE vessel ENABLE TRIGGER vessel_history")
            cur.execute("UPDATE vessel SET vessel_name = %s, country_code = %s WHERE vessel_name = %s",
                        (v["vessel_name"], v["country_code"], tmp_name))
            cur.execute(
                "UPDATE vessel_profile_hist SET valid_to = timestamptz '2026-09-01' + random() * interval '40 days' "
                "WHERE vessel_name = %s", (tmp_name,))
            cur.execute(
                "UPDATE vessel v SET updated_at = h.valid_to FROM vessel_profile_hist h "
                "WHERE h.vessel_id = v.vessel_id AND h.vessel_name = %s", (tmp_name,))
        cur.execute(
            "UPDATE alarm_event SET status = 'HANDLED', handled_by = 2, handled_at = end_time + interval '2 hours', "
            "handle_note = '已联系船方核实，情况正常' WHERE event_id IN "
            "(SELECT event_id FROM alarm_event ORDER BY start_time LIMIT (SELECT count(*) / 3 FROM alarm_event))")
        cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO vtqs_app")
        cur.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO vtqs_app")
        cur.execute("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO vtqs_app")
        conn.commit()
        conn.autocommit = True
        cur.execute("VACUUM ANALYZE")
        for t in ("vessel", "trajectory_point", "track_segment", "voyage", "alarm_event", "vessel_profile_hist"):
            cur.execute(f"SELECT count(*) AS n FROM {t}")
            print(f"  {t}: {cur.fetchone()['n']}")
    print("done. demo accounts:", ", ".join(u[0] for u in USERS))


if __name__ == "__main__":
    main()
