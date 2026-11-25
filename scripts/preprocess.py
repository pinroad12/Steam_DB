"""SteamMate 원본 JSON -> MySQL 적재용 CSV 전처리 스크립트.

- data/raw/games.json 을 ijson.kvitems() 로 스트리밍하며 게임 1건씩 처리한다.
  게임/연결 레코드를 리스트로 누적하지 않고 CSV 로 즉시 기록한다.
  (메모리에는 AppID 집합과 분류 이름 -> ID 사전만 유지한다.)
- sql/schema_01.sql 을 텍스트로만 읽어 테이블 컬럼명/순서/VARCHAR 길이를 얻는다.
- 원본 JSON, 기존 파일, .env, MySQL 에는 접근하지 않는다.

CSV 규칙 (적재 스크립트에서도 동일하게 적용할 것)
- 인코딩: UTF-8 (BOM 없음), 줄바꿈 "\\n", 구분자 ",", 인용 문자 '"' (필요한 필드만 인용)
- 첫 줄은 MySQL 컬럼명과 동일한 헤더
- NULL 표현: 빈 필드(NULL_TOKEN = "").
  출력에는 실제 빈 문자열 값이 존재하지 않으므로(빈 값은 모두 NULL 이거나 레코드 제외)
  빈 필드는 항상 NULL 을 의미한다. 검증 단계에서 이 불변 조건도 확인한다.
  * Python 적재:  value = row[i] or None
  * LOAD DATA:    SET release_date = NULLIF(@release_date, ''), ... 형태로 사용자 변수 사용
- 날짜: YYYY-MM-DD / 가격: 소수점 둘째 자리 고정 문자열 (예: 0.00, 5.24)

분류 ID 부여 규칙
- 장르/태그/카테고리 각각 이름이 처음 등장한 순서대로 1, 2, 3 ... 부여한다.
  동일한 원본(동일한 --limit)으로 재실행하면 항상 동일한 ID 가 나온다.
- 제외/오류 게임의 분류는 등록하지 않는다. (연결 레코드 없는 고아 분류 방지)
- --limit 샘플과 전체 실행의 ID 는 서로 다를 수 있다. (서로 독립된 출력)

사용 예:
    python scripts/preprocess.py --limit 100     # data/processed/sample/ 에 출력
    python scripts/preprocess.py                 # data/processed/ 에 전체 출력

종료 코드: 0 = 정상, 1 = 데이터 오류/검증 실패 존재, 2 = 치명적 오류(실행 불가)
"""

import argparse
import csv
import logging
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from contextlib import ExitStack
from datetime import datetime
from decimal import Decimal
from pathlib import Path

try:
    import ijson
except ImportError:
    sys.exit("ijson 이 설치되어 있지 않습니다. 'pip install ijson' 실행 후 다시 시도하세요.")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_JSON = PROJECT_ROOT / "data" / "raw" / "games.json"
SCHEMA_SQL = PROJECT_ROOT / "sql" / "schema_01.sql"
PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"
SAMPLE_DIR = PROCESSED_DIR / "sample"

EXPECTED_TOTAL = 150_466  # 검증 완료된 원본 게임 수
PROGRESS_EVERY = 10_000
LISTED_LIMIT = 100  # 보고서에 직접 나열하는 항목 수 (전체는 로그 파일)
HIGH_PLAYTIME_THRESHOLD = 1_000_000  # 분. 초과 게임은 값 수정 없이 보고서/로그에만 표시
NULL_LIKE_NAMES = {"NULL", "null", "Null", "None", "\\N"}  # 실제 값으로 유지하되 보고서에 표시
UINT_MAX = 4_294_967_295
PRICE_MAX = Decimal("99999999.99")  # DECIMAL(10,2)
MIN_DATE_YEAR = 1000  # MySQL DATE 하한
NULL_TOKEN = ""

UINT_RE = re.compile(r"(0|[1-9][0-9]*)", re.ASCII)
ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
PRICE_RE = re.compile(r"[0-9]+\.[0-9]{2}", re.ASCII)

