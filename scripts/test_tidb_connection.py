"""TiDB Cloud 연결 검증 스크립트 (읽기 전용).

TIDB_* 환경변수를 사용하며 SELECT / SHOW 조회만 수행한다.
실행: python scripts/test_tidb_connection.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "web"))

import db  # noqa: E402

EXPECTED_COUNTS = {"game": 150676, "user": 12393, "user_game": 94179}


def main() -> int:
    ok = True
    try:
        with db.get_cursor() as cursor:
            cursor.execute("SELECT 1")
            print(f"SELECT 1 -> {cursor.fetchone()[0]}")

            cursor.execute("SELECT DATABASE()")
            print(f"현재 데이터베이스: {cursor.fetchone()[0]}")

            cursor.execute("SHOW TABLES")
            tables = [row[0] for row in cursor.fetchall()]
            print(f"테이블 {len(tables)}개: {', '.join(tables)}")

            for table, expected in EXPECTED_COUNTS.items():
                cursor.execute(f"SELECT COUNT(*) FROM `{table}`")
                actual = cursor.fetchone()[0]
                match = actual == expected
                ok = ok and match
                print(f"{table}: {actual:,} (기대값 {expected:,}) {'OK' if match else 'MISMATCH'}")
    except db.DatabaseError as exc:
        print(f"[오류] {exc}")
        return 1

    print("[성공] TiDB Cloud 검증 완료" if ok else "[불일치] 행 수를 확인하세요.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
