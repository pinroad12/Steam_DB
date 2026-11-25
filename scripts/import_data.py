"""SteamMate 전처리 CSV -> MySQL 적재 스크립트.

모드를 반드시 지정해야 하며, 지정하지 않으면 아무 작업도 하지 않고 종료한다.

    python scripts/import_data.py --sample --dry-run    # 테스트 스키마 사전 점검만 (DB 변경 없음)
    python scripts/import_data.py --sample              # data/processed/sample/ -> steammate_test
    python scripts/import_data.py --full --dry-run      # 실제 스키마 사전 점검만 (DB 변경 없음)
    python scripts/import_data.py --full                # data/processed/        -> .env 의 DB_NAME

옵션: --batch-size N (기본 5000), --dry-run, --confirm 스키마명 (--full 비대화형 실행용)

동작 개요
1. .env(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)를 실행 시 로드한다. 값은 출력하지 않는다.
2. 대상 스키마 존재 여부, 서버/스키마 charset·collation·SQL_MODE, 테이블 구조(컬럼/타입/길이/NULL/ENGINE/
   PK/UNIQUE/FK)를 확인한다. 하나라도 다르면 중단한다.
3. CSV 7개를 스트리밍으로 사전 검증한다(헤더, 자료형 변환, 길이, 행 수). DB 는 아직 변경하지 않는다.
   (1~3 단계는 autocommit=True 로 실행되어 트랜잭션이 열리지 않는다.)
4. 적재 직전에 in_transaction 이 False 인지 확인하고 autocommit=False 로 전환한 뒤 트랜잭션을 시작한다.
   하나의 트랜잭션 안에서 game -> genre -> tag -> category -> game_genre -> game_tag -> game_category
   순으로 executemany 배치 삽입한다. 배치마다 커밋하지 않는다.
5. 커밋 전에 행 수, ID 범위, NULL 수, PK 중복, FK 고아 행을 검증한다. 하나라도 어긋나면 ROLLBACK.
6. 모든 검증이 통과해야만 COMMIT 한다.

안전 규칙
- 7개 대상 테이블 중 하나라도 데이터가 있으면 중단한다. DROP/TRUNCATE/DELETE 는 실행하지 않는다.
- FOREIGN_KEY_CHECKS / UNIQUE_CHECKS 를 변경하지 않는다. INSERT IGNORE, REPLACE, ON DUPLICATE KEY 를 쓰지 않는다.
- 오류 또는 MySQL 경고(Warning/Error 레벨)가 발생하면 전체 ROLLBACK 한다.
- user, user_game 테이블은 조회/삽입하지 않는다.
- CSV 의 ID 를 AUTO_INCREMENT 컬럼에도 그대로 명시 삽입한다.
- NULL 규칙(전처리와 동일): nullable 컬럼의 빈 필드만 NULL. 문자열 "NULL" 은 실제 문자열로 삽입한다.

테스트 스키마 준비 (--sample 용, 스크립트가 자동 생성하지 않음)
  MySQL Workbench 또는 mysql CLI 에서:
    CREATE DATABASE IF NOT EXISTS steammate_test DEFAULT CHARACTER SET utf8mb4;
  이어서 sql/schema_01.sql 의 `steammate` 를 `steammate_test` 로 바꿔 실행한다. (원본 파일은 수정하지 않는다)
    (Get-Content sql\\schema_01.sql -Raw) -replace '`steammate`','`steammate_test`' | mysql -u <사용자> -p --default-character-set=utf8mb4

종료 코드: 0 = 성공(또는 dry-run 통과), 1 = 적재 실패/롤백/검증 실패, 2 = 실행 전 점검 실패(설정, 스키마 없음 등)
"""

import argparse
import csv
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv
from mysql.connector import Error as MySQLError

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
FULL_DIR = PROJECT_ROOT / "data" / "processed"
SAMPLE_DIR = FULL_DIR / "sample"
REQUIRED_VARS = ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME")

TEST_SCHEMA = "steammate_test"
DEFAULT_BATCH_SIZE = 5000
SAMPLE_ROW_LIMIT = 10_000  # 모드와 CSV 폴더가 뒤바뀐 경우를 잡기 위한 game 행 수 기준
UINT_MAX = 4_294_967_295
PRICE_MAX = Decimal("99999999.99")
IDENT_RE = re.compile(r"[0-9A-Za-z_$]{1,64}")
UINT_RE = re.compile(r"[0-9]+", re.ASCII)
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
PRICE_RE = re.compile(r"[0-9]+\.[0-9]{2}", re.ASCII)