# 테이블별 CSV 컬럼 (MySQL 컬럼명/순서와 일치해야 하며 schema_01.sql 과 실행 시 대조한다)
TABLE_COLUMNS = {
    "game": ("game_id", "game_name", "release_date", "price", "header_image", "avg_playtime"),
    "genre": ("genre_id", "genre_name"),
    "tag": ("tag_id", "tag_name"),
    "category": ("category_id", "category_name"),
    "game_genre": ("game_id", "genre_id"),
    "game_tag": ("game_id", "tag_id"),
    "game_category": ("game_id", "category_id"),
}
# 원본 필드 -> 사용 방식
SOURCE_FIELDS = (
    "name",
    "release_date",
    "price",
    "header_image",
    "average_playtime_forever",
    "genres",
    "tags",
    "categories",
)
# 분류: (원본 필드, 분류 테이블, 이름 컬럼, 연결 테이블, 연결 ID 컬럼, 한글 라벨)
CATALOGS = (
    ("genres", "genre", "genre_name", "game_genre", "genre_id", "장르"),
    ("tags", "tag", "tag_name", "game_tag", "tag_id", "태그"),
    ("categories", "category", "category_name", "game_category", "category_id", "카테고리"),
)

FULL_DATE_FORMATS = ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%d %b, %Y", "%d %b %Y")
MONTH_DATE_FORMATS = ("%b %Y", "%B %Y")
YEAR_DATE_FORMATS = ("%Y",)

log = logging.getLogger("preprocess")


class FatalError(Exception):
    pass


# ---------------------------------------------------------------- 스키마
def load_schema(path):
    """schema_01.sql 에서 {테이블: {컬럼: (타입, 길이)}} 를 추출한다. (컬럼 정의 순서 유지)"""
    text = path.read_text(encoding="utf-8")
    table_re = re.compile(r"CREATE TABLE IF NOT EXISTS `steammate`\.`(\w+)`\s*\((.*?)\)\s*ENGINE", re.S)
    column_re = re.compile(r"^\s*`(\w+)`\s+([A-Za-z]+)(?:\((\d+)(?:,\d+)?\))?", re.M)
    schema = {}
    for table, body in table_re.findall(text):
        schema[table] = {
            name: (col_type.upper(), int(length) if length else None)
            for name, col_type, length in column_re.findall(body)
        }
    return schema


def check_schema(schema):
    for table, columns in TABLE_COLUMNS.items():
        if table not in schema:
            raise FatalError(f"스키마에 테이블 `{table}` 이(가) 없습니다: {SCHEMA_SQL}")
        actual = tuple(schema[table])
        if actual != columns:
            raise FatalError(f"`{table}` 컬럼 불일치: SQL={actual} / 스크립트={columns}")


def varchar_limit(schema, table, column):
    col_type, length = schema[table][column]
    if col_type != "VARCHAR" or not length:
        raise FatalError(f"`{table}`.`{column}` 이(가) VARCHAR 가 아닙니다: {col_type}")
    return length


# ---------------------------------------------------------------- 값 검증
def type_name(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, (float, Decimal)):
        return "number(float)"
    return type(v).__name__


def short(v, n=60):
    s = v if isinstance(v, str) else repr(v)
    s = s.replace("\n", " ").replace("\r", " ")
    return s if len(s) <= n else f"{s[:n]}...(+{len(s) - n}자)"


def check_text(value, field, max_len, problems):
    """str / 길이 / UTF-8 인코딩 가능 여부를 검사한다. (자르거나 고치지 않는다)"""
    if not isinstance(value, str):
        problems.append((f"type:{field}", f"str 이어야 하나 {type_name(value)} ({short(value)})"))
        return False
    if len(value) > max_len:
        problems.append((f"length:{field}", f"{len(value)}자 > 최대 {max_len}자"))
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        problems.append((f"encoding:{field}", "UTF-8 로 인코딩할 수 없는 문자(단독 surrogate 등) 포함"))
        return False
    return True


