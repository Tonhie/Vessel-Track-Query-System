import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
FRONTEND_DIR = ROOT / "frontend"

PG_HOST = os.getenv("VTQS_PG_HOST", "127.0.0.1")
PG_PORT = os.getenv("VTQS_PG_PORT", "5433")
DB_NAME = "vtqs"
# 应用账号：非属主、非超级用户，行级安全策略对其生效
DSN_APP = f"host={PG_HOST} port={PG_PORT} dbname={DB_NAME} user=vtqs_app password=vtqs_app"
# 管理账号：仅建库脚本使用
DSN_ADMIN = f"host={PG_HOST} port={PG_PORT} dbname={DB_NAME} user=postgres"
DSN_BOOT = f"host={PG_HOST} port={PG_PORT} dbname=postgres user=postgres"

TOKEN_HOURS = 12


def jwt_secret() -> str:
    f = ROOT / "runtime" / "secret.key"
    if not f.exists():
        f.parent.mkdir(exist_ok=True)
        f.write_text(secrets.token_hex(32))
    return f.read_text().strip()