log = logging.getLogger("import")


class AbortLoad(Exception):
    """사전 점검/검증 실패 등 의도된 중단."""


class PreflightError(AbortLoad):
    """DB 변경 전에 발견된 문제 (종료 코드 2)."""


class DataError(AbortLoad):
    """CSV 데이터 변환/검증 오류."""


# ---------------------------------------------------------------- 테이블 정의 (sql/schema_01.sql 기준)
@dataclass(frozen=True)
class Col:
    name: str
    kind: str  # uint | str | date | decimal
    nullable: bool
    db_type: str  # information_schema.COLUMN_TYPE (정수 표시 폭 제외, 소문자)
    max_len: int = 0
    auto_increment: bool = False


@dataclass(frozen=True)
class Spec:
    cols: tuple
    pk: tuple
    unique: tuple = ()  # ((컬럼, ...), ...)
    fks: tuple = ()  # ((컬럼들, 부모 테이블, 부모 컬럼들), ...)


def _uint(name, nullable=False, auto=False):
    return Col(name, "uint", nullable, "int unsigned", auto_increment=auto)


def _str(name, length, nullable=False):
    return Col(name, "str", nullable, f"varchar({length})", max_len=length)


def _link(parent, id_col):
    return Spec(
        cols=(_uint("game_id"), _uint(id_col)),
        pk=("game_id", id_col),
        fks=((("game_id",), "game", ("game_id",)), ((id_col,), parent, (id_col,))),
    )


def _catalog(id_col, name_col, length):
    return Spec(cols=(_uint(id_col, auto=True), _str(name_col, length)), pk=(id_col,), unique=((name_col,),))


LOAD_ORDER = ("game", "genre", "tag", "category", "game_genre", "game_tag", "game_category")
TABLE_SPECS = {
    "game": Spec(
        cols=(
            _uint("game_id"),
            _str("game_name", 500),
            Col("release_date", "date", True, "date"),
            Col("price", "decimal", True, "decimal(10,2)"),
            _str("header_image", 2048, nullable=True),
            _uint("avg_playtime", nullable=True),
        ),
        pk=("game_id",),
    ),
    "genre": _catalog("genre_id", "genre_name", 100),
    "tag": _catalog("tag_id", "tag_name", 100),
    "category": _catalog("category_id", "category_name", 150),
    "game_genre": _link("genre", "genre_id"),
    "game_tag": _link("tag", "tag_id"),
    "game_category": _link("category", "category_id"),
}


# ---------------------------------------------------------------- 유틸
def q(name):
    if not IDENT_RE.fullmatch(name):
        raise PreflightError(f"허용되지 않는 식별자입니다: {name!r}")
    return f"`{name}`"


def qt(schema, table):
    return f"{q(schema)}.{q(table)}"


def text(v):
    return v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v


def short(v, n=60):
    s = v if isinstance(v, str) else repr(v)
    s = s.replace("\r", "\\r").replace("\n", "\\n")
    return s if len(s) <= n else f"{s[:n]}...(+{len(s) - n}자)"


def format_duration(seconds):
    m, s = divmod(int(seconds), 60)
    return f"{m}분 {s}초" if m else f"{seconds:.1f}초"


class Redactor:
    """예외 메시지에 섞일 수 있는 접속 정보(호스트/사용자/비밀번호)를 마스킹한다."""

    def __init__(self):
        self.secrets = []

    def register(self, *values):
        self.secrets.extend(str(v) for v in values if v)

    def __call__(self, message):
        out = str(message)
        for secret in sorted(set(self.secrets), key=len, reverse=True):
            out = out.replace(secret, "***")
        return out


redact = Redactor()


# ---------------------------------------------------------------- 설정 / 연결
def load_config():
    if not ENV_PATH.is_file():
        raise PreflightError(f".env 파일을 찾을 수 없습니다: {ENV_PATH}")
    load_dotenv(ENV_PATH)
    missing = [n for n in REQUIRED_VARS if not os.getenv(n)]
    if missing:
        raise PreflightError(f".env 에 누락된 항목: {', '.join(missing)}")
    try:
        port = int(os.environ["DB_PORT"])
    except ValueError:
        raise PreflightError("DB_PORT 는 정수여야 합니다.") from None
    config = {
        "host": os.environ["DB_HOST"],
        "port": port,
        "user": os.environ["DB_USER"],
        "password": os.environ["DB_PASSWORD"],
    }
    redact.register(config["host"], config["user"], config["password"])
    return config, os.environ["DB_NAME"]