def parse_uint(value, field, problems, max_value=UINT_MAX):
    """정수(또는 값이 정수인 Decimal)만 허용한다. 반환: int 또는 None(검사 실패)."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        problems.append((f"type:{field}", f"정수여야 하나 {type_name(value)} ({short(value)})"))
        return None
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            problems.append((f"type:{field}", f"정수가 아닌 값 {value}"))
            return None
        value = int(value)
    if value < 0 or value > max_value:
        problems.append((f"range:{field}", f"범위(0~{max_value}) 초과 값 {value}"))
        return None
    return value


def parse_price(value, problems):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        problems.append(("type:price", f"숫자여야 하나 {type_name(value)} ({short(value)})"))
        return None
    d = Decimal(value)
    cents = Decimal("0.01")
    if d != d.quantize(cents):
        problems.append(("precision:price", f"소수점 둘째 자리를 초과하는 값 {d} (반올림하지 않음)"))
        return None
    if d < 0 or d > PRICE_MAX:
        problems.append(("range:price", f"범위(0~{PRICE_MAX}) 초과 값 {d}"))
        return None
    return format(d.quantize(cents), "f")


def parse_release_date(value, partial_date, problems, stats):
    """'Aug 1, 2023' 등 -> 'YYYY-MM-DD'. 반환: (결과, 성공 여부)."""
    if not isinstance(value, str):
        problems.append(("type:release_date", f"str 이어야 하나 {type_name(value)} ({short(value)})"))
        return None, False
    if value == "":
        return None, True
    for fmt in FULL_DATE_FORMATS:
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        if parsed.year < MIN_DATE_YEAR:
            problems.append(("range:release_date", f"MySQL DATE 하한({MIN_DATE_YEAR}년) 미만 {short(value)}"))
            return None, False
        return parsed.strftime("%Y-%m-%d"), True
    for formats, label, out_fmt in (
        (MONTH_DATE_FORMATS, "월 단위", "%Y-%m-01"),
        (YEAR_DATE_FORMATS, "연 단위", "%Y-01-01"),
    ):
        for fmt in formats:
            try:
                parsed = datetime.strptime(value, fmt)
            except ValueError:
                continue
            if partial_date != "first-day":
                problems.append((
                    "format:release_date_partial",
                    f"{label} 날짜 {short(value)} (일 정보 없음, --partial-date first-day 로 명시적 변환 가능)",
                ))
                return None, False
            if parsed.year < MIN_DATE_YEAR:
                problems.append(("range:release_date", f"MySQL DATE 하한({MIN_DATE_YEAR}년) 미만 {short(value)}"))
                return None, False
            stats["partial_date_converted"] += 1
            return parsed.strftime(out_fmt), True
    problems.append(("format:release_date", f"해석할 수 없는 날짜 {short(value)}"))
    return None, False


def parse_names(value, field, max_len, problems, tags_style=False):
    """분류 이름 목록 추출.

    태그 이름은 앞뒤 공백을 strip() 한 뒤 길이 검사/중복 제거를 한다. (장르/카테고리는 그대로 유지)
    공백 제거 후 같아지는 이름은 한 게임 안에서 1건으로 합쳐지고(복합 PK 중복 방지),
    전체 게임에 걸쳐서는 Catalog 가 동일한 이름에 동일한 ID 를 부여한다.
    반환: (중복 제거된 이름 목록, 빈 이름 건수, 중복 제거 건수, 공백이 제거된 이름 건수).
    """
    if tags_style and isinstance(value, dict):
        items = list(value.keys())  # 투표 수(값)는 사용하지 않는다
    elif isinstance(value, list) and (not tags_style or not value):
        items = value  # tags 의 빈 배열 = 태그 없음
    else:
        expected = "객체(dict) 또는 빈 배열" if tags_style else "문자열 배열"
        problems.append((f"type:{field}", f"{expected} 이어야 하나 {type_name(value)} ({short(value)})"))
        return [], 0, 0, 0
    names, seen = [], set()
    empty = dup = stripped = 0
    ok = True
    for item in items:
        if isinstance(item, str) and item.strip() == "":
            empty += 1
            continue
        if tags_style and isinstance(item, str) and item != item.strip():
            item = item.strip()
            stripped += 1
        if not check_text(item, f"{field}[]", max_len, problems):
            ok = False
            continue
        if item in seen:
            dup += 1
            continue
        seen.add(item)
        names.append(item)
    return (names if ok else []), empty, dup, stripped


def parse_game(key, rec, limits, partial_date, stats):
    """게임 1건 변환. 반환: (status, payload, problems). status = ok / excluded / error."""
    problems = []
    game_id = None
    if not isinstance(key, str) or not UINT_RE.fullmatch(key) or int(key) > UINT_MAX:
        problems.append(("format:game_id", f"AppID 키가 INT UNSIGNED 정수가 아님: {short(key)}"))
    else:
        game_id = int(key)
    if not isinstance(rec, dict):
        problems.append(("type:record", f"게임 레코드가 객체(dict)가 아님: {type_name(rec)}"))
        return "error", None, problems
    for field in SOURCE_FIELDS:
        if field not in rec:
            problems.append((f"missing:{field}", "필수 원본 필드 누락"))
    if any(code.startswith("missing:") for code, _ in problems):
        return "error", None, problems

    name = rec["name"]
    if isinstance(name, str) and name.strip() == "":
        reason = "빈 게임 이름" if name == "" else "공백만 있는 게임 이름"
        return "excluded", reason, problems
    check_text(name, "game_name", limits["game_name"], problems)

    release_date, _ = parse_release_date(rec["release_date"], partial_date, problems, stats)
    price = None if rec["price"] is None else parse_price(rec["price"], problems)
    image = rec["header_image"]
    if image is not None:
        if image == "":
            image = None  # 빈 문자열 -> NULL
        else:
            check_text(image, "header_image", limits["header_image"], problems)
    playtime = rec["average_playtime_forever"]
    if playtime is not None:
        playtime = parse_uint(playtime, "avg_playtime", problems)

    classes = {}
    for source, _t, name_col, _l, _i, _label in CATALOGS:
        classes[source] = parse_names(
            rec[source], source, limits[name_col], problems, tags_style=(source == "tags")
        )

    if problems:
        return "error", None, problems
    row = (
        str(game_id),
        name,
        release_date,
        price,
        image,
        None if playtime is None else str(playtime),
    )
    return "ok", (game_id, row, classes), problems


# ---------------------------------------------------------------- 분류 사전
def collation_key(name):
    """MySQL utf8mb4 기본 collation(대소문자/악센트 비구분, 후행 공백 무시)에 대한 보수적 근사."""
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.casefold().rstrip(" ")


class Catalog:
    """이름 -> ID (최초 등장 순서). UNIQUE 충돌 가능 이름은 병합하지 않고 기록만 한다."""

    def __init__(self, table, name_col):
        self.table = table
        self.name_col = name_col
        self.ids = {}
        self.by_collation = {}
        self.collisions = []

    def get_id(self, name):
        found = self.ids.get(name)
        if found is not None:
            return found
        new_id = len(self.ids) + 1
        self.ids[name] = new_id
        key = collation_key(name)
        first = self.by_collation.setdefault(key, name)
        if first != name:
            self.collisions.append((first, name))
        return new_id


# ---------------------------------------------------------------- 출력 검증 (CSV 재읽기)
def read_uint(text):
    return int(text) if UINT_RE.fullmatch(text) and int(text) <= UINT_MAX else None


class Verification:
    def __init__(self):
        self.issues = []
        self.rows = {}
        self.pk_duplicates = Counter()
        self.fk_violations = Counter()
        self.length_violations = Counter()
        self.type_violations = Counter()
        self.empty_field_violations = Counter()
        self.nulls = Counter()

    def issue(self, message):
        self.issues.append(message)


def open_csv(path, table, ver):
    f = open(path, newline="", encoding="utf-8")
    reader = csv.reader(f)
    header = next(reader, None)
    if tuple(header or ()) != TABLE_COLUMNS[table]:
        ver.issue(f"{table}.csv 헤더 불일치: {header}")
    return f, reader


def verify_game(path, limits, ver):
    game_ids = set()
    columns = TABLE_COLUMNS["game"]
    f, reader = open_csv(path, "game", ver)
    with f:
        for row in reader:
            ver.rows["game"] = ver.rows.get("game", 0) + 1
            if len(row) != len(columns):
                ver.type_violations["game.field_count"] += 1
                continue
            gid, name, rdate, price, image, playtime = row
            game_id = read_uint(gid)
            if game_id is None:
                ver.type_violations["game.game_id"] += 1
            elif game_id in game_ids:
                ver.pk_duplicates["game"] += 1
            else:
                game_ids.add(game_id)
            if name == NULL_TOKEN:
                ver.empty_field_violations["game.game_name"] += 1
            elif len(name) > limits["game_name"]:
                ver.length_violations["game.game_name"] += 1
            if rdate == NULL_TOKEN:
                ver.nulls["game.release_date"] += 1
            else:
                try:
                    valid = ISO_DATE_RE.fullmatch(rdate) and datetime.strptime(rdate, "%Y-%m-%d").year >= MIN_DATE_YEAR
                except ValueError:
                    valid = False
                if not valid:
                    ver.type_violations["game.release_date"] += 1
            if price == NULL_TOKEN:
                ver.nulls["game.price"] += 1
            elif not PRICE_RE.fullmatch(price) or Decimal(price) > PRICE_MAX:
                ver.type_violations["game.price"] += 1
            if image == NULL_TOKEN:
                ver.nulls["game.header_image"] += 1
            elif len(image) > limits["header_image"]:
                ver.length_violations["game.header_image"] += 1
            if playtime == NULL_TOKEN:
                ver.nulls["game.avg_playtime"] += 1
            elif read_uint(playtime) is None:
                ver.type_violations["game.avg_playtime"] += 1
    return game_ids


def verify_catalog(path, table, id_col, name_col, limits, ver):
    ids = set()
    names = set()
    f, reader = open_csv(path, table, ver)
    with f:
        for row in reader:
            ver.rows[table] = ver.rows.get(table, 0) + 1
            if len(row) != 2:
                ver.type_violations[f"{table}.field_count"] += 1
                continue
            cid = read_uint(row[0])
            if cid is None:
                ver.type_violations[f"{table}.{id_col}"] += 1
            elif cid in ids:
                ver.pk_duplicates[table] += 1
            else:
                ids.add(cid)
            if row[1] == NULL_TOKEN:
                ver.empty_field_violations[f"{table}.{name_col}"] += 1
            elif len(row[1]) > limits[name_col]:
                ver.length_violations[f"{table}.{name_col}"] += 1
            if row[1] in names:
                ver.pk_duplicates[f"{table}.{name_col}(UNIQUE)"] += 1
            names.add(row[1])
    return ids


def verify_links(path, table, id_col, game_ids, catalog_ids, ver):
    """연결 CSV 의 복합 PK 중복과 FK 참조 무결성을 검사한다. (게임 단위로 연속 기록되므로 스트리밍 가능)"""
    closed = set()
    current = None
    current_ids = set()
    f, reader = open_csv(path, table, ver)
    with f:
        for row in reader:
            ver.rows[table] = ver.rows.get(table, 0) + 1
            if len(row) != 2:
                ver.type_violations[f"{table}.field_count"] += 1
                continue
            gid, cid = read_uint(row[0]), read_uint(row[1])
            if gid is None or cid is None:
                ver.type_violations[f"{table}.id"] += 1
                continue
            if gid not in game_ids:
                ver.fk_violations[f"{table}.game_id -> game"] += 1
            if cid not in catalog_ids:
                ver.fk_violations[f"{table}.{id_col}"] += 1
            if gid != current:
                if current is not None:
                    closed.add(current)
                if gid in closed:
                    ver.issue(f"{table}.csv: game_id {gid} 행이 연속되지 않아 PK 중복 검사 불가")
                current, current_ids = gid, set()
            if cid in current_ids:
                ver.pk_duplicates[table] += 1
            current_ids.add(cid)


def verify_outputs(out_dir, limits):
    ver = Verification()
    game_ids = verify_game(out_dir / "game.csv", limits, ver)
    for _source, table, name_col, link, id_col, _label in CATALOGS:
        catalog_ids = verify_catalog(out_dir / f"{table}.csv", table, id_col, name_col, limits, ver)
        verify_links(out_dir / f"{link}.csv", link, id_col, game_ids, catalog_ids, ver)
    for label, counter in (
        ("PK/UNIQUE 중복", ver.pk_duplicates),
        ("FK 참조 무결성 위반", ver.fk_violations),
        ("문자열 길이 위반", ver.length_violations),
        ("자료형/형식 위반", ver.type_violations),
        ("빈 필드(NULL 규칙) 위반", ver.empty_field_violations),
    ):
        if counter:
            ver.issue(f"출력 CSV 재검증 {label}: {dict(counter)}")
    return ver


# ---------------------------------------------------------------- 전처리 본체
def format_duration(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}시간 {m}분 {s}초" if h else (f"{m}분 {s}초" if m else f"{seconds:.1f}초")


def run(args):
    started = time.perf_counter()
    started_at = datetime.now()

    if not RAW_JSON.is_file():
        raise FatalError(f"원본 파일이 없습니다: {RAW_JSON}")
    schema = load_schema(SCHEMA_SQL)
    check_schema(schema)
    limits = {
        "game_name": varchar_limit(schema, "game", "game_name"),
        "header_image": varchar_limit(schema, "game", "header_image"),
    }
    for _s, table, name_col, _l, _i, _label in CATALOGS:
        limits[name_col] = varchar_limit(schema, table, name_col)

    out_dir = SAMPLE_DIR if args.limit else PROCESSED_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    log.info("모드: %s", f"샘플 (--limit {args.limit})" if args.limit else "전체")
    log.info("원본: %s (%.2f GB)", RAW_JSON, RAW_JSON.stat().st_size / 1024**3)
    log.info("출력: %s  (ijson backend: %s)", out_dir, ijson.backend)

    final_paths = {t: out_dir / f"{t}.csv" for t in TABLE_COLUMNS}
    final_paths["excluded"] = out_dir / "excluded_games.log"
    final_paths["errors"] = out_dir / "errors.log"
    tmp_paths = {k: Path(f"{p}.tmp") for k, p in final_paths.items()}

    catalogs = {src: Catalog(table, name_col) for src, table, name_col, *_ in CATALOGS}
    stats = Counter()
    error_codes = Counter()
    excluded_listed, errors_listed = [], []
    notes = {"high_playtime": [], "null_like_names": []}
    seen_keys = set()
    inspected = ok = excluded = errored = 0
    expected = args.limit or EXPECTED_TOTAL

    try:
        with ExitStack() as stack:
            files = {k: stack.enter_context(open(p, "w", newline="", encoding="utf-8")) for k, p in tmp_paths.items()}
            writers = {t: csv.writer(files[t], lineterminator="\n") for t in TABLE_COLUMNS}
            for t, w in writers.items():
                w.writerow(TABLE_COLUMNS[t])
            raw = stack.enter_context(open(RAW_JSON, "rb"))

            for key, rec in ijson.kvitems(raw, ""):
                if args.limit and inspected >= args.limit:
                    break
                inspected += 1

                if key in seen_keys:
                    status, payload, problems = "error", None, [("duplicate:game_id", f"중복된 AppID 키 {key}")]
                else:
                    seen_keys.add(key)
                    status, payload, problems = parse_game(key, rec, limits, args.partial_date, stats)

                if status == "excluded":
                    excluded += 1
                    files["excluded"].write(f"{key}\t{payload}\n")
                    if len(excluded_listed) < LISTED_LIMIT:
                        excluded_listed.append((key, payload))
                elif status == "error":
                    errored += 1
                    for code, message in problems:
                        error_codes[code] += 1
                        files["errors"].write(f"{key}\t{code}\t{message}\n")
                    if len(errors_listed) < LISTED_LIMIT:
                        errors_listed.append((key, [f"{c}: {m}" for c, m in problems]))
                else:
                    ok += 1
                    game_id, row, classes = payload
                    writers["game"].writerow([NULL_TOKEN if v is None else v for v in row])
                    if row[5] is not None and int(row[5]) > HIGH_PLAYTIME_THRESHOLD:
                        notes["high_playtime"].append((game_id, row[1], int(row[5])))
                        log.info("avg_playtime %s분 초과 (값 유지): AppID %s, %s", f"{HIGH_PLAYTIME_THRESHOLD:,}",
                                 game_id, row[1])
                    if row[1] in NULL_LIKE_NAMES:
                        notes["null_like_names"].append((game_id, row[1]))
                    for field, table, _name_col, link, _id_col, _label in CATALOGS:
                        names, empty, dup, stripped = classes[field]
                        stats[f"{field}_empty_skipped"] += empty
                        stats[f"{field}_duplicates_removed"] += dup
                        stats[f"{field}_stripped"] += stripped
                        for name in names:
                            writers[link].writerow((game_id, catalogs[field].get_id(name)))
                            stats[f"{link}_rows"] += 1
                    for col, value in zip(TABLE_COLUMNS["game"][2:], row[2:]):
                        if value is None:
                            stats[f"null:{col}"] += 1

                if inspected % PROGRESS_EVERY == 0:
                    elapsed = time.perf_counter() - started
                    log.info(
                        "진행 %s/%s (%.1f%%) | 정상 %s 제외 %s 오류 %s | %s 경과, %.0f건/초",
                        f"{inspected:,}", f"{expected:,}", min(inspected / expected * 100, 100.0),
                        f"{ok:,}", f"{excluded:,}", f"{errored:,}",
                        format_duration(elapsed), inspected / elapsed if elapsed else 0,
                    )

            for source, table, *_rest in CATALOGS:
                for name, cid in catalogs[source].ids.items():
                    writers[table].writerow((cid, name))
        for key in tmp_paths:
            os.replace(tmp_paths[key], final_paths[key])
    except (ijson.JSONError, ijson.IncompleteJSONError) as exc:
        raise FatalError(f"JSON 파싱 오류 (처리 {inspected:,}건 시점): {exc}") from exc

    log.info("원본 처리 완료 (%s건). 출력 CSV 재검증 중...", f"{inspected:,}")
    ver = verify_outputs(out_dir, limits)

    issues = []
    if errored:
        issues.append(f"데이터 오류 게임 {errored:,}건 (CSV 에서 제외됨, errors.log 참조): {dict(error_codes)}")
    for source, *_rest in CATALOGS:
        cat = catalogs[source]
        if cat.collisions:
            issues.append(
                f"{cat.table}.{cat.name_col} UNIQUE 충돌 가능 이름 {len(cat.collisions)}쌍 (병합하지 않음)"
            )
    if not args.limit and inspected != EXPECTED_TOTAL:
        issues.append(f"원본 게임 수 불일치: 기대 {EXPECTED_TOTAL:,} / 실제 {inspected:,}")
    if ok != ver.rows.get("game", 0):
        issues.append(f"정상 처리 수({ok:,})와 game.csv 행 수({ver.rows.get('game', 0):,}) 불일치")
    issues.extend(ver.issues)

    elapsed = time.perf_counter() - started
    report_path = out_dir / "preprocess_report.md"
    report_path.write_text(
        build_report(
            args, out_dir, started_at, elapsed, inspected, ok, excluded, errored, excluded_listed,
            errors_listed, error_codes, catalogs, stats, ver, limits, issues, notes,
        ),
        encoding="utf-8",
    )

    log.info("=" * 60)
    log.info("검사 %s | 정상 %s | 제외 %s | 오류 %s | 소요 %s", f"{inspected:,}", f"{ok:,}", f"{excluded:,}",
             f"{errored:,}", format_duration(elapsed))
    log.info("테이블별 레코드 수: %s", {t: ver.rows.get(t, 0) for t in TABLE_COLUMNS})
    log.info("검증 결과: %s", "통과" if not issues else f"문제 {len(issues)}건")
    for issue in issues:
        log.warning("  - %s", issue)
    log.info("보고서: %s", report_path)
    return 1 if issues else 0


# ---------------------------------------------------------------- 보고서
def build_report(args, out_dir, started_at, elapsed, inspected, ok, excluded, errored, excluded_listed,
                 errors_listed, error_codes, catalogs, stats, ver, limits, issues, notes):
    L = []
    add = L.append
    add("# SteamMate 전처리 결과 보고서")
    add("")
    add(f"- 실행 시각: {started_at:%Y-%m-%d %H:%M:%S}")
    add(f"- 실행 모드: {'샘플 (--limit ' + str(args.limit) + ')' if args.limit else '전체'}")
    add(f"- 원본: `{RAW_JSON.relative_to(PROJECT_ROOT)}` (읽기 전용)")
    add(f"- 출력 폴더: `{out_dir.relative_to(PROJECT_ROOT)}`")
    add(f"- 전체 처리 시간: {format_duration(elapsed)} ({elapsed:.1f}초)")
    add(f"- 날짜 부분 정보(월/연 단위) 정책: `--partial-date {args.partial_date}`")
    add(f"- **검증 결과: {'통과' if not issues else '문제 있음 (아래 참조)'}**")
    add("")
    if issues:
        add("## 문제 목록")
        add("")
        for issue in issues:
            add(f"- {issue}")
        add("")
    add("## 1. 게임 처리 결과")
    add("")
    add("| 항목 | 건수 |")
    add("|---|---:|")
    add(f"| 원본 검사 게임 수 | {inspected:,} |")
    add(f"| 정상 처리 게임 수 | {ok:,} |")
    add(f"| 제외 게임 수 (이름 없음) | {excluded:,} |")
    add(f"| 오류 게임 수 (CSV 미기록) | {errored:,} |")
    add("")
    add("### 제외 게임 (AppID / 사유)")
    add("")
    if excluded_listed:
        for key, reason in excluded_listed:
            add(f"- {key}: {reason}")
        if excluded > len(excluded_listed):
            add(f"- ... 외 {excluded - len(excluded_listed):,}건 (전체 목록: `excluded_games.log`)")
    else:
        add("없음")
    add("")
    add("### 오류 게임 (자료형/제약조건 위반, 임의 보정하지 않음)")
    add("")
    if errors_listed:
        add(f"- 유형별 건수: {dict(error_codes)}")
        for key, messages in errors_listed:
            add(f"- {key}: {'; '.join(messages)}")
        if errored > len(errors_listed):
            add(f"- ... 외 {errored - len(errors_listed):,}건 (전체 목록: `errors.log`)")
    else:
        add("없음")
    add("")
    add("## 2. 테이블별 생성 레코드 수 (CSV 재읽기 기준)")
    add("")
    add("| 테이블 | 레코드 수 |")
    add("|---|---:|")
    for table in TABLE_COLUMNS:
        add(f"| {table} | {ver.rows.get(table, 0):,} |")
    add("")
    add("## 3. 무결성 및 제약조건 검증")
    add("")
    add(f"- PK/UNIQUE 중복: {dict(ver.pk_duplicates) if ver.pk_duplicates else '없음'}")
    add(f"- FK 참조 무결성 위반: {dict(ver.fk_violations) if ver.fk_violations else '없음'}")
    add(f"- 문자열 길이 위반: {dict(ver.length_violations) if ver.length_violations else '없음'}"
        f" (game_name ≤ {limits['game_name']}, header_image ≤ {limits['header_image']}, "
        f"genre/tag ≤ {limits['genre_name']}, category ≤ {limits['category_name']}; 자르지 않음)")
    add(f"- 자료형/형식 위반: {dict(ver.type_violations) if ver.type_violations else '없음'}")
    add(f"- 빈 필드(NULL 규칙) 위반: {dict(ver.empty_field_violations) if ver.empty_field_violations else '없음'}")
    add("")
    add("## 4. 분류 / 연결 데이터")
    add("")
    add("| 분류 | 고유 이름 수 | 연결 레코드 수 | 빈 이름 건너뜀 | 게임 내 중복 제거 |")
    add("|---|---:|---:|---:|---:|")
    for source, table, _name_col, link, _id_col, label in CATALOGS:
        add(f"| {label} ({table}) | {len(catalogs[source].ids):,} | {stats[f'{link}_rows']:,} | "
            f"{stats[f'{source}_empty_skipped']:,} | {stats[f'{source}_duplicates_removed']:,} |")
    add("")
    add("### UNIQUE 충돌 가능 분류명 (병합하지 않고 보고만 함)")
    add("")
    add("기준: 대소문자/악센트 무시 및 후행 공백 무시 (MySQL utf8mb4 기본 collation 에 대한 보수적 근사)")
    add("")
    any_collision = False
    for source, table, _name_col, _link, _id_col, label in CATALOGS:
        for first, second in catalogs[source].collisions:
            any_collision = True
            add(f"- {label}: {first!r} ↔ {second!r}")
    if not any_collision:
        add("없음")
    add("")
    add("## 5. NULL 값 개수 (game)")
    add("")
    for col in TABLE_COLUMNS["game"][2:]:
        add(f"- {col}: {stats[f'null:{col}']:,}")
    if stats["partial_date_converted"]:
        add(f"- 월/연 단위 날짜를 1일로 변환한 건수: {stats['partial_date_converted']:,}")
    add("")
    add("## 6. 참고 항목 (값은 수정하지 않고 그대로 유지)")
    add("")
    add(f"- 태그 이름 앞뒤 공백 제거 건수 (게임-태그 단위): {stats['tags_stripped']:,}")
    add(f"- avg_playtime {HIGH_PLAYTIME_THRESHOLD:,}분 초과 게임: {len(notes['high_playtime']):,}개")
    for game_id, name, playtime in notes["high_playtime"][:LISTED_LIMIT]:
        add(f"  - AppID {game_id}: {name!r}, avg_playtime={playtime:,}")
    add(f"- 게임 이름이 NULL 유사 문자열인 게임 (실제 문자열로 유지, SQL NULL 로 변환하지 않음): "
        f"{len(notes['null_like_names']):,}개")
    for game_id, name in notes["null_like_names"][:LISTED_LIMIT]:
        add(f"  - AppID {game_id}: {name!r}")
    add("")
    add("## 7. 출력 규칙 (적재 스크립트와 동일하게 적용)")
    add("")
    add("- 인코딩 UTF-8(BOM 없음), 구분자 `,`, 인용 `\"`, 줄바꿈 `\\n`, 첫 줄은 컬럼명 헤더")
    add("- NULL = 빈 필드. 출력에 실제 빈 문자열은 없으므로 빈 필드는 항상 NULL (문자열 \"NULL\" 은 실제 값)")
    add("- 분류 ID: 이름 최초 등장 순서대로 1부터 부여 (동일 원본 재실행 시 동일)")
    add("- 샘플(`sample/`)과 전체 결과는 별도 폴더에 저장되어 서로 덮어쓰지 않음")
    add("")
    return "\n".join(L)


def parse_args():
    parser = argparse.ArgumentParser(description="SteamMate 원본 JSON 전처리 (CSV 생성)")
    parser.add_argument("--limit", type=int, default=None, metavar="N",
                        help="처음 N개 원본 레코드만 처리하고 data/processed/sample/ 에 저장")
    parser.add_argument("--partial-date", choices=("error", "first-day"), default="error",
                        help="월/연 단위 출시일(예: 'Nov 2020') 처리: error=오류 보고(기본), first-day=1일로 변환")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit 는 1 이상이어야 합니다.")
    return args


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    args = parse_args()
    try:
        return run(args)
    except FatalError as exc:
        log.error("치명적 오류: %s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
