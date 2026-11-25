"""SteamMate MySQL 적재 결과 독립 검증 스크립트 (읽기 전용).

전처리 CSV 와 실제 MySQL 데이터를 직접 비교해 적재 결과를 검증한다.

    python scripts/validate_db.py              # data/processed/ CSV  <->  .env 의 DB_NAME (steammate)
    python scripts/validate_db.py --sample     # data/processed/sample/ CSV  <->  steammate_test
    python scripts/validate_db.py --batch-size 2000

읽기 전용 보장
- 실행하는 SQL 은 SELECT / SHOW 계열과 세션 설정(SET SESSION TRANSACTION READ ONLY) 뿐이다.
  세션을 READ ONLY 로 지정하므로 실수로 쓰기 문장이 실행되어도 서버가 거부한다.
- CSV, SQL, ERD, 기존 Python 파일은 읽기만 한다. 비밀번호/호스트/사용자 정보는 출력하지 않는다.

비교 방식 (약 244만 행을 메모리에 올리지 않기 위한 스트리밍/배치)
- 단일 PK 테이블(game, genre, tag, category): CSV 를 배치 단위로 읽고 배치마다
  `WHERE pk IN (...)` 로 DB 행을 조회해 값 단위로 비교한다. DB 의 추가 행은 PK 목록 스트리밍으로 찾는다.
- 연결 테이블(복합 PK): CSV 가 game_id 단위로 연속되어 있으므로 게임 묶음 단위로
  `WHERE game_id IN (...)` 조회 후 (game_id, 분류 ID) 집합을 비교한다. 누락/추가 행을 모두 잡는다.
- 메모리에는 game_id 집합(약 15만)과 배치 하나, 소규모 분류 사전만 유지한다.
- 예상 행 수는 하드코딩하지 않고 실행 시점의 CSV 에서 계산한다.

판정 기준
- FAIL: CSV 와 DB 불일치(누락/추가/값 불일치), 스키마 불일치, 무결성 위반, 오류
- WARNING: 정보성 이상(예: user 테이블에 데이터 존재, 이상치 개수가 안내값과 다름)
- 유지하기로 한 이상치(avg_playtime > 1,000,000, 이름 "NULL" 등)는 CSV 와 DB 가 같으면 PASS

종료 코드: 0 = PASS 또는 WARNING, 1 = FAIL 존재, 2 = 실행 불가(설정/접속/스키마 파일 오류)
"""

import argparse
import csv
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass

try:
    import mysql.connector
    from dotenv import load_dotenv
    from mysql.connector import Error as MySQLError
except ImportError as exc:  # pragma: no cover
    sys.exit(f"필수 패키지가 없습니다: {exc}. requirements.txt 의 패키지를 설치하세요.")

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from validate_processed import find_latest_schema, parse_schema  # 스키마 SQL 파서 재사용 (읽기 전용)
except ImportError as exc:  # pragma: no cover
    sys.exit(f"scripts/validate_processed.py 를 불러올 수 없습니다: {exc}")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
FULL_DIR = PROJECT_ROOT / "data" / "processed"
SAMPLE_DIR = FULL_DIR / "sample"
REQUIRED_VARS = ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DB_NAME")

TEST_SCHEMA = "steammate_test"
LOAD_TABLES = ("game", "genre", "tag", "category", "game_genre", "game_tag", "game_category")
CATALOG_LINKS = (("genre", "game_genre", "장르"), ("tag", "game_tag", "태그"), ("category", "game_category", "카테고리"))
USER_TABLES = ("user", "user_game")
DEFAULT_BATCH_SIZE = 5000
HIGH_PLAYTIME_THRESHOLD = 1_000_000  # preprocess.py 의 HIGH_PLAYTIME_THRESHOLD 와 동일 (유지 정책 대상)
EXPECTED_OUTLIER_COUNT = 2  # 안내받은 이상치 개수. 다르면 WARNING (CSV 와 DB 가 같으면 FAIL 아님)
EXAMPLES = 5
IDENT_RE = re.compile(r"[0-9A-Za-z_$]{1,64}")
INT_RE = re.compile(r"-?[0-9]+", re.ASCII)
INT_TYPES = {"TINYINT", "SMALLINT", "MEDIUMINT", "INT", "INTEGER", "BIGINT"}

PASS, WARNING, FAIL = "PASS", "WARNING", "FAIL"

# game_name 특수문자 유지 확인: (라벨, CSV 판정 함수, DB 판정 SQL 표현식 또는 None)
SPECIAL_CHARS = (
    ("백슬래시(\\)", lambda s: "\\" in s, "INSTR(BINARY `game_name`, CHAR(92)) > 0"),
    ("큰따옴표(\")", lambda s: '"' in s, "INSTR(BINARY `game_name`, CHAR(34)) > 0"),
    ("작은따옴표(')", lambda s: "'" in s, "INSTR(BINARY `game_name`, CHAR(39)) > 0"),
    ("쉼표(,)", lambda s: "," in s, "INSTR(BINARY `game_name`, CHAR(44)) > 0"),
    ("개행(\\n)", lambda s: "\n" in s, "INSTR(BINARY `game_name`, CHAR(10)) > 0"),
    ("탭(\\t)", lambda s: "\t" in s, "INSTR(BINARY `game_name`, CHAR(9)) > 0"),
    ("비 ASCII", lambda s: len(s.encode("utf-8")) != len(s), "CHAR_LENGTH(`game_name`) <> LENGTH(`game_name`)"),
    ("앞뒤 공백", lambda s: s != s.strip(" "), "BINARY `game_name` <> BINARY TRIM(`game_name`)"),
    ("4바이트 문자", lambda s: any(ord(c) > 0xFFFF for c in s), None),
)


class FatalError(Exception):
    pass


