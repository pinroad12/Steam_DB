"""TiDB Cloud 연결 모듈 (읽기 전용 조회용).

TIDB_* 환경변수만 사용하며 로컬 MySQL 설정(DB_*)에는 영향을 주지 않는다.
TLS 암호화와 서버 인증서/호스트명 검증을 항상 적용한다.
"""

import logging
import os
from contextlib import contextmanager
from pathlib import Path

import certifi
import mysql.connector
from dotenv import load_dotenv
from mysql.connector import Error

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REQUIRED_VARS = ("TIDB_HOST", "TIDB_USER", "TIDB_PASSWORD", "TIDB_DATABASE")

logger = logging.getLogger(__name__)


class DatabaseError(Exception):
    """접속 정보를 포함하지 않는 안전한 메시지만 담는 예외."""


def load_config() -> dict:
    load_dotenv(PROJECT_ROOT / ".env")

    missing = [name for name in REQUIRED_VARS if not os.getenv(name)]
    if missing:
        raise DatabaseError(f"TiDB 환경변수가 설정되지 않았습니다: {', '.join(missing)}")

    try:
        port = int(os.getenv("TIDB_PORT") or 4000)
    except ValueError:
        raise DatabaseError("TIDB_PORT는 숫자여야 합니다.") from None

    ssl_ca = os.getenv("TIDB_SSL_CA") or certifi.where()
    if not Path(ssl_ca).is_file():
        raise DatabaseError("TIDB_SSL_CA 경로의 CA 인증서 파일을 찾을 수 없습니다.")

    return {
        "host": os.environ["TIDB_HOST"],
        "port": port,
        "user": os.environ["TIDB_USER"],
        "password": os.environ["TIDB_PASSWORD"],
        "database": os.environ["TIDB_DATABASE"],
        "ssl_ca": ssl_ca,
        "ssl_verify_cert": True,
        "ssl_verify_identity": True,
        "tls_versions": ["TLSv1.2", "TLSv1.3"],
        "connection_timeout": 10,
    }


def get_connection():
    config = load_config()
    try:
        return mysql.connector.connect(**config)
    except Error as exc:
        # exc 메시지에 호스트/계정 정보가 포함될 수 있어 코드만 기록한다.
        logger.error("TiDB connection failed (errno=%s)", exc.errno)
        raise DatabaseError(f"TiDB Cloud 연결에 실패했습니다. (errno={exc.errno})") from None


@contextmanager
def get_cursor(dictionary: bool = False):
    """연결과 커서를 열고 사용 후 항상 닫는다. dictionary=True 이면 행을 dict 로 반환한다."""
    connection = get_connection()
    cursor = None
    try:
        cursor = connection.cursor(dictionary=dictionary)
        yield cursor
    except Error as exc:
        logger.error("TiDB query failed (errno=%s)", exc.errno)
        raise DatabaseError(f"쿼리 실행에 실패했습니다. (errno={exc.errno})") from None
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def fetch_all(query: str, params: tuple = ()) -> list:
    with get_cursor() as cursor:
        cursor.execute(query, params)
        return cursor.fetchall()


def check_connection() -> dict:
    """연결 상태를 확인한다. 실패해도 민감 정보 없이 결과를 반환한다."""
    try:
        (one,) = fetch_all("SELECT 1")[0]
        (database,) = fetch_all("SELECT DATABASE()")[0]
        return {"connected": one == 1, "database": database}
    except DatabaseError as exc:
        return {"connected": False, "error": str(exc)}