def connect(config):
    # 사전 점검(SELECT)은 autocommit=True 로 실행해 트랜잭션이 열리지 않게 한다.
    # 적재 직전에 begin_load_transaction() 에서만 autocommit=False 로 전환한다.
    cnx = mysql.connector.connect(**config, charset="utf8mb4", autocommit=True, connection_timeout=10)
    if not cnx.is_connected():
        raise PreflightError("MySQL 연결에 실패했습니다.")
    return cnx


def begin_load_transaction(cnx):
    """사전 점검 단계와 분리된 적재 트랜잭션을 시작한다. 이미 열린 트랜잭션이 있으면 중단한다."""
    if cnx.in_transaction:
        raise PreflightError("사전 점검 후 이미 열린 트랜잭션이 있어 적재 트랜잭션을 시작할 수 없습니다. (변경 없음)")
    cnx.autocommit = False
    if cnx.in_transaction:
        raise PreflightError("autocommit 해제 직후 예상치 못한 트랜잭션 상태입니다. (변경 없음)")
    cnx.start_transaction()
    if not cnx.in_transaction:
        raise AbortLoad("적재 트랜잭션이 시작되지 않았습니다.")


def schema_missing_guidance(schema, is_sample):
    lines = [f"대상 스키마 `{schema}` 가 존재하지 않습니다. 이 스크립트는 스키마를 생성하지 않습니다."]
    if is_sample:
        lines += [
            "테스트 스키마 준비 방법:",
            f"  1) CREATE DATABASE IF NOT EXISTS {schema} DEFAULT CHARACTER SET utf8mb4;",
            "  2) sql/schema_01.sql 의 `steammate` 를 `steammate_test` 로 바꿔 실행 (원본 파일은 수정하지 않음):",
            "     (Get-Content sql\\schema_01.sql -Raw) -replace '`steammate`','`steammate_test`' | "
            "mysql -u <사용자> -p --default-character-set=utf8mb4",
            "     (또는 Workbench 에서 스크립트를 복사해 같은 치환 후 실행)",
        ]
    else:
        lines.append("sql/schema_01.sql 로 실제 스키마를 먼저 생성한 뒤 .env 의 DB_NAME 이 그 스키마를 가리키는지 확인하세요.")
    return "\n".join(lines)


# ---------------------------------------------------------------- DB 사전 점검
def fetch_one(cursor, sql, params=None):
    cursor.execute(sql, params or ())
    return cursor.fetchone()


