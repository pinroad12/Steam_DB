"""MySQL 연결 검증 스크립트 (읽기 전용).

프로젝트 최상위 .env 파일의 DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME 값을 사용한다.
SELECT / SHOW 조회만 수행하며 데이터베이스와 테이블은 수정하지 않는다.
"""

import os
import sys
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv
from mysql.connector import Error

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
REQUIRED_VARS = ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME")


def load_config() -> dict:
    if not ENV_PATH.is_file():
        raise FileNotFoundError(f".env 파일을 찾을 수 없습니다: {ENV_PATH}")

    load_dotenv(ENV_PATH)

    missing = [name for name in REQUIRED_VARS if not os.getenv(name)]
    if missing:
        raise ValueError(f".env에 누락된 항목: {', '.join(missing)}")

    return {
        "host": os.environ["DB_HOST"],
        "port": int(os.environ["DB_PORT"]),
        "user": os.environ["DB_USER"],
        "password": os.environ["DB_PASSWORD"],
        "database": os.environ["DB_NAME"],
    }


def main() -> int:
    connection = None
    cursor = None
    try:
        config = load_config()
        connection = mysql.connector.connect(**config)

        if not connection.is_connected():
            print("[실패] MySQL 연결에 실패했습니다.")
            return 1
        print("[성공] MySQL 연결에 성공했습니다.")

        cursor = connection.cursor()

        cursor.execute("SELECT DATABASE()")
        print(f"현재 데이터베이스: {cursor.fetchone()[0]}")

        cursor.execute("SHOW TABLES")
        tables = [row[0] for row in cursor.fetchall()]
        print(f"테이블 개수: {len(tables)}")
        for name in tables:
            print(f"  - {name}")

        return 0
    except (Error, OSError, ValueError) as exc:
        print(f"[오류] {exc}")
        return 1
    finally:
        if cursor is not None:
            cursor.close()
        if connection is not None and connection.is_connected():
            connection.close()
            print("MySQL 연결을 종료했습니다.")


if __name__ == "__main__":
    sys.exit(main())