def log(message):
    print(f"  ... {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 공통 유틸
def q(name):
    if not IDENT_RE.fullmatch(name):
        raise FatalError(f"허용되지 않는 식별자입니다: {name!r}")
    return f"`{name}`"


def qt(schema, table):
    return f"{q(schema)}.{q(table)}"


def text(v):
    return v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v


def norm_row(row):
    return tuple(text(v) for v in row)


def short(v, n=70):
    s = v if isinstance(v, str) else repr(v)
    s = s.replace("\r", "\\r").replace("\n", "\\n")
    return s if len(s) <= n else f"{s[:n]}...(+{len(s) - n}자)"


def show(v):
    """NULL 과 문자열 'NULL' 이 구분되도록 repr 로 표시한다."""
    return "<SQL NULL>" if v is None else short(repr(v), 70)


def format_duration(seconds):
    m, s = divmod(int(seconds), 60)
    return f"{m}분 {s}초" if m else f"{seconds:.1f}초"


def human_size(n):
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:,.2f} {unit}"
        size /= 1024


class Redactor:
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


class Findings:
    def __init__(self):
        self.items = []  # (status, section, name, detail)

    def add(self, status, section, name, detail=""):
        self.items.append((status, section, name, detail))

    def count(self, status):
        return sum(1 for i in self.items if i[0] == status)

    def worst(self):
        return FAIL if self.count(FAIL) else (WARNING if self.count(WARNING) else PASS)


# ---------------------------------------------------------------- 설정 / 연결
def load_config():
    if not ENV_PATH.is_file():
        raise FatalError(f".env 파일을 찾을 수 없습니다: {ENV_PATH}")
    load_dotenv(ENV_PATH)
    missing = [n for n in REQUIRED_VARS if not os.getenv(n)]
    if missing:
        raise FatalError(f".env 에 누락된 항목: {', '.join(missing)}")
    try:
        port = int(os.environ["DB_PORT"])
    except ValueError:
        raise FatalError("DB_PORT 는 정수여야 합니다.") from None
    config = {"host": os.environ["DB_HOST"], "port": port, "user": os.environ["DB_USER"],
              "password": os.environ["DB_PASSWORD"]}
    redact.register(config["host"], config["user"], config["password"])
    return config, os.environ["DB_NAME"]


# ---------------------------------------------------------------- CSV 변환
def make_conv(col):
    t = col.type
    if t in INT_TYPES:
        def conv_int(v):
            if not INT_RE.fullmatch(v):
                raise ValueError("정수가 아님")
            return int(v)
        return conv_int
    if t == "DATE":
        return lambda v: datetime.strptime(v, "%Y-%m-%d").date()
    if t in ("DECIMAL", "NUMERIC"):
        def conv_dec(v):
            try:
                return Decimal(v)
            except InvalidOperation:
                raise ValueError("DECIMAL 아님") from None
        return conv_dec
    return lambda v: v


@dataclass
class TableCmp:
    table: str
    path: Path = None
    csv_rows: int = 0
    csv_errors: int = 0
    csv_dups: int = 0
    header_ok: bool = True
    db_rows: int = 0
    missing: int = 0
    extra: int = 0
    mismatch: int = 0
    mismatch_cols: Counter = field(default_factory=Counter)
    examples: dict = field(default_factory=lambda: {"csv": [], "missing": [], "extra": [], "mismatch": [], "dup": []})
    seconds: float = 0.0
    noncontiguous: bool = False
    inconclusive: str = ""
    # 후속 검증용 CSV 파생 정보
    ids: set = field(default_factory=set)  # 단일 PK 값
    small_rows: dict = field(default_factory=dict)  # 분류 테이블: id -> 행
    linked_games: set = field(default_factory=set)  # 연결 테이블: CSV 에 등장한 game_id
    other_counts: Counter = field(default_factory=Counter)  # 연결 테이블: 분류 ID 별 CSV 행 수
    probe: dict = field(default_factory=dict)  # game_id -> {분류 ID}

    def note(self, kind, message):
        if len(self.examples[kind]) < EXAMPLES:
            self.examples[kind].append(message)


def read_csv(path, table_def, res):
    """CSV 를 순차적으로 읽어 변환된 튜플을 생성한다. 변환 오류 행은 res 에 기록하고 건너뛴다."""
    cols = list(table_def.columns.values())
    names = [c.name for c in cols]
    convs = [make_conv(c) for c in cols]
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f, strict=True)
        if reader.fieldnames != names:
            res.header_ok = False
            res.note("csv", f"헤더 불일치: CSV={reader.fieldnames} / 스키마={names}")
            return
        for rec in reader:
            res.csv_rows += 1
            try:
                if None in rec:
                    raise ValueError("필드 수 초과")
                row = []
                for col, conv in zip(cols, convs):
                    v = rec[col.name]
                    if v is None:
                        raise ValueError(f"`{col.name}` 누락")
                    if v == "":
                        if not col.nullable:
                            raise ValueError(f"NOT NULL `{col.name}` 비어 있음")
                        row.append(None)
                    else:
                        row.append(conv(v))
                yield tuple(row)
            except ValueError as exc:
                res.csv_errors += 1
                res.note("csv", f"줄 {reader.line_num}: {exc}")