def check_server(cursor, schema):
    version, = fetch_one(cursor, "SELECT VERSION()")
    row = fetch_one(cursor, "SELECT @@character_set_server, @@collation_server, @@sql_mode, "
                            "@@foreign_key_checks, @@unique_checks, @@max_allowed_packet")
    cs_server, coll_server, sql_mode, fk_checks, uq_checks, packet = (text(v) for v in row)
    client = tuple(text(v) for v in fetch_one(
        cursor, "SELECT @@character_set_client, @@character_set_connection, @@character_set_results"))
    sch = fetch_one(cursor, "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME "
                            "FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (schema,))
    sch_cs, sch_coll = (text(v) for v in sch)
    modes = {m.strip().upper() for m in sql_mode.split(",") if m.strip()}

    log.info("서버 버전: %s", text(version))
    log.info("서버 charset/collation: %s / %s", cs_server, coll_server)
    log.info("스키마 `%s` 기본 charset/collation: %s / %s", schema, sch_cs, sch_coll)
    log.info("연결 charset (client/connection/results): %s", "/".join(client))
    log.info("SQL_MODE: %s", sql_mode or "(비어 있음)")
    log.info("max_allowed_packet: %s bytes", packet)

    problems = []
    if sch_cs.lower() != "utf8mb4":
        problems.append(f"스키마 기본 charset 이 utf8mb4 가 아닙니다: {sch_cs}")
    if any(c.lower() != "utf8mb4" for c in client):
        problems.append(f"연결 charset 이 utf8mb4 가 아닙니다: {client}")
    if not ({"STRICT_TRANS_TABLES", "STRICT_ALL_TABLES"} & modes):
        problems.append("SQL_MODE 에 STRICT_TRANS_TABLES/STRICT_ALL_TABLES 가 없습니다. (잘림/변환이 경고로만 처리될 수 있음)")
    if "NO_ZERO_DATE" not in modes:
        log.warning("SQL_MODE 에 NO_ZERO_DATE 가 없습니다. (이 CSV 에는 0000-00-00 이 없으므로 진행 가능)")
    if str(fk_checks) != "1":
        problems.append("세션 FOREIGN_KEY_CHECKS 가 꺼져 있습니다. (이 스크립트는 변경하지 않음)")
    if str(uq_checks) != "1":
        problems.append("세션 UNIQUE_CHECKS 가 꺼져 있습니다. (이 스크립트는 변경하지 않음)")
    if problems:
        raise PreflightError("서버/스키마 설정 문제:\n  - " + "\n  - ".join(problems))


def in_clause(n):
    return ", ".join(["%s"] * n)


def check_structure(cursor, schema):
    names = LOAD_ORDER
    problems = []

    cursor.execute(
        f"SELECT TABLE_NAME, ENGINE, TABLE_COLLATION FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({in_clause(len(names))})", (schema, *names))
    tables = {text(r[0]): (text(r[1]), text(r[2])) for r in cursor.fetchall()}
    for name in names:
        if name not in tables:
            problems.append(f"테이블 `{name}` 이(가) 없습니다.")
        elif (tables[name][0] or "").lower() != "innodb":
            problems.append(f"`{name}` 의 ENGINE 이 InnoDB 가 아닙니다: {tables[name][0]}")

    cursor.execute(
        f"SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, EXTRA, CHARACTER_SET_NAME "
        f"FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({in_clause(len(names))}) "
        f"ORDER BY TABLE_NAME, ORDINAL_POSITION", (schema, *names))
    actual = {}
    for t, c, ctype, nullable, extra, cset in cursor.fetchall():
        ctype = re.sub(r"^(tinyint|smallint|mediumint|int|bigint)\(\d+\)", r"\1", text(ctype).lower())
        actual.setdefault(text(t), []).append(
            (text(c), ctype, text(nullable) == "YES", "auto_increment" in text(extra).lower(), text(cset)))
    for name in names:
        if name not in tables:
            continue
        spec = TABLE_SPECS[name]
        got = actual.get(name, [])
        if [g[0] for g in got] != [c.name for c in spec.cols]:
            problems.append(f"`{name}` 컬럼 목록/순서 불일치: DB={[g[0] for g in got]} / 기대={[c.name for c in spec.cols]}")
            continue
        for col, (_n, ctype, nullable, auto, cset) in zip(spec.cols, got):
            if ctype != col.db_type:
                problems.append(f"`{name}`.`{col.name}` 타입 불일치: DB={ctype} / 기대={col.db_type}")
            if nullable != col.nullable:
                problems.append(f"`{name}`.`{col.name}` NULL 허용 불일치: DB={'NULL' if nullable else 'NOT NULL'}")
            if auto != col.auto_increment:
                problems.append(f"`{name}`.`{col.name}` AUTO_INCREMENT 불일치: DB={auto}")
            if col.kind == "str" and (cset or "").lower() != "utf8mb4":
                problems.append(f"`{name}`.`{col.name}` charset 이 utf8mb4 가 아닙니다: {cset}")

    cursor.execute(
        f"SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME FROM information_schema.STATISTICS "
        f"WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({in_clause(len(names))}) ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX",
        (schema, *names))
    indexes = {}
    for t, idx, non_unique, c in cursor.fetchall():
        entry = indexes.setdefault((text(t), text(idx)), [int(non_unique), []])
        entry[1].append(text(c))
    for name in names:
        if name not in tables:
            continue
        spec = TABLE_SPECS[name]
        pk = indexes.get((name, "PRIMARY"))
        if not pk or tuple(pk[1]) != spec.pk:
            problems.append(f"`{name}` PRIMARY KEY 불일치: DB={pk[1] if pk else None} / 기대={list(spec.pk)}")
        for ucols in spec.unique:
            if not any(t == name and v[0] == 0 and tuple(v[1]) == ucols for (t, _i), v in indexes.items()):
                problems.append(f"`{name}` 에 UNIQUE 인덱스 {list(ucols)} 가 없습니다.")

    cursor.execute(
        f"SELECT TABLE_NAME, CONSTRAINT_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
        f"FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL "
        f"AND TABLE_NAME IN ({in_clause(len(names))}) ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION", (schema, *names))
    fks = {}
    for t, cons, c, rt, rc in cursor.fetchall():
        entry = fks.setdefault((text(t), text(cons)), [text(rt), [], []])
        entry[1].append(text(c))
        entry[2].append(text(rc))
    for name in names:
        if name not in tables:
            continue
        want = {(cols, rt, rcols) for cols, rt, rcols in TABLE_SPECS[name].fks}
        have = {(tuple(v[1]), v[0], tuple(v[2])) for (t, _c), v in fks.items() if t == name}
        for missing in sorted(want - have):
            problems.append(f"`{name}` FOREIGN KEY 없음: {missing[0]} -> {missing[1]}{missing[2]}")
    if problems:
        raise PreflightError("DB 테이블 구조가 기대와 다릅니다:\n  - " + "\n  - ".join(problems))
    log.info("테이블 구조 확인 완료: 7개 테이블 모두 InnoDB, game.game_name VARCHAR(500), "
             "컬럼/타입/NULL/PK/UNIQUE/FK 일치")


def check_empty(cursor, schema):
    filled = []
    for name in LOAD_ORDER:
        if fetch_one(cursor, f"SELECT EXISTS(SELECT 1 FROM {qt(schema, name)} LIMIT 1)")[0]:
            filled.append(name)
    if filled:
        raise PreflightError(
            f"적재 대상 테이블에 이미 데이터가 있어 중단합니다: {', '.join(filled)}\n"
            "  (이 스크립트는 DELETE/TRUNCATE/DROP 을 실행하지 않습니다. 필요하면 직접 정리한 뒤 다시 실행하세요.)")


# ---------------------------------------------------------------- CSV 읽기 / 변환
def make_converter(col):
    def conv_uint(v):
        if not UINT_RE.fullmatch(v):
            raise ValueError("정수가 아님")
        n = int(v)
        if n > UINT_MAX:
            raise ValueError("INT UNSIGNED 범위 초과")
        return n

    def conv_date(v):
        if not DATE_RE.fullmatch(v):
            raise ValueError("YYYY-MM-DD 형식이 아님")
        d = datetime.strptime(v, "%Y-%m-%d").date()
        if d.year < 1000:
            raise ValueError("MySQL DATE 범위(1000-01-01~) 밖")
        return d

    def conv_decimal(v):
        if not PRICE_RE.fullmatch(v):
            raise ValueError("소수점 둘째 자리 고정 형식(예: 5.24)이 아님")
        d = Decimal(v)
        if d > PRICE_MAX:
            raise ValueError("DECIMAL(10,2) 범위 초과")
        return d

    def conv_str(v):
        if len(v) > col.max_len:
            raise ValueError(f"길이 {len(v)}자 > {col.max_len}자")
        return v

    return {"uint": conv_uint, "date": conv_date, "decimal": conv_decimal, "str": conv_str}[col.kind]


def iter_rows(table, path):
    """CSV 를 순차적으로 읽어 변환된 튜플을 생성한다. 빈 필드는 nullable 컬럼에서만 None 이 된다."""
    spec = TABLE_SPECS[table]
    names = [c.name for c in spec.cols]
    converters = [make_converter(c) for c in spec.cols]
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f, strict=True)
        if reader.fieldnames != names:
            raise DataError(f"{path.name} 헤더 불일치: CSV={reader.fieldnames} / 기대={names}")
        for rec in reader:
            where = f"{path.name} 줄 {reader.line_num}"
            if None in rec:
                raise DataError(f"{where}: 필드 수가 헤더보다 많음")
            row = []
            for col, conv in zip(spec.cols, converters):
                v = rec[col.name]
                if v is None:
                    raise DataError(f"{where}: `{col.name}` 필드 누락")
                if v == "":
                    if not col.nullable:
                        raise DataError(f"{where}: NOT NULL 컬럼 `{col.name}` 이(가) 비어 있음")
                    row.append(None)
                    continue
                try:
                    row.append(conv(v))
                except ValueError as exc:
                    raise DataError(f"{where}: `{col.name}` {exc} (값: {short(v)})") from None
            yield tuple(row)


