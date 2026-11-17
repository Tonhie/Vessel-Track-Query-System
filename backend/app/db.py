import hashlib
import secrets
from contextlib import contextmanager

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import DSN_APP

pool = ConnectionPool(DSN_APP, min_size=2, max_size=12, kwargs={"row_factory": dict_row}, open=False)


@contextmanager
def session(user: dict | None = None):
    """一个请求一个事务。事务开头写入会话上下文，行级安全策略据此按辖区过滤。"""
    with pool.connection() as conn:
        with conn.cursor() as cur:
            if user:
                cur.execute(
                    "SELECT set_config('app.user_id', %s, true), set_config('app.role_id', %s, true)",
                    (str(user["uid"]), str(user["rid"])),
                )
            yield cur


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120_000)
    return digest.hex(), salt