def pick_rows(path, table_def, total):
    """CSV 의 첫 행 / 중간 행 / 마지막 행을 (행 번호, 변환된 튜플) 로 반환한다."""
    if not total:
        return []
    wanted = sorted({0, total // 2, total - 1})
    dummy = TableCmp(table_def.name)
    picked = []
    for i, row in enumerate(read_csv(path, table_def, dummy)):
        if i in wanted:
            picked.append((i + 1, row))
        if i >= wanted[-1]:
            break
    return picked


# ---------------------------------------------------------------- DB 질의 도우미
def q_all(cursor, sql, params=None):
    cursor.execute(sql, params or ())
    return cursor.fetchall()


def q_one(cursor, sql, params=None):
    cursor.execute(sql, params or ())
    row = cursor.fetchone()
    cursor.fetchall()  # 남은 결과가 있다면 비워 다음 질의와 섞이지 않게 한다
    return row


def in_list(n):
    return ", ".join(["%s"] * n)


# ---------------------------------------------------------------- 1. 스키마 검증
def check_schema(cursor, db, spec, fnd):
    sec = "스키마"
    version = text(q_one(cursor, "SELECT VERSION()")[0])
    cs, coll = (text(v) for v in q_one(
        cursor, "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA "
                "WHERE SCHEMA_NAME = %s", (db,)))
    fnd.add(PASS, sec, "대상", f"스키마 `{db}` | 서버 {version} | 기본 charset/collation {cs}/{coll} | "
                             f"기준 SQL {spec.path.name}")
    if cs.lower() != "utf8mb4":
        fnd.add(FAIL, sec, "charset", f"스키마 기본 charset 이 utf8mb4 가 아님: {cs}")

    expected = list(spec.tables)
    rows = q_all(cursor, "SELECT TABLE_NAME, ENGINE FROM information_schema.TABLES "
                         "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'", (db,))
    actual_tables = {text(r[0]): text(r[1]) for r in rows}
    missing = [t for t in expected if t not in actual_tables]
    extra = [t for t in actual_tables if t not in expected]
    if missing:
        fnd.add(FAIL, sec, "테이블 존재", f"없는 테이블: {', '.join(missing)}")
    else:
        fnd.add(PASS, sec, "테이블 존재", f"{len(expected)}개 모두 존재: {', '.join(expected)}")
    if extra:
        fnd.add(WARNING, sec, "추가 테이블", f"스키마 파일에 없는 테이블: {', '.join(extra)}")
    present = [t for t in expected if t in actual_tables]
    if not present:
        return

    ph = in_list(len(present))
    col_rows = q_all(cursor, f"SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, EXTRA, CHARACTER_SET_NAME "
                             f"FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({ph}) "
                             f"ORDER BY TABLE_NAME, ORDINAL_POSITION", (db, *present))
    actual_cols = {}
    for t, c, ctype, nullable, extra_col, cset in col_rows:
        ctype = re.sub(r"^(tinyint|smallint|mediumint|int|bigint)\(\d+\)", r"\1", text(ctype).lower())
        actual_cols.setdefault(text(t), []).append(
            (text(c), ctype, text(nullable) == "YES", "auto_increment" in text(extra_col).lower(), text(cset)))

    idx_rows = q_all(cursor, f"SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME FROM information_schema.STATISTICS "
                             f"WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ({ph}) ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX",
                     (db, *present))
    indexes = {}
    for t, idx, non_unique, c in idx_rows:
        entry = indexes.setdefault((text(t), text(idx)), [int(non_unique), []])
        entry[1].append(text(c))

    fk_rows = q_all(cursor, f"SELECT TABLE_NAME, CONSTRAINT_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
                            f"FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL "
                            f"AND TABLE_NAME IN ({ph}) ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION", (db, *present))
    fks = {}
    for t, cons, c, rt, rc in fk_rows:
        entry = fks.setdefault((text(t), text(cons)), [text(rt), [], []])
        entry[1].append(text(c))
        entry[2].append(text(rc))
    rule_rows = q_all(cursor, "SELECT TABLE_NAME, CONSTRAINT_NAME, DELETE_RULE, UPDATE_RULE "
                              "FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA = %s", (db,))
    rules = {(text(t), text(c)): (text(d), text(u)) for t, c, d, u in rule_rows}

    for name in present:
        table = spec.tables[name]
        problems = []
        if (actual_tables[name] or "").lower() != "innodb":
            problems.append(f"ENGINE 이 InnoDB 가 아님: {actual_tables[name]}")
        got = actual_cols.get(name, [])
        if [g[0] for g in got] != list(table.columns):
            problems.append(f"컬럼 목록/순서 불일치: DB={[g[0] for g in got]} / 기대={list(table.columns)}")
        else:
            for col, (_n, ctype, nullable, auto, cset) in zip(table.columns.values(), got):
                want = col.type.lower() + (f"({','.join(str(a) for a in col.args)})" if col.args else "")
                if col.unsigned:
                    want += " unsigned"
                if ctype != want:
                    problems.append(f"`{col.name}` 타입 불일치: DB={ctype} / 기대={want}")
                if nullable != col.nullable:
                    problems.append(f"`{col.name}` NULL 허용 불일치: DB={'NULL' if nullable else 'NOT NULL'}")
                if auto != col.auto_increment:
                    problems.append(f"`{col.name}` AUTO_INCREMENT 불일치: DB={auto}")
                if col.type in ("VARCHAR", "CHAR") and (cset or "").lower() != "utf8mb4":
                    problems.append(f"`{col.name}` charset 이 utf8mb4 가 아님: {cset}")
        pk = indexes.get((name, "PRIMARY"))
        if not pk or tuple(pk[1]) != table.pk:
            problems.append(f"PRIMARY KEY 불일치: DB={pk[1] if pk else None} / 기대={list(table.pk)}")
        for _uname, ucols in table.uniques:
            if not any(t == name and v[0] == 0 and tuple(v[1]) == ucols for (t, _i), v in indexes.items()):
                problems.append(f"UNIQUE 인덱스 {list(ucols)} 없음")
        have = {(tuple(v[1]), v[0], tuple(v[2])): c for (t, c), v in fks.items() if t == name}
        want_fks = {(fk.cols, fk.ref_table, fk.ref_cols): fk.name for fk in table.fks}
        for key in sorted(set(want_fks) - set(have)):
            problems.append(f"FOREIGN KEY 없음: {key[0]} -> {key[1]}{key[2]}")
        for key in sorted(set(have) - set(want_fks)):
            problems.append(f"스키마 파일에 없는 FOREIGN KEY: {key[0]} -> {key[1]}{key[2]}")
        warn = []
        for key, cname in have.items():
            if key in want_fks and want_fks[key] != cname:
                warn.append(f"FK 이름 다름: DB={cname} / 기대={want_fks[key]}")
            rule = rules.get((name, cname))
            if rule and rule != ("NO ACTION", "NO ACTION"):
                warn.append(f"{cname} ON DELETE/UPDATE 규칙이 NO ACTION 이 아님: {rule}")
        desc = (f"컬럼 {len(table.columns)}개, PK {list(table.pk)}, UNIQUE {[list(u[1]) for u in table.uniques]}, "
                f"FK {len(table.fks)}개")
        if problems:
            fnd.add(FAIL, sec, name, "\n".join(problems))
        else:
            fnd.add(PASS, sec, name, desc)
        if warn:
            fnd.add(WARNING, sec, f"{name} (FK 세부)", "\n".join(warn))
    game_name = next((g for g in actual_cols.get("game", []) if g[0] == "game_name"), None)
    if game_name:
        fnd.add(PASS if game_name[1] == "varchar(500)" else FAIL, sec, "game.game_name", f"{game_name[1]}")


# ---------------------------------------------------------------- 2~4. 데이터 비교
def compare_single_pk(cursor, db, table_def, path, batch, hook=None, keep_rows=False):
    name = table_def.name
    res = TableCmp(name, path)
    started = time.perf_counter()
    cols = list(table_def.columns.values())
    names = [c.name for c in cols]
    pk = table_def.pk[0]
    pk_i = names.index(pk)
    select = f"SELECT {', '.join(q(n) for n in names)} FROM {qt(db, name)} WHERE {q(pk)} IN (%s)"
    chunk = []

    def flush():
        if not chunk:
            return
        keys = sorted({r[pk_i] for r in chunk})
        db_map = {}
        for r in q_all(cursor, select % in_list(len(keys)), keys):
            r = norm_row(r)
            db_map[r[pk_i]] = r
        for r in chunk:
            d = db_map.get(r[pk_i])
            if d is None:
                res.missing += 1
                res.note("missing", f"{pk}={r[pk_i]}")
            elif d != r:
                res.mismatch += 1
                diff = [(n, a, b) for n, a, b in zip(names, r, d) if a != b]
                for n, _a, _b in diff:
                    res.mismatch_cols[n] += 1
                n, a, b = diff[0]
                res.note("mismatch", f"{pk}={r[pk_i]} `{n}`: CSV={show(a)} / DB={show(b)}")
        chunk.clear()

    for row in read_csv(path, table_def, res):
        key = row[pk_i]
        if key in res.ids:
            res.csv_dups += 1
            res.note("dup", f"{pk}={key}")
        res.ids.add(key)
        if keep_rows:
            res.small_rows[key] = row
        if hook:
            hook(row)
        chunk.append(row)
        if len(chunk) >= batch:
            flush()
        if res.csv_rows % 100_000 == 0:
            log(f"{name}: CSV {res.csv_rows:,}행 비교")
    flush()

    res.db_rows = q_one(cursor, f"SELECT COUNT(*) FROM {qt(db, name)}")[0]
    cursor.execute(f"SELECT {q(pk)} FROM {qt(db, name)} ORDER BY {q(pk)}")
    while True:
        rows = cursor.fetchmany(50_000)
        if not rows:
            break
        for (v,) in rows:
            if v not in res.ids:
                res.extra += 1
                res.note("extra", f"{pk}={v}")
    res.seconds = time.perf_counter() - started
    return res


def compare_links(cursor, db, table_def, path, batch, probe_ids):
    name = table_def.name
    res = TableCmp(name, path)
    started = time.perf_counter()
    names = list(table_def.columns)
    gi = names.index("game_id")
    oi = 1 - gi
    select = (f"SELECT {q(names[gi])}, {q(names[oi])} FROM {qt(db, name)} WHERE {q('game_id')} IN (%s)")
    buf = []
    closed = set()
    db_seen = 0
    current = None

    def flush():
        nonlocal db_seen
        if not buf:
            return
        games = sorted({r[gi] for r in buf})
        db_set = {norm_row(r) for r in q_all(cursor, select % in_list(len(games)), games)}
        csv_set = set(buf)
        res.csv_dups += len(buf) - len(csv_set)
        for r in sorted(csv_set - db_set)[:EXAMPLES - len(res.examples["missing"])]:
            res.note("missing", f"{r}")
        res.missing += len(csv_set - db_set)
        for r in sorted(db_set - csv_set)[:EXAMPLES - len(res.examples["extra"])]:
            res.note("extra", f"{r}")
        res.extra += len(db_set - csv_set)
        db_seen += len(db_set)
        buf.clear()

    for row in read_csv(path, table_def, res):
        gid, oid = row[gi], row[oi]
        if gid != current:
            if current is not None:
                closed.add(current)
                if len(buf) >= batch:
                    flush()
            if gid in closed:
                res.noncontiguous = True
            current = gid
            res.linked_games.add(gid)
        buf.append(row)
        res.other_counts[oid] += 1
        if gid in probe_ids:
            res.probe.setdefault(gid, set()).add(oid)
        if res.csv_rows % 200_000 == 0:
            log(f"{name}: CSV {res.csv_rows:,}행 비교")
    flush()

    res.db_rows = q_one(cursor, f"SELECT COUNT(*) FROM {qt(db, name)}")[0]
    hidden = res.db_rows - db_seen  # CSV 에 등장하지 않는 game_id 의 DB 행
    if hidden > 0:
        res.extra += hidden
        res.note("extra", f"CSV 에 없는 game_id 에 속한 DB 행 {hidden:,}개")
    if res.noncontiguous:
        res.inconclusive = "CSV 가 game_id 단위로 연속되어 있지 않아 '추가 행' 판정이 불완전할 수 있음"
    res.seconds = time.perf_counter() - started
    return res


def cmp_findings(res, fnd):
    sec = "데이터 비교"
    t = res.table
    if not res.header_ok:
        fnd.add(FAIL, sec, t, "\n".join(res.examples["csv"]))
        return
    count_ok = res.csv_rows - res.csv_errors == res.db_rows
    fnd.add(PASS if res.csv_rows == res.db_rows and not res.csv_errors else FAIL, "건수", t,
            f"CSV {res.csv_rows:,}행 / MySQL {res.db_rows:,}행" + (" (일치)" if count_ok and not res.csv_errors else " (불일치)")
            + f" | CSV 크기 {human_size(res.path.stat().st_size)}")
    problems = []
    if res.csv_errors:
        problems.append(f"CSV 변환 오류 {res.csv_errors:,}건: " + " / ".join(res.examples["csv"]))
    if res.missing:
        problems.append(f"MySQL 에 누락된 행 {res.missing:,}개: " + " / ".join(res.examples["missing"]))
    if res.extra:
        problems.append(f"MySQL 에만 있는 추가 행 {res.extra:,}개: " + " / ".join(res.examples["extra"]))
    if res.mismatch:
        problems.append(f"값 불일치 행 {res.mismatch:,}개 (컬럼별 {dict(res.mismatch_cols)}): " + " / ".join(res.examples["mismatch"]))
    if res.csv_dups:
        problems.append(f"CSV 내 PK 중복 {res.csv_dups:,}건: " + " / ".join(res.examples["dup"]))
    if problems:
        fnd.add(FAIL, sec, t, "\n".join(problems))
    else:
        fnd.add(PASS, sec, t, f"{res.csv_rows:,}행 전부 PK 기준 일치 (누락 0, 추가 0, 값 불일치 0) | {format_duration(res.seconds)}")
    if res.inconclusive:
        fnd.add(WARNING, sec, t, res.inconclusive)


# ---------------------------------------------------------------- 5~7. 무결성
def db_integrity(cursor, db, spec, fnd):
    sec = "무결성"
    for name in LOAD_TABLES:
        table = spec.tables[name]
        pk_cols = ", ".join(q(c) for c in table.pk)
        dup = q_one(cursor, f"SELECT COUNT(*) FROM (SELECT 1 FROM {qt(db, name)} GROUP BY {pk_cols} HAVING COUNT(*) > 1) d")[0]
        fnd.add(PASS if dup == 0 else FAIL, sec, f"{name} PK 중복", "중복 없음" if dup == 0 else f"중복 그룹 {dup:,}개")
    for name, table in spec.tables.items():
        for fk in table.fks:
            cond = " AND ".join(f"c.{q(a)} = p.{q(b)}" for a, b in zip(fk.cols, fk.ref_cols))
            orphans = q_one(cursor, f"SELECT COUNT(*) FROM {qt(db, name)} c LEFT JOIN {qt(db, fk.ref_table)} p ON {cond} "
                                    f"WHERE p.{q(fk.ref_cols[0])} IS NULL")[0]
            fnd.add(PASS if orphans == 0 else FAIL, sec, f"{name}.{','.join(fk.cols)} -> {fk.ref_table} FK",
                    "고아 행 없음" if orphans == 0 else f"고아 행 {orphans:,}개")
    for catalog, _link, label in CATALOG_LINKS:
        col = next(c for c in spec.tables[catalog].columns if c.endswith("_name"))
        distinct, total = q_one(cursor, f"SELECT COUNT(DISTINCT {q(col)}), COUNT(*) FROM {qt(db, catalog)}")
        fnd.add(PASS if distinct == total else FAIL, sec, f"{catalog}.{col} UNIQUE",
                f"{label} 이름 {total:,}개 모두 고유 (collation 기준)" if distinct == total else f"고유 {distinct:,} / 전체 {total:,}")


def csv_fk_checks(results, fnd):
    sec = "무결성"
    game_ids = results["game"].ids
    for catalog, link, label in CATALOG_LINKS:
        res = results[link]
        orphan_games = len(res.linked_games - game_ids)
        orphan_other = len(set(res.other_counts) - results[catalog].ids)
        ok = orphan_games == 0 and orphan_other == 0
        fnd.add(PASS if ok else FAIL, sec, f"CSV {link} 참조",
                "CSV 의 game_id / 분류 ID 모두 부모 CSV 에 존재" if ok
                else f"부모 CSV 에 없는 game_id {orphan_games:,}개, {label} ID {orphan_other:,}개")


# ---------------------------------------------------------------- 8. NULL / 정책 / 특수문자
class GameStats:
    def __init__(self, table_def, today):
        names = list(table_def.columns)
        self.i = {n: names.index(n) for n in names}
        self.today = today
        self.nulls = Counter()
        self.literal_null_ids = []
        self.literal_str = Counter()  # nullable 문자열 컬럼의 문자열 'NULL'
        self.empty_str = Counter()
        self.price_zero = self.playtime_zero = self.future = 0
        self.outliers = []
        self.special = Counter()
        self.nullable = [c.name for c in table_def.columns.values() if c.nullable]
        self.str_nullable = [c.name for c in table_def.columns.values() if c.nullable and c.type == "VARCHAR"]

    def add(self, row):
        i = self.i
        for n in self.nullable:
            if row[i[n]] is None:
                self.nulls[n] += 1
        for n in self.str_nullable:
            v = row[i[n]]
            if v == "NULL":
                self.literal_str[n] += 1
            elif v == "":
                self.empty_str[n] += 1
        name = row[i["game_name"]]
        if name == "NULL":
            self.literal_null_ids.append(row[i["game_id"]])
        price = row[i["price"]]
        if price is not None and price == 0:
            self.price_zero += 1
        play = row[i["avg_playtime"]]
        if play is not None:
            if play == 0:
                self.playtime_zero += 1
            if play > HIGH_PLAYTIME_THRESHOLD:
                self.outliers.append((row[i["game_id"]], name, play))
        rd = row[i["release_date"]]
        if rd is not None and rd > self.today:
            self.future += 1
        for label, fn, _sql in SPECIAL_CHARS:
            if fn(name):
                self.special[label] += 1


def policy_checks(cursor, db, stats, today, fnd):
    sec = "NULL·정책"
    g = qt(db, "game")

    # SQL NULL 개수
    exprs = ", ".join(f"COALESCE(SUM({q(n)} IS NULL), 0)" for n in stats.nullable)
    got = q_one(cursor, f"SELECT {exprs} FROM {g}")
    bad = [f"`{n}` CSV {stats.nulls[n]:,} / DB {int(v):,}" for n, v in zip(stats.nullable, got) if int(v) != stats.nulls[n]]
    fnd.add(FAIL if bad else PASS, sec, "SQL NULL 개수",
            "; ".join(bad) if bad else ", ".join(f"{n} {stats.nulls[n]:,}" for n in stats.nullable) + " (CSV 와 DB 일치)")

    # 문자열 'NULL' / 빈 문자열 구분
    db_literal = [r[0] for r in q_all(cursor, f"SELECT `game_id` FROM {g} WHERE BINARY `game_name` = 'NULL' ORDER BY `game_id`")]
    ok = db_literal == sorted(stats.literal_null_ids)
    fnd.add(PASS if ok else FAIL, sec, "game_name 문자열 \"NULL\"",
            f"AppID {db_literal} 이(가) SQL NULL 이 아닌 실제 문자열로 유지됨 (CSV 와 일치)" if ok
            else f"CSV {sorted(stats.literal_null_ids)} / DB {db_literal}")
    for n in stats.str_nullable:
        lit = q_one(cursor, f"SELECT COALESCE(SUM(BINARY {q(n)} = 'NULL'), 0), COALESCE(SUM({q(n)} = ''), 0) FROM {g}")
        ok = (int(lit[0]), int(lit[1])) == (stats.literal_str[n], stats.empty_str[n])
        fnd.add(PASS if ok else FAIL, sec, f"{n} 문자열 'NULL'/빈 문자열",
                f"문자열 'NULL' {int(lit[0])}건, 빈 문자열 {int(lit[1])}건 (CSV 와 일치; 빈 필드는 모두 SQL NULL)" if ok
                else f"CSV (NULL문자열 {stats.literal_str[n]}, 빈값 {stats.empty_str[n]}) / DB ({int(lit[0])}, {int(lit[1])})")

    # 가격 0, 플레이 시간 0, 미래 출시일
    for label, sql, params, want in (
        ("가격 0 유지", f"SELECT COUNT(*) FROM {g} WHERE `price` = 0", (), stats.price_zero),
        ("avg_playtime 0 유지", f"SELECT COUNT(*) FROM {g} WHERE `avg_playtime` = 0", (), stats.playtime_zero),
        ("미래 출시일 유지", f"SELECT COUNT(*) FROM {g} WHERE `release_date` > %s", (today,), stats.future),
    ):
        have = q_one(cursor, sql, params)[0]
        fnd.add(PASS if have == want else FAIL, sec, label,
                f"{have:,}건 (CSV {want:,}건과 일치)" + (f", 기준일 {today}" if params else "") if have == want
                else f"CSV {want:,}건 / DB {have:,}건")

    # avg_playtime 이상치 (유지 정책 대상: CSV 와 같으면 PASS)
    db_out = [(r[0], text(r[1]), r[2]) for r in q_all(
        cursor, f"SELECT `game_id`, `game_name`, `avg_playtime` FROM {g} WHERE `avg_playtime` > %s ORDER BY `game_id`",
        (HIGH_PLAYTIME_THRESHOLD,))]
    csv_out = sorted(stats.outliers)
    desc = ", ".join(f"AppID {a} {n!r} ({p:,})" for a, n, p in db_out) or "없음"
    fnd.add(PASS if db_out == csv_out else FAIL, sec, f"avg_playtime > {HIGH_PLAYTIME_THRESHOLD:,} 이상치 유지",
            f"{len(db_out)}건 원본 값 그대로 유지: {desc}" if db_out == csv_out else f"CSV {csv_out} / DB {db_out}")
    if len(db_out) != EXPECTED_OUTLIER_COUNT:
        fnd.add(WARNING, sec, "이상치 개수", f"안내된 {EXPECTED_OUTLIER_COUNT}건과 다름: {len(db_out)}건 (CSV 와 DB 는 일치)")

    # game_name 특수문자 (값 단위 비교는 이미 통과; 건수도 CSV/DB 대조)
    sql_items = [(label, expr) for label, _fn, expr in SPECIAL_CHARS if expr]
    exprs = ", ".join(f"COALESCE(SUM({expr}), 0)" for _l, expr in sql_items)
    got = q_one(cursor, f"SELECT {exprs} FROM {g}")
    bad, parts = [], []
    for (label, _expr), v in zip(sql_items, got):
        parts.append(f"{label} {int(v):,}")
        if int(v) != stats.special[label]:
            bad.append(f"{label}: CSV {stats.special[label]:,} / DB {int(v):,}")
    parts.append(f"4바이트 문자 {stats.special['4바이트 문자']:,}(값 일치 비교로 확인)")
    fnd.add(FAIL if bad else PASS, sec, "game_name 특수문자 유지",
            "; ".join(bad) if bad else "CSV 와 DB 건수 일치 | " + ", ".join(parts))


# ---------------------------------------------------------------- 9~10. 연결 관계 / 분류 없는 게임
def link_checks(cursor, db, spec, results, probe_ids, fnd):
    sec = "연결·JOIN"
    game_ids = results["game"].ids
    all_linked = set()
    for catalog, link, label in CATALOG_LINKS:
        res, cat = results[link], results[catalog]
        cat_pk = spec.tables[catalog].pk[0]
        name_col = next(c for c in spec.tables[catalog].columns if c.endswith("_name"))
        rows = q_all(cursor, f"SELECT l.{q(cat_pk)}, COUNT(*) FROM {qt(db, link)} l "
                             f"JOIN {qt(db, catalog)} c ON c.{q(cat_pk)} = l.{q(cat_pk)} "
                             f"JOIN {qt(db, 'game')} g ON g.`game_id` = l.`game_id` GROUP BY l.{q(cat_pk)}")
        db_counts = {r[0]: int(r[1]) for r in rows}
        csv_counts = dict(res.other_counts)
        diff = [k for k in set(db_counts) | set(csv_counts) if db_counts.get(k, 0) != csv_counts.get(k, 0)]
        joined = sum(db_counts.values())
        top = sorted(csv_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        top_text = ", ".join(f"{cat.small_rows[k][1]!r}={v:,}" for k, v in top if k in cat.small_rows)
        if diff or joined != res.csv_rows:
            fnd.add(FAIL, sec, f"{label}별 JOIN 건수",
                    f"{len(diff)}개 {label} 의 건수 불일치 (예: " + ", ".join(
                        f"id {k}: CSV {csv_counts.get(k, 0):,}/DB {db_counts.get(k, 0):,}" for k in sorted(diff)[:EXAMPLES])
                    + f") | JOIN 합계 {joined:,} / CSV {res.csv_rows:,}")
        else:
            fnd.add(PASS, sec, f"{label}별 JOIN 건수",
                    f"{label} {len(db_counts):,}개 사용, game-{link}-{catalog} JOIN 합계 {joined:,}행 = CSV (유실 없음) | 상위: {top_text}")
        unused = len(cat.ids - set(csv_counts))
        fnd.add(PASS if unused == 0 else WARNING, sec, f"미사용 {label}",
                "모든 항목이 1건 이상 연결됨" if unused == 0 else f"연결 레코드가 없는 {label} {unused:,}개 (CSV 기준)")

        # 분류 없는 게임 수
        csv_missing = len(game_ids - res.linked_games)
        db_missing = q_one(cursor, f"SELECT COUNT(*) FROM {qt(db, 'game')} g WHERE NOT EXISTS "
                                   f"(SELECT 1 FROM {qt(db, link)} l WHERE l.`game_id` = g.`game_id`)")[0]
        total = len(game_ids)
        fnd.add(PASS if csv_missing == db_missing else FAIL, sec, f"{label} 없는 게임 수",
                f"{db_missing:,}개 / 전체 {total:,}개 ({db_missing / total * 100:.2f}%) — CSV 와 일치" if csv_missing == db_missing
                else f"CSV {csv_missing:,} / DB {db_missing:,}")
        all_linked |= res.linked_games

    csv_none = len(game_ids - all_linked)
    db_none = q_one(cursor, f"SELECT COUNT(*) FROM {qt(db, 'game')} g WHERE "
                            + " AND ".join(f"NOT EXISTS (SELECT 1 FROM {qt(db, l)} x WHERE x.`game_id` = g.`game_id`)"
                                           for _c, l, _lb in CATALOG_LINKS))[0]
    fnd.add(PASS if csv_none == db_none else FAIL, sec, "세 분류 모두 없는 게임 수",
            f"{db_none:,}개 — CSV 와 일치" if csv_none == db_none else f"CSV {csv_none:,} / DB {db_none:,}")

    # 대표 게임 JOIN (이름 기준 비교)
    if not probe_ids:
        return
    ph = in_list(len(probe_ids))
    for catalog, link, label in CATALOG_LINKS:
        res, cat = results[link], results[catalog]
        cat_pk = spec.tables[catalog].pk[0]
        name_col = next(c for c in spec.tables[catalog].columns if c.endswith("_name"))
        rows = q_all(cursor, f"SELECT l.`game_id`, c.{q(name_col)} FROM {qt(db, link)} l "
                             f"JOIN {qt(db, catalog)} c ON c.{q(cat_pk)} = l.{q(cat_pk)} WHERE l.`game_id` IN ({ph})",
                     sorted(probe_ids))
        db_names = {}
        for gid, nm in rows:
            db_names.setdefault(gid, set()).add(text(nm))
        bad = []
        for gid in sorted(probe_ids):
            want = {cat.small_rows[o][1] for o in res.probe.get(gid, set()) if o in cat.small_rows}
            if db_names.get(gid, set()) != want:
                bad.append(f"AppID {gid}: CSV {sorted(want)} / DB {sorted(db_names.get(gid, set()))}")
        sample = "; ".join(f"AppID {gid}: {sorted(db_names.get(gid, set()))[:4]}" for gid in sorted(probe_ids))
        fnd.add(FAIL if bad else PASS, sec, f"대표 게임 {label} JOIN",
                "\n".join(bad) if bad else f"{len(probe_ids)}개 게임의 JOIN 결과가 CSV 와 일치 | {sample}")


def user_checks(cursor, db, spec, fnd):
    sec = "user 테이블"
    for name in USER_TABLES:
        if name not in spec.tables:
            continue
        n = q_one(cursor, f"SELECT COUNT(*) FROM {qt(db, name)}")[0]
        fnd.add(PASS if n == 0 else WARNING, sec, name,
                "비어 있음 (0행)" if n == 0 else f"{n:,}행 존재 — 적재 대상이 아니므로 확인 필요 (이후 사용자 데이터를 넣었다면 정상)")


# ---------------------------------------------------------------- 12. 대표 레코드
def print_samples(cursor, db, spec, results, samples):
    print("\n" + "=" * 78)
    print("테이블별 대표 레코드 (첫 행 / 중간 행 / 마지막 행, MySQL 에서 다시 조회한 값)")
    print("=" * 78)
    for name in LOAD_TABLES:
        table = spec.tables[name]
        names = list(table.columns)
        print(f"- {name} (CSV {results[name].csv_rows:,}행 / DB {results[name].db_rows:,}행)")
        for rownum, row in samples.get(name, []):
            where = " AND ".join(f"{q(c)} = %s" for c in table.pk)
            params = [row[names.index(c)] for c in table.pk]
            found = q_one(cursor, f"SELECT {', '.join(q(n) for n in names)} FROM {qt(db, name)} WHERE {where}", params)
            if found is None:
                print(f"    #{rownum}: DB 에서 찾을 수 없음 (PK {params})")
                continue
            drow = norm_row(found)
            pairs = ", ".join(f"{n}={show(v)}" for n, v in zip(names, drow))
            print(f"    #{rownum} [{'일치' if drow == row else '불일치'}]: {pairs}")


# ---------------------------------------------------------------- 출력
def render(fnd, sections):
    for sec in sections:
        items = [i for i in fnd.items if i[1] == sec]
        if not items:
            continue
        print("\n" + "=" * 78)
        print(f"[{sec}]")
        print("=" * 78)
        for status, _s, name, detail in items:
            lines = detail.split("\n") if detail else [""]
            print(f"[{status:<7}] {name}: {lines[0]}")
            for line in lines[1:]:
                print(f"            {line}")


def render_summary(fnd, timings, total_seconds):
    print("\n" + "=" * 78)
    print("검증 소요 시간")
    print("=" * 78)
    for name, seconds in timings.items():
        print(f"  {name:<16} {format_duration(seconds)}")
    print(f"  {'전체':<16} {format_duration(total_seconds)}")
    print("\n" + "=" * 78)
    print("최종 검증 요약")
    print("=" * 78)
    for status in (FAIL, WARNING):
        for st, sec, name, detail in fnd.items:
            if st == status:
                print(f"  [{status}] {sec} / {name}: {detail.split(chr(10))[0][:150]}")
    print(f"\n  PASS {fnd.count(PASS)}건 | WARNING {fnd.count(WARNING)}건 | FAIL {fnd.count(FAIL)}건")
    print(f"  ==> 최종 판정: {fnd.worst()}")
    print("  (유지하기로 결정한 이상치/이름 \"NULL\" 은 CSV 와 DB 가 같으면 PASS 로 판정합니다.)")


def parse_args():
    parser = argparse.ArgumentParser(description="SteamMate MySQL 적재 결과 독립 검증 (읽기 전용)")
    parser.add_argument("--sample", action="store_true",
                        help=f"data/processed/sample/ CSV 를 `{TEST_SCHEMA}` 와 비교 (기본: data/processed/ 와 .env 의 DB_NAME)")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help=f"비교 배치 크기 (기본 {DEFAULT_BATCH_SIZE:,})")
    parser.add_argument("--schema", type=Path, default=None, help="기준 SQL 파일 (기본: sql/ 의 최신 .sql)")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size 는 1 이상이어야 합니다.")
    return args


def run(args):
    started = time.perf_counter()
    config, env_db = load_config()
    directory = SAMPLE_DIR if args.sample else FULL_DIR
    db = TEST_SCHEMA if args.sample else env_db
    q(db)
    schema_path = (args.schema or find_latest_schema()).resolve()
    if not schema_path.is_file():
        raise FatalError(f"스키마 파일이 없습니다: {schema_path}")
    spec = parse_schema(schema_path)
    for name in (*LOAD_TABLES, *USER_TABLES):
        if name not in spec.tables:
            raise FatalError(f"스키마 파일에 테이블 `{name}` 이(가) 없습니다: {schema_path.name}")
    for name in LOAD_TABLES:
        if not (directory / f"{name}.csv").is_file():
            raise FatalError(f"CSV 파일이 없습니다: {directory / (name + '.csv')}")
    print(f"모드: {'SAMPLE' if args.sample else 'FULL'} | 대상 스키마: {db} | CSV: {directory.relative_to(PROJECT_ROOT)} | "
          f"배치 {args.batch_size:,} | 읽기 전용")

    fnd = Findings()
    timings = {}
    cnx = cursor = None
    try:
        cnx = mysql.connector.connect(**config, charset="utf8mb4", autocommit=True, connection_timeout=10)
        cursor = cnx.cursor()
        exists = q_one(cursor, "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (db,))[0]
        if not exists:
            raise FatalError(f"스키마 `{db}` 가 존재하지 않습니다.")
        cursor.execute("SET SESSION TRANSACTION READ ONLY")
        ro = q_one(cursor, "SELECT @@session.transaction_read_only")[0]
        if int(ro) != 1:
            fnd.add(WARNING, "스키마", "읽기 전용 세션", "세션을 READ ONLY 로 지정하지 못했습니다. (이 스크립트는 SELECT 만 실행)")

        t0 = time.perf_counter()
        log("스키마 구조 검증")
        check_schema(cursor, db, spec, fnd)
        timings["스키마 검증"] = time.perf_counter() - t0

        today = date.today()
        results = {}
        game_def = spec.tables["game"]
        stats = GameStats(game_def, today)
        log("game 비교")
        results["game"] = compare_single_pk(cursor, db, game_def, directory / "game.csv", args.batch_size, hook=stats.add)
        for name in ("genre", "tag", "category"):
            log(f"{name} 비교")
            results[name] = compare_single_pk(cursor, db, spec.tables[name], directory / f"{name}.csv",
                                              args.batch_size, keep_rows=True)
        samples = {name: pick_rows(directory / f"{name}.csv", spec.tables[name], results[name].csv_rows)
                   for name in ("game", "genre", "tag", "category")}
        probe_ids = {row[0] for _n, row in samples["game"]}
        for _c, link, _l in CATALOG_LINKS:
            log(f"{link} 비교 (연결 테이블)")
            results[link] = compare_links(cursor, db, spec.tables[link], directory / f"{link}.csv", args.batch_size, probe_ids)
            samples[link] = pick_rows(directory / f"{link}.csv", spec.tables[link], results[link].csv_rows)
        for name in LOAD_TABLES:
            timings[f"{name} 비교"] = results[name].seconds
            cmp_findings(results[name], fnd)

        t0 = time.perf_counter()
        log("무결성 / NULL·정책 / 연결 검증")
        db_integrity(cursor, db, spec, fnd)
        csv_fk_checks(results, fnd)
        timings["무결성 검증"] = time.perf_counter() - t0
        t0 = time.perf_counter()
        policy_checks(cursor, db, stats, today, fnd)
        timings["NULL·정책 검증"] = time.perf_counter() - t0
        t0 = time.perf_counter()
        link_checks(cursor, db, spec, results, probe_ids, fnd)
        user_checks(cursor, db, spec, fnd)
        timings["연결·JOIN 검증"] = time.perf_counter() - t0

        render(fnd, ["스키마", "건수", "데이터 비교", "무결성", "NULL·정책", "연결·JOIN", "user 테이블"])
        print_samples(cursor, db, spec, results, samples)
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except MySQLError:
                pass
        if cnx is not None and cnx.is_connected():
            cnx.close()
            log("MySQL 연결을 종료했습니다.")
    render_summary(fnd, timings, time.perf_counter() - started)
    return 1 if fnd.worst() == FAIL else 0


def main():
    args = parse_args()
    try:
        return run(args)
    except FatalError as exc:
        print(f"치명적 오류: {redact(exc)}", file=sys.stderr)
        return 2
    except MySQLError as exc:
        print(f"MySQL 오류 (errno={exc.errno}, sqlstate={exc.sqlstate}): {redact(exc.msg)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("사용자에 의해 중단되었습니다.", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"파일/네트워크 오류: {redact(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