@dataclass
class CsvInfo:
    path: Path
    rows: int = 0
    id_min: int = None
    id_max: int = None
    nulls: dict = None
    literal_null_names: int = 0


def preflight_csv(table, path):
    """DB 에 쓰기 전에 모든 행을 변환해 보고 행 수/ID 범위/NULL 수를 집계한다."""
    spec = TABLE_SPECS[table]
    info = CsvInfo(path, nulls={c.name: 0 for c in spec.cols if c.nullable})
    nullable_idx = [(i, c.name) for i, c in enumerate(spec.cols) if c.nullable]
    name_idx = next((i for i, c in enumerate(spec.cols) if c.name == "game_name"), None)
    single_pk = len(spec.pk) == 1
    for row in iter_rows(table, path):
        info.rows += 1
        if single_pk:
            v = row[0]
            info.id_min = v if info.id_min is None or v < info.id_min else info.id_min
            info.id_max = v if info.id_max is None or v > info.id_max else info.id_max
        for i, name in nullable_idx:
            if row[i] is None:
                info.nulls[name] += 1
        if name_idx is not None and row[name_idx] == "NULL":
            info.literal_null_names += 1
    return info


def preflight_all(directory, is_sample):
    infos = {}
    for table in LOAD_ORDER:
        path = directory / f"{table}.csv"
        if not path.is_file():
            raise PreflightError(f"CSV 파일이 없습니다: {path}")
        started = time.perf_counter()
        infos[table] = preflight_csv(table, path)
        log.info("CSV 사전 검증 %-14s %10s행 (%s)", table, f"{infos[table].rows:,}", format_duration(time.perf_counter() - started))
    games = infos["game"].rows
    if games == 0:
        raise PreflightError("game.csv 에 데이터가 없습니다.")
    if is_sample and games > SAMPLE_ROW_LIMIT:
        raise PreflightError(f"--sample 인데 game.csv 가 {games:,}행입니다. 전체 CSV 를 샘플 폴더에 둔 것은 아닌지 확인하세요.")
    if not is_sample and games <= SAMPLE_ROW_LIMIT:
        raise PreflightError(f"--full 인데 game.csv 가 {games:,}행뿐입니다. 샘플 CSV 인지 확인하세요.")
    return infos


# ---------------------------------------------------------------- 적재
def insert_sql(schema, table):
    cols = TABLE_SPECS[table].cols
    return (f"INSERT INTO {qt(schema, table)} ({', '.join(q(c.name) for c in cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))})")


def check_warnings(cursor, table):
    cursor.execute("SHOW WARNINGS")
    bad = [(text(level), code, text(msg)) for level, code, msg in cursor.fetchall() if text(level) != "Note"]
    if bad:
        detail = "; ".join(f"[{lvl} {code}] {redact(msg)}" for lvl, code, msg in bad[:5])
        raise AbortLoad(f"`{table}` 삽입 중 MySQL 경고 발생 (데이터 손실 가능성): {detail}")


def load_table(cursor, schema, table, info, batch_size):
    sql = insert_sql(schema, table)
    total = info.rows
    done = 0
    next_report = 10
    batch = []
    started = time.perf_counter()

    def flush():
        nonlocal done, next_report
        cursor.executemany(sql, batch)
        if cursor.rowcount not in (-1, len(batch)):
            raise AbortLoad(f"`{table}` 삽입 행 수 불일치: 배치 {len(batch):,}행 중 {cursor.rowcount:,}행 반영")
        check_warnings(cursor, table)
        done += len(batch)
        batch.clear()
        pct = done / total * 100 if total else 100
        if pct >= next_report or done == total:
            log.info("  %-14s %10s / %s (%5.1f%%) %s", table, f"{done:,}", f"{total:,}", pct,
                     format_duration(time.perf_counter() - started))
            while next_report <= pct:
                next_report += 10

    for row in iter_rows(table, info.path):
        batch.append(row)
        if len(batch) >= batch_size:
            flush()
    if batch:
        flush()
    if done != total:
        raise AbortLoad(f"`{table}` 처리 행 수 불일치: CSV 사전 검증 {total:,}행 / 실제 처리 {done:,}행 (적재 중 CSV 가 변경되었을 수 있음)")
    return time.perf_counter() - started


# ---------------------------------------------------------------- 적재 후 검증 (커밋 전)
def verify_db(cursor, schema, infos):
    """트랜잭션 안에서 CSV 와 DB 를 대조한다. 반환: (결과 목록, 문제 목록)."""
    results, problems = [], []
    for table in LOAD_ORDER:
        spec, info = TABLE_SPECS[table], infos[table]
        t = qt(schema, table)
        db_rows = fetch_one(cursor, f"SELECT COUNT(*) FROM {t}")[0]
        ok = db_rows == info.rows
        results.append((table, info.rows, db_rows, ok))
        if not ok:
            problems.append(f"`{table}` 행 수 불일치: CSV {info.rows:,} / DB {db_rows:,}")
        if len(spec.pk) == 1:
            pk = q(spec.pk[0])
            lo, hi = fetch_one(cursor, f"SELECT MIN({pk}), MAX({pk}) FROM {t}")
            if (lo, hi) != (info.id_min, info.id_max):
                problems.append(f"`{table}` ID 범위 불일치: CSV {info.id_min}~{info.id_max} / DB {lo}~{hi}")
        if info.nulls:
            exprs = ", ".join(f"COALESCE(SUM({q(n)} IS NULL), 0)" for n in info.nulls)
            got = fetch_one(cursor, f"SELECT {exprs} FROM {t}")
            for (n, want), have in zip(info.nulls.items(), got):
                if int(have) != want:
                    problems.append(f"`{table}`.`{n}` NULL 수 불일치: CSV {want:,} / DB {int(have):,}")
        pk_cols = ", ".join(q(c) for c in spec.pk)
        dup = fetch_one(cursor, f"SELECT COUNT(*) FROM (SELECT 1 FROM {t} GROUP BY {pk_cols} HAVING COUNT(*) > 1) d")[0]
        if dup:
            problems.append(f"`{table}` PK 중복 그룹 {dup:,}개")
        for cols, parent, pcols in spec.fks:
            cond = " AND ".join(f"c.{q(a)} = p.{q(b)}" for a, b in zip(cols, pcols))
            orphans = fetch_one(
                cursor, f"SELECT COUNT(*) FROM {t} c LEFT JOIN {qt(schema, parent)} p ON {cond} WHERE p.{q(pcols[0])} IS NULL")[0]
            if orphans:
                problems.append(f"`{table}` FK 고아 행 {orphans:,}개 ({','.join(cols)} -> {parent})")
    literal = fetch_one(cursor, f"SELECT COUNT(*) FROM {qt(schema, 'game')} WHERE BINARY `game_name` = 'NULL'")[0]
    if literal != infos["game"].literal_null_names:
        problems.append(f"문자열 \"NULL\" 게임 이름 수 불일치: CSV {infos['game'].literal_null_names} / DB {literal}")
    else:
        log.info("문자열 \"NULL\" 게임 이름 %s건이 실제 문자열로 적재됨 (SQL NULL 아님)", literal)
    return results, problems


# ---------------------------------------------------------------- 실행 흐름
def confirm_full(args, schema, infos):
    total = sum(i.rows for i in infos.values())
    if args.confirm is not None:
        if args.confirm != schema:
            raise PreflightError("--confirm 값이 대상 스키마 이름과 다릅니다.")
        return
    print(f"\n[주의] 실제 스키마 `{schema}` 에 총 {total:,}행을 적재합니다. (game {infos['game'].rows:,}행)")
    try:
        answer = input("계속하려면 대상 스키마 이름을 그대로 입력하세요: ").strip()
    except EOFError:
        raise PreflightError("대화형 입력을 받을 수 없습니다. --confirm 스키마명 을 지정하세요.") from None
    if answer != schema:
        raise PreflightError("입력한 스키마 이름이 일치하지 않아 중단합니다. (변경 없음)")


def run(args):
    started = time.perf_counter()
    is_sample = args.sample
    directory = SAMPLE_DIR if is_sample else FULL_DIR
    config, env_db = load_config()
    if not is_sample and env_db == TEST_SCHEMA:
        raise PreflightError(f"--full 인데 .env 의 DB_NAME 이 테스트 스키마({TEST_SCHEMA})입니다. 실제 스키마 이름을 확인하세요.")
    schema = TEST_SCHEMA if is_sample else env_db
    q(schema)  # 식별자 검증
    log.info("모드: %s | 대상 스키마: %s | CSV: %s | 배치 크기: %s%s",
             "SAMPLE" if is_sample else "FULL", schema, directory.relative_to(PROJECT_ROOT), f"{args.batch_size:,}",
             " | DRY-RUN (DB 변경 없음)" if args.dry_run else "")

    cnx = cursor = None
    in_txn = committed = False
    try:
        cnx = connect(config)
        cursor = cnx.cursor()
        exists = fetch_one(cursor, "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (schema,))[0]
        if not exists:
            raise PreflightError(schema_missing_guidance(schema, is_sample))
        cnx.database = schema
        current = fetch_one(cursor, "SELECT DATABASE()")[0]
        if text(current) != schema:
            raise PreflightError("현재 데이터베이스가 대상 스키마와 다릅니다. 중단합니다.")
        check_server(cursor, schema)
        check_structure(cursor, schema)

        infos = preflight_all(directory, is_sample)
        check_empty(cursor, schema)
        log.info("사전 점검 통과: 대상 테이블 7개가 모두 비어 있음")
        if args.dry_run:
            print_plan(infos)
            log.info("DRY-RUN 종료: DB 는 변경되지 않았습니다. (%s)", format_duration(time.perf_counter() - started))
            return 0
        if not is_sample:
            confirm_full(args, schema, infos)

        begin_load_transaction(cnx)
        in_txn = True
        log.info("적재 트랜잭션 시작 (autocommit=OFF, 배치별 커밋 없음)")
        check_empty(cursor, schema)  # 트랜잭션 안에서 한 번 더 확인
        timings = {}
        for table in LOAD_ORDER:
            log.info("적재 시작: %s (%s행)", table, f"{infos[table].rows:,}")
            timings[table] = load_table(cursor, schema, table, infos[table], args.batch_size)

        log.info("커밋 전 검증 중 (CSV 대비 행 수, ID 범위, NULL 수, PK 중복, FK 고아 행)...")
        results, problems = verify_db(cursor, schema, infos)
        print_results(results, timings)
        if problems:
            raise AbortLoad("커밋 전 검증 실패:\n  - " + "\n  - ".join(problems))
        log.info("PK/FK 무결성 검증 통과, MySQL 경고 없음")

        cnx.commit()
        committed = True
        in_txn = False
        cnx.autocommit = True  # 커밋 후 재확인용 SELECT 가 새 트랜잭션을 남기지 않도록 복원
        log.info("최종 결과: COMMIT 완료")
        post = [(t, fetch_one(cursor, f"SELECT COUNT(*) FROM {qt(schema, t)}")[0]) for t in LOAD_ORDER]
        mismatch = [(t, n) for t, n in post if n != infos[t].rows]
        if mismatch:
            log.error("커밋 후 재확인에서 행 수가 다른 테이블이 있습니다: %s", mismatch)
            return 1
        log.info("커밋 후 재확인: 7개 테이블 행 수 일치. 총 소요 시간 %s", format_duration(time.perf_counter() - started))
        return 0
    except BaseException:
        open_txn = in_txn or (cnx is not None and cnx.is_connected() and cnx.in_transaction)
        if open_txn and not committed and cnx is not None:
            try:
                cnx.rollback()
                log.error("최종 결과: ROLLBACK 완료 - 데이터가 삽입되지 않았습니다.")
            except MySQLError as rb:
                log.error("ROLLBACK 중 오류: %s (연결이 끊기면 서버가 자동 롤백합니다)", redact(rb))
        elif not committed:
            log.error("DB 변경 전에 중단되었습니다. (변경 없음)")
        raise
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except MySQLError:
                pass
        if cnx is not None and cnx.is_connected():
            cnx.close()
            log.info("MySQL 연결을 종료했습니다.")


def print_plan(infos):
    print("\n테이블별 적재 예정 (CSV 기준)")
    for table in LOAD_ORDER:
        print(f"  {table:<14} {infos[table].rows:>10,}행")


def print_results(results, timings):
    print("\n테이블별 적재 결과 (커밋 전, 트랜잭션 내부)")
    print(f"  {'테이블':<14} {'CSV 행':>10} {'DB 행':>10}  일치  소요")
    for table, csv_rows, db_rows, ok in results:
        print(f"  {table:<14} {csv_rows:>10,} {db_rows:>10,}  {'OK' if ok else 'XX'}   {format_duration(timings[table])}")


def parse_args():
    parser = argparse.ArgumentParser(
        description="SteamMate 전처리 CSV 를 MySQL 에 적재합니다. 모드(--sample/--full)를 반드시 지정해야 합니다.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample", action="store_true", help=f"data/processed/sample/ CSV 를 `{TEST_SCHEMA}` 스키마에 적재")
    mode.add_argument("--full", action="store_true", help="data/processed/ CSV 를 .env 의 DB_NAME 스키마에 적재")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help=f"executemany 배치 크기 (기본 {DEFAULT_BATCH_SIZE:,})")
    parser.add_argument("--dry-run", action="store_true", help="연결/구조/CSV 사전 점검만 수행하고 DB 는 변경하지 않음")
    parser.add_argument("--confirm", default=None, metavar="SCHEMA", help="--full 비대화형 실행용: 대상 스키마 이름을 직접 지정")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size 는 1 이상이어야 합니다.")
    return args


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    args = parse_args()
    try:
        return run(args)
    except PreflightError as exc:
        log.error("사전 점검 실패: %s", redact(exc))
        return 2
    except AbortLoad as exc:
        log.error("적재 중단: %s", redact(exc))
        return 1
    except MySQLError as exc:
        log.error("MySQL 오류 (errno=%s, sqlstate=%s): %s", exc.errno, exc.sqlstate, redact(exc.msg))
        return 1
    except KeyboardInterrupt:
        log.error("사용자에 의해 중단되었습니다.")
        return 1
    except OSError as exc:
        log.error("파일/네트워크 오류: %s", redact(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
