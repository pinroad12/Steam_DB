"""SteamMate 전처리 CSV 독립 검증 스크립트 (읽기 전용).

실제로 생성된 CSV 를 직접 읽어 데이터 품질과 MySQL 적재 가능성을 검증한다.
preprocess.py 는 import 하지 않으며, 스키마는 sql/ 폴더의 최신 .sql 파일을 텍스트로 파싱한다.

- 검증 대상: data/processed/ (전체) 와 data/processed/sample/ (샘플) 의 CSV 7개씩
- CSV 는 csv 모듈로 순차 처리한다. 메모리에는 PK/FK 검사용 키 집합(game_id 약 15만 개 등)과
  소규모 분류 이름만 유지하고, 연결 테이블(100만 행 이상)은 게임 단위 연속성을 이용해 스트리밍 검사한다.
- 어떤 파일도 수정/생성하지 않는다. MySQL 접속, .env 접근 없음.
  (scripts/preprocess.py 는 NULL_TOKEN 정의를 읽기 위해 텍스트로만 읽는다.)

사용 예:
    python scripts/validate_processed.py
    python scripts/validate_processed.py --schema sql/schema_01.sql

종료 코드: 0 = PASS 또는 WARNING, 1 = FAIL 존재, 2 = 실행 불가(스키마 없음 등)

검증 한계
- MySQL 서버에 접속하지 않으므로 collation 충돌은 근사 규칙으로만 검사한다.
  (utf8mb4_0900_ai_ci / utf8mb4_general_ci 모방: 대소문자/악센트/전각·반각/히라가나·가타카나 무시,
   general_ci 는 후행 공백도 무시). 실제 서버 collation 의 모든 UCA 규칙(예: 일부 확장 문자,
   무시 가능 문자)은 재현하지 못한다. 최종 확인은 적재 시 UNIQUE 오류 여부로 해야 한다.
- SQL_MODE(STRICT 등)에 따른 서버 측 자동 변환/경고는 재현하지 않고 스키마 타입 기준으로 검사한다.
- LOAD DATA / secure_file_priv / max_allowed_packet 같은 서버 설정은 검증 대상이 아니다.
"""

import argparse
import csv
import re
import sys
import time
import unicodedata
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

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = PROJECT_ROOT / "sql"
PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"
SAMPLE_DIR = PROCESSED_DIR / "sample"
PREPROCESS_PY = PROJECT_ROOT / "scripts" / "preprocess.py"

EXPECTED_FULL_GAMES = 150_465
TABLES = ("game", "genre", "tag", "category", "game_genre", "game_tag", "game_category")
LABELS = {"genre": "장르", "tag": "태그", "category": "카테고리"}

PASS, WARNING, FAIL = "PASS", "WARNING", "FAIL"
EXAMPLES = 5
PRICE_WARN_ABOVE = Decimal("1000")
PLAYTIME_WARN_ABOVE = 1_000_000  # 분
EARLIEST_PLAUSIBLE_DATE = date(1990, 1, 1)
INDEX_KEY_MAX_BYTES = 3072  # InnoDB DYNAMIC 행 형식
MAX_SAMPLE_COMPARE = 200_000

# 검증 카테고리 (테이블별로 결과를 하나씩 보고)
C_STRUCT, C_NOTNULL, C_TYPE, C_PK, C_UNIQUE, C_FK, C_NULLREP, C_QUALITY = (
    "구조", "NOT NULL", "자료형·범위·길이", "PK 중복", "UNIQUE 중복", "FK 무결성", "NULL 표현", "값 품질",
)
CATEGORIES = (C_STRUCT, C_NOTNULL, C_TYPE, C_PK, C_UNIQUE, C_FK, C_NULLREP, C_QUALITY)

NULL_LIKE = {"NULL", "null", "Null", "\\N", "None", "nan", "NaN"}
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
ASTRAL_RE = re.compile("[\U00010000-\U0010ffff]")
INT_RE = re.compile(r"-?[0-9]+", re.ASCII)
DATE_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})", re.ASCII)
DATETIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?", re.ASCII)
DECIMAL_RE = re.compile(r"(-?)([0-9]+)(?:\.([0-9]+))?", re.ASCII)
QUOTED_EMPTY_RE = re.compile(r'(^|,)""(,|\r?\n?$)')

INT_RANGES = {  # (signed min, signed max, unsigned max, bytes)
    "TINYINT": (-128, 127, 255, 1),
    "SMALLINT": (-32768, 32767, 65535, 2),
    "MEDIUMINT": (-8388608, 8388607, 16777215, 3),
    "INT": (-2147483648, 2147483647, 4294967295, 4),
    "INTEGER": (-2147483648, 2147483647, 4294967295, 4),
    "BIGINT": (-(2**63), 2**63 - 1, 2**64 - 1, 8),
}
TEXT_MAX_BYTES = {"TINYTEXT": 255, "TEXT": 65_535, "MEDIUMTEXT": 16_777_215, "LONGTEXT": 4_294_967_295}

BAD = object()  # 형식 검증에 실패한 값


class FatalError(Exception):
    pass


def log(message):
    print(f"  ... {message}", file=sys.stderr, flush=True)


def short(v, n=70):
    s = v if isinstance(v, str) else repr(v)
    s = s.replace("\r", "\\r").replace("\n", "\\n")
    return s if len(s) <= n else f"{s[:n]}...(+{len(s) - n}자)"


def human_size(n):
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:,.2f} {unit}"
        size /= 1024


def format_duration(seconds):
    m, s = divmod(int(seconds), 60)
    return f"{m}분 {s}초" if m else f"{seconds:.1f}초"


# ---------------------------------------------------------------- 스키마 파싱
@dataclass
class Column:
    name: str
    type: str
    args: tuple
    unsigned: bool
    nullable: bool
    auto_increment: bool


@dataclass
class ForeignKey:
    name: str
    cols: tuple
    ref_table: str
    ref_cols: tuple


@dataclass
class Table:
    name: str
    columns: dict = field(default_factory=dict)
    pk: tuple = ()
    uniques: list = field(default_factory=list)  # [(index_name, cols)]
    fks: list = field(default_factory=list)


@dataclass
class Schema:
    path: Path
    tables: dict
    charset: str
    collation: str


def find_latest_schema():
    candidates = list(SQL_DIR.glob("*.sql"))
    if not candidates:
        raise FatalError(f"sql 폴더에 .sql 파일이 없습니다: {SQL_DIR}")

    def sort_key(p):
        m = re.search(r"(\d+)(?!.*\d)", p.stem)
        return (int(m.group(1)) if m else -1, p.stat().st_mtime)

    return max(candidates, key=sort_key)


def paren_content(text, open_index):
    """text[open_index] == '(' 에 대응하는 괄호 안쪽 문자열과 닫는 괄호 위치를 반환한다."""
    depth = 0
    quote = None
    for i in range(open_index, len(text)):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in "'`\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_index + 1:i], i
    raise FatalError("스키마 SQL 의 괄호가 닫히지 않았습니다.")


def split_top_level(body):
    parts, depth, quote, start = [], 0, None, 0
    for i, ch in enumerate(body):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'`\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(body[start:i])
            start = i + 1
    parts.append(body[start:])
    return [" ".join(p.split()) for p in parts if p.strip()]


def names_in(text):
    return tuple(re.findall(r"`(\w+)`", text))


def parse_schema(path):
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"--[^\n]*", "", text)
    charset_m = re.search(r"DEFAULT\s+CHARACTER\s+SET\s*=?\s*(\w+)", text, re.I)
    collate_m = re.search(r"COLLATE\s*=?\s*(\w+)", text, re.I)
    tables = {}
    create_re = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:`\w+`\.)?`(\w+)`\s*\(", re.I)
    for m in create_re.finditer(text):
        body, _end = paren_content(text, m.end() - 1)
        table = Table(m.group(1))
        for definition in split_top_level(body):
            upper = definition.upper()
            if definition.startswith("`"):
                cm = re.match(r"`(\w+)`\s+([A-Za-z]+)\s*(?:\(([^)]*)\))?\s*(.*)$", definition)
                if not cm:
                    continue
                rest = cm.group(4).upper()
                args = tuple(int(a) for a in re.findall(r"\d+", cm.group(3) or ""))
                table.columns[cm.group(1)] = Column(
                    cm.group(1), cm.group(2).upper(), args, "UNSIGNED" in rest,
                    "NOT NULL" not in rest and "PRIMARY KEY" not in rest, "AUTO_INCREMENT" in rest,
                )
                if "PRIMARY KEY" in rest:
                    table.pk = (cm.group(1),)
                if re.search(r"\bUNIQUE\b", rest):
                    table.uniques.append((f"{cm.group(1)}_UNIQUE", (cm.group(1),)))
            elif upper.startswith("PRIMARY KEY"):
                table.pk = names_in(definition[definition.index("("):])
            elif re.match(r"UNIQUE\s+(INDEX|KEY)", upper):
                open_i = definition.index("(", definition.index("`") if "`" in definition else 0)
                inner, _ = paren_content(definition, open_i)
                idx_name = names_in(definition[:open_i])
                table.uniques.append((idx_name[0] if idx_name else "unnamed", names_in(inner)))
            elif "FOREIGN KEY" in upper:
                fm = re.search(
                    r"(?:CONSTRAINT\s+`(\w+)`\s+)?FOREIGN KEY\s*\(([^)]*)\)\s*REFERENCES\s+(?:`\w+`\.)?`(\w+)`\s*\(([^)]*)\)",
                    definition, re.I,
                )
                if fm:
                    table.fks.append(ForeignKey(fm.group(1) or "fk", names_in(fm.group(2)), fm.group(3), names_in(fm.group(4))))
        tables[table.name] = table
    return Schema(path, tables, (charset_m.group(1) if charset_m else "").lower(),
                  (collate_m.group(1) if collate_m else "").lower())


def schema_findings(schema, fnd):
    scope = "스키마"
    mtime = datetime.fromtimestamp(schema.path.stat().st_mtime)
    try:
        shown = schema.path.relative_to(PROJECT_ROOT)
    except ValueError:
        shown = schema.path
    fnd.add(PASS, scope, "-", "사용 스키마", f"{shown} (수정 {mtime:%Y-%m-%d %H:%M:%S}), "
            f"charset={schema.charset or '(미지정)'}, collation={schema.collation or '(미지정: 서버 기본값 가정)'}")
    for name in TABLES:
        if name not in schema.tables:
            fnd.add(FAIL, scope, name, "테이블 존재", "스키마에 정의되어 있지 않음")
            continue
        table = schema.tables[name]
        if not table.pk:
            fnd.add(FAIL, scope, name, "PK 정의", "PRIMARY KEY 가 없음")
        for fk in table.fks:
            if fk.ref_table not in schema.tables:
                fnd.add(FAIL, scope, name, "FK 정의", f"{fk.name}: 참조 테이블 {fk.ref_table} 없음")
        for idx_name, cols in [("PRIMARY", table.pk), *table.uniques]:
            total = 0
            for c in cols:
                col = table.columns.get(c)
                if col is None:
                    continue
                if col.type in ("VARCHAR", "CHAR") and col.args:
                    total += col.args[0] * 4
                elif col.type in INT_RANGES:
                    total += INT_RANGES[col.type][3]
            if total > INDEX_KEY_MAX_BYTES:
                fnd.add(FAIL, scope, name, "인덱스 키 길이", f"{idx_name}: 최대 {total} 바이트 > {INDEX_KEY_MAX_BYTES}")
    others = [t for t in schema.tables if t not in TABLES]
    if others:
        fnd.add(PASS, scope, "-", "검증 비대상 테이블", f"{', '.join(others)} (전처리 CSV 없음)")


# ---------------------------------------------------------------- 결과 수집
class Findings:
    def __init__(self):
        self.items = []  # (status, scope, table, check, detail)

    def add(self, status, scope, table, check, detail=""):
        self.items.append((status, scope, table, check, detail))

    def worst(self):
        statuses = {i[0] for i in self.items}
        return FAIL if FAIL in statuses else (WARNING if WARNING in statuses else PASS)


class Violations:
    def __init__(self):
        self.data = {}  # (category, key) -> [severity, count, examples]

    def add(self, category, key, severity, rownum, value, note=""):
        entry = self.data.get((category, key))
        if entry is None:
            entry = self.data[(category, key)] = [severity, 0, []]
        if severity == FAIL:
            entry[0] = FAIL
        entry[1] += 1
        if len(entry[2]) < EXAMPLES:
            entry[2].append(f"행 {rownum}: {short(value)}" + (f" ({note})" if note else ""))


# ---------------------------------------------------------------- 컬럼 검증기
def make_checker(col, charset_ok_for_astral):
    """값(str) -> (파싱값, None) 또는 (BAD/파싱값, (카테고리키, 메시지, 심각도))."""
    t = col.type
    if t in INT_RANGES:
        smin, smax, umax, _ = INT_RANGES[t]
        lo, hi = (0, umax) if col.unsigned else (smin, smax)

        def check_int(v):
            if not INT_RE.fullmatch(v):
                return BAD, ("정수 형식 아님", "정수가 아님", FAIL)
            n = int(v)
            if n < lo or n > hi:
                return BAD, ("범위 초과", f"{lo}~{hi} 범위 밖", FAIL)
            return n, None
        return check_int
    if t in ("VARCHAR", "CHAR"):
        limit = col.args[0] if col.args else 1

        def check_str(v):
            if len(v) > limit:
                return BAD, ("길이 초과", f"{len(v)}자 > {limit}자", FAIL)
            return v, None
        return check_str
    if t in TEXT_MAX_BYTES:
        limit = TEXT_MAX_BYTES[t]

        def check_text(v):
            if len(v.encode("utf-8")) > limit:
                return BAD, ("길이 초과", f"{limit} 바이트 초과", FAIL)
            return v, None
        return check_text
    if t == "DATE":
        def check_date(v):
            m = DATE_RE.fullmatch(v)
            if not m:
                return BAD, ("날짜 형식 아님", "YYYY-MM-DD 가 아님", FAIL)
            try:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return BAD, ("존재하지 않는 날짜", "달력상 유효하지 않음", FAIL)
            if d.year < 1000:
                return BAD, ("범위 초과", "MySQL DATE 지원 범위(1000-01-01~) 밖", FAIL)
            return d, None
        return check_date
    if t in ("DATETIME", "TIMESTAMP"):
        def check_dt(v):
            if not DATETIME_RE.fullmatch(v):
                return BAD, ("날짜 형식 아님", "YYYY-MM-DD HH:MM:SS 가 아님", FAIL)
            try:
                d = datetime.strptime(v[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return BAD, ("존재하지 않는 날짜", "달력상 유효하지 않음", FAIL)
            if d.year < 1000 or (t == "TIMESTAMP" and not (1970 <= d.year <= 2038)):
                return BAD, ("범위 초과", f"{t} 지원 범위 밖", FAIL)
            return d, None
        return check_dt
    if t in ("DECIMAL", "NUMERIC"):
        precision = col.args[0] if col.args else 10
        scale = col.args[1] if len(col.args) > 1 else 0

        def check_decimal(v):
            m = DECIMAL_RE.fullmatch(v)
            if not m:
                return BAD, ("숫자 형식 아님", "DECIMAL 형식이 아님", FAIL)
            sign, int_part, frac = m.group(1), m.group(2).lstrip("0"), m.group(3) or ""
            if len(frac) > scale:
                return BAD, ("소수 자릿수 초과", f"소수점 {scale}자리 초과 (서버가 반올림/경고 처리)", FAIL)
            if len(int_part) > precision - scale:
                return BAD, ("범위 초과", f"정수부 {precision - scale}자리 초과", FAIL)
            if sign and col.unsigned:
                return BAD, ("범위 초과", "UNSIGNED 컬럼에 음수", FAIL)
            try:
                d = Decimal(v)
            except InvalidOperation:
                return BAD, ("숫자 형식 아님", "DECIMAL 변환 실패", FAIL)
            if scale and len(frac) != scale:
                return d, ("형식 규약 불일치", f"전처리 규약은 소수 {scale}자리 고정", WARNING)
            return d, None
        return check_decimal
    return None


# ---------------------------------------------------------------- collation 근사
def _fold_common(name):
    decomposed = unicodedata.normalize("NFKD", name)
    out = []
    for c in decomposed:
        if unicodedata.combining(c):
            continue
        if "\u30a1" <= c <= "\u30f6":  # 가타카나 -> 히라가나
            c = chr(ord(c) - 0x60)
        out.append(c)
    return "".join(out)


def key_0900_ai_ci(name):
    return _fold_common(name).casefold()  # NO PAD: 후행 공백 구분


def key_general_ci(name):
    out = []
    for c in _fold_common(name):
        u = c.upper()
        out.append(u if len(u) == 1 else c)
    return "".join(out).rstrip(" ")  # PAD SPACE


COLLATION_SIMS = (("utf8mb4_0900_ai_ci", key_0900_ai_ci), ("utf8mb4_general_ci", key_general_ci))


def collision_groups(values, key_fn):
    groups = {}
    for v in values:
        groups.setdefault(key_fn(v), []).append(v)
    return [g for g in groups.values() if len(g) > 1]


# ---------------------------------------------------------------- 파일 단위 검사
@dataclass
class RawInfo:
    bom: bool = False
    crlf_lines: int = 0
    quoted_empty: int = 0
    size: int = 0


def raw_scan(path):
    info = RawInfo(size=path.stat().st_size)
    with open(path, "rb") as f:
        info.bom = f.read(3) == b"\xef\xbb\xbf"
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.endswith("\r\n"):
                info.crlf_lines += 1
            if '""' in line and QUOTED_EMPTY_RE.search(line):
                info.quoted_empty += 1
    return info


@dataclass
class TableScan:
    table: Table
    path: Path
    rows: int = 0
    header_ok: bool = False
    header: list = field(default_factory=list)
    aborted: str = ""
    nulls: Counter = field(default_factory=Counter)
    stats: dict = field(default_factory=dict)
    viol: Violations = field(default_factory=Violations)
    pk_values: set = field(default_factory=set)
    uniq: dict = field(default_factory=dict)  # name -> (cols, set)
    child_sets: dict = field(default_factory=dict)  # fk name -> set(키)
    counters: Counter = field(default_factory=Counter)
    noncontiguous: bool = False
    raw: RawInfo = None


@dataclass
class Context:
    schema: Schema
    null_token: str
    keysets: dict  # (table, cols) -> set | None
    astral_ok: bool


def key_of(vals, idxs):
    key = tuple(vals[i] for i in idxs)
    if any(k is None or k is BAD for k in key):
        return None
    return key[0] if len(key) == 1 else key


def scan_table(table, path, ctx, today):
    scan = TableScan(table, path)
    scan.raw = raw_scan(path)
    cols = list(table.columns.values())
    ncols = len(cols)
    col_idx = {c.name: i for i, c in enumerate(cols)}
    checkers = [make_checker(c, ctx.astral_ok) for c in cols]
    nullable = [c.nullable and c.name not in table.pk for c in cols]
    is_str = [c.type in ("VARCHAR", "CHAR") or c.type in TEXT_MAX_BYTES for c in cols]
    pk_idx = [col_idx[c] for c in table.pk if c in col_idx]
    fk_idx = [[col_idx[c] for c in fk.cols] for fk in table.fks]
    uq_idx = [(name, [col_idx[c] for c in ucols], ucols) for name, ucols in table.uniques]
    needed = [k for k in ctx.keysets if k[0] == table.name]
    needed_idx = {k: [col_idx[c] for c in k[1]] for k in needed}
    for fk in table.fks:
        scan.child_sets[fk.name] = set()
    for name, _idxs, ucols in uq_idx:
        scan.uniq[name] = (ucols, set())
    mins, maxs = [None] * ncols, [None] * ncols
    token = ctx.null_token
    pk_single = len(pk_idx) == 1
    closed, cur_group, cur_set = set(), None, set()
    unsupported = {c.name for c, chk in zip(cols, checkers) if chk is None}
    if unsupported:
        scan.viol.add(C_STRUCT, f"검증 미지원 타입 컬럼: {sorted(unsupported)}", WARNING, 0, "")

    try:
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.reader(f, strict=True)
            scan.header = next(reader, [])
            scan.header_ok = scan.header == [c.name for c in cols]
            if not scan.header_ok:
                return scan
            for rownum, row in enumerate(reader, 1):
                scan.rows = rownum
                if len(row) != ncols:
                    scan.viol.add(C_STRUCT, "필드 수 불일치", FAIL, rownum, f"{len(row)}개 (기대 {ncols}개)")
                    continue
                vals = [None] * ncols
                for i in range(ncols):
                    v, col = row[i], cols[i]
                    if v == token:
                        if nullable[i]:
                            scan.nulls[i] += 1
                        else:
                            scan.viol.add(C_NOTNULL, f"{col.name}: NULL(빈 값)", FAIL, rownum, "(NULL)")
                        continue
                    if v == "":
                        scan.viol.add(C_NULLREP, f"{col.name}: 빈 문자열이 NULL 토큰과 불일치", FAIL, rownum, v)
                        vals[i] = BAD
                        continue
                    if v in NULL_LIKE:
                        if nullable[i] or not is_str[i]:
                            scan.viol.add(C_NULLREP, f"{col.name}: NULL 유사 문자열 혼용", FAIL, rownum, v)
                            vals[i] = BAD
                            continue
                        scan.viol.add(C_NULLREP, f"{col.name}: NULL 유사 문자열이 실제 값일 수 있음", WARNING, rownum, v)
                    elif v.strip() == "" and (nullable[i] or not is_str[i]):
                        scan.viol.add(C_NULLREP, f"{col.name}: 공백만 있는 값", FAIL, rownum, v)
                        vals[i] = BAD
                        continue
                    chk = checkers[i]
                    if chk is None:
                        vals[i] = v
                        continue
                    parsed, err = chk(v)
                    if err:
                        scan.viol.add(C_TYPE, f"{col.name}: {err[0]}", err[2], rownum, v, err[1])
                    if parsed is BAD:
                        vals[i] = BAD
                        continue
                    vals[i] = parsed
                    if is_str[i]:
                        quality_text(scan, table, col, v, rownum, ctx)
                        n = len(v)
                    else:
                        n = parsed
                        quality_value(scan, table, col, parsed, rownum, today)
                    if mins[i] is None or n < mins[i]:
                        mins[i] = n
                    if maxs[i] is None or n > maxs[i]:
                        maxs[i] = n
                    if col.auto_increment and parsed == 0:
                        scan.viol.add(C_TYPE, f"{col.name}: AUTO_INCREMENT 컬럼에 0", FAIL, rownum, v,
                                      "0 은 다음 번호 자동 생성으로 처리될 수 있음")

                if pk_idx:
                    pk = key_of(vals, pk_idx)
                    if pk is not None:
                        if pk_single:
                            if pk in scan.pk_values:
                                scan.viol.add(C_PK, f"{table.name} PK 중복", FAIL, rownum, pk)
                            scan.pk_values.add(pk)
                        else:
                            group, rest = pk[0], pk[1:]
                            if group != cur_group:
                                if cur_group is not None:
                                    closed.add(cur_group)
                                if group in closed:
                                    scan.noncontiguous = True
                                cur_group, cur_set = group, set()
                            if rest in cur_set:
                                scan.viol.add(C_PK, f"{table.name} 복합 PK 중복", FAIL, rownum, pk)
                            cur_set.add(rest)
                for k, idxs in needed_idx.items():
                    key = key_of(vals, idxs)
                    if key is not None:
                        ctx.keysets[k].add(key)
                for fk, idxs in zip(table.fks, fk_idx):
                    key = key_of(vals, idxs)
                    if key is None:
                        continue
                    scan.child_sets[fk.name].add(key)
                    parent = ctx.keysets.get((fk.ref_table, fk.ref_cols))
                    if parent is not None and key not in parent:
                        scan.viol.add(C_FK, f"{fk.name}: {fk.ref_table} 에 없는 {','.join(fk.cols)}", FAIL, rownum, key)
                for name, idxs, _ucols in uq_idx:
                    key = key_of(vals, idxs)
                    if key is None:
                        continue
                    seen = scan.uniq[name][1]
                    if key in seen:
                        scan.viol.add(C_UNIQUE, f"{name} 중복", FAIL, rownum, key)
                    seen.add(key)
                if scan.rows % 500_000 == 0:
                    log(f"{path.name}: {scan.rows:,}행 처리")
    except (csv.Error, UnicodeDecodeError) as exc:
        scan.aborted = f"{type(exc).__name__}: {exc} (행 {scan.rows:,} 부근, 이후 검증 불완전)"

    if scan.noncontiguous and not scan.aborted:
        rescan_composite_pk(scan, pk_idx, token)
    scan.stats = {"min": mins, "max": maxs}
    return scan


def rescan_composite_pk(scan, pk_idx, token):
    """연결 테이블이 게임 단위로 정렬되어 있지 않을 때만 사용하는 전체 집합 기반 재검사."""
    scan.viol.data = {k: v for k, v in scan.viol.data.items() if k[0] != C_PK}
    seen = set()
    with open(scan.path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f, strict=True)
        next(reader, None)
        for rownum, row in enumerate(reader, 1):
            if len(row) <= max(pk_idx):
                continue
            key = tuple(row[i] for i in pk_idx)
            if token in key:
                continue
            if key in seen:
                scan.viol.add(C_PK, f"{scan.table.name} 복합 PK 중복", FAIL, rownum, key)
            seen.add(key)


def quality_text(scan, table, col, v, rownum, ctx):
    if CONTROL_RE.search(v):
        scan.viol.add(C_QUALITY, f"{col.name}: 제어문자(개행/탭/NUL 등) 포함", WARNING, rownum, v)
    if ASTRAL_RE.search(v):
        scan.counters[f"{col.name}:4바이트 문자"] += 1
        if not ctx.astral_ok:
            scan.viol.add(C_TYPE, f"{col.name}: 4바이트 UTF-8 문자인데 스키마 charset 이 utf8mb4 아님", FAIL, rownum, v)
    if col.name.endswith("_name"):
        if v.strip() == "":
            scan.viol.add(C_QUALITY, f"{col.name}: 공백만 있는 이름", FAIL, rownum, v)
        elif v != v.strip():
            scan.viol.add(C_QUALITY, f"{col.name}: 앞뒤 공백 포함 (PAD SPACE collation 에서 UNIQUE 충돌 가능)", WARNING, rownum, v)


def quality_value(scan, table, col, parsed, rownum, today):
    if col.name == "price" and isinstance(parsed, Decimal):
        if parsed < 0:
            scan.viol.add(C_QUALITY, "price: 음수 가격", FAIL, rownum, parsed)
        elif parsed > PRICE_WARN_ABOVE:
            scan.viol.add(C_QUALITY, f"price: {PRICE_WARN_ABOVE} 초과 (이상치 후보)", WARNING, rownum, parsed)
        if parsed == 0:
            scan.counters["price:0 (유지 정책)"] += 1
    elif col.name == "release_date" and type(parsed) is date:
        if parsed > today:
            scan.counters["release_date:미래 출시일 (유지 정책)"] += 1
        elif parsed < EARLIEST_PLAUSIBLE_DATE:
            scan.viol.add(C_QUALITY, f"release_date: {EARLIEST_PLAUSIBLE_DATE} 이전 (이상치 후보)", WARNING, rownum, parsed)
    elif col.name == "avg_playtime" and isinstance(parsed, int):
        if parsed > PLAYTIME_WARN_ABOVE:
            scan.viol.add(C_QUALITY, f"avg_playtime: {PLAYTIME_WARN_ABOVE:,}분 초과 (이상치 후보)", WARNING, rownum, parsed)
        if parsed == 0:
            scan.counters["avg_playtime:0 (유지 정책)"] += 1


# ---------------------------------------------------------------- 결과 변환
def scan_findings(scan, scope, fnd):
    t = scan.table.name
    if scan.aborted:
        fnd.add(FAIL, scope, t, C_STRUCT, f"파일 읽기 오류: {scan.aborted}")
    if scan.raw.bom:
        fnd.add(FAIL, scope, t, "인코딩", "UTF-8 BOM 이 존재함 (전처리 규약: BOM 없음)")
    if scan.raw.crlf_lines:
        fnd.add(WARNING, scope, t, "줄바꿈", f"CRLF 줄 {scan.raw.crlf_lines:,}개 (전처리 규약은 LF)")
    if scan.raw.quoted_empty:
        fnd.add(WARNING, scope, t, C_NULLREP,
                f'따옴표로 감싼 빈 필드("") {scan.raw.quoted_empty:,}행 - NULL 과 빈 문자열이 혼용되었을 수 있음')
    by_cat = {}
    for (cat, key), (sev, count, examples) in scan.viol.data.items():
        by_cat.setdefault(cat, []).append((key, sev, count, examples))
    for cat in CATEGORIES:
        entries = by_cat.get(cat)
        if not entries:
            fnd.add(PASS, scope, t, cat)
            continue
        status = FAIL if any(e[1] == FAIL for e in entries) else WARNING
        lines = []
        for key, sev, count, examples in entries:
            lines.append(f"[{sev}] {key}: {count:,}건 | 예: " + " / ".join(examples))
        fnd.add(status, scope, t, cat, "\n".join(lines))


def stats_lines(scan):
    table = scan.table
    lines = []
    for i, col in enumerate(table.columns.values()):
        nulls = scan.nulls.get(i, 0)
        lo, hi = scan.stats.get("min", [None] * 99)[i], scan.stats.get("max", [None] * 99)[i]
        is_len = col.type in ("VARCHAR", "CHAR") or col.type in TEXT_MAX_BYTES
        if lo is None:
            rng = "-"
        elif is_len:
            rng = f"길이 {lo}~{hi}"
        else:
            rng = f"{lo}~{hi}"
        pct = f"{nulls / scan.rows * 100:.2f}%" if scan.rows else "-"
        lines.append(f"{col.name} [{col.type}{col.args if col.args else ''}{' UNSIGNED' if col.unsigned else ''}]: "
                     f"NULL {nulls:,} ({pct}), 값 범위 {rng}")
    for k, v in sorted(scan.counters.items()):
        lines.append(f"{k}: {v:,}건")
    return lines


# ---------------------------------------------------------------- 외부 정보(규약/로그) 읽기
def read_null_token():
    try:
        text = PREPROCESS_PY.read_text(encoding="utf-8")
    except OSError:
        return "", "preprocess.py 를 읽을 수 없어 기본값 \"\" 사용"
    m = re.search(r'^NULL_TOKEN\s*=\s*"((?:[^"\\]|\\.)*)"', text, re.M)
    if not m:
        return "", "preprocess.py 에서 NULL_TOKEN 을 찾지 못해 기본값 \"\" 사용"
    return m.group(1).encode("utf-8").decode("unicode_escape"), ""


def parse_report(path):
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")

    def num(label):
        m = re.search(rf"\|\s*{label}[^|]*\|\s*([\d,]+)\s*\|", text)
        return int(m.group(1).replace(",", "")) if m else None

    tables = {m.group(1): int(m.group(2).replace(",", ""))
              for m in re.finditer(r"^\|\s*(\w+)\s*\|\s*([\d,]+)\s*\|\s*$", text, re.M) if m.group(1) in TABLES}
    return {"inspected": num("원본 검사 게임 수"), "ok": num("정상 처리 게임 수"),
            "excluded": num("제외 게임 수"), "errored": num("오류 게임 수"), "tables": tables}


def read_log_ids(path):
    if not path.is_file():
        return None
    ids = []
    seen = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            first = line.rstrip("\n").split("\t", 1)[0]
            if first and first not in seen:
                seen.add(first)
                ids.append(first)
    return ids


# ---------------------------------------------------------------- 데이터셋 단위 검증
def order_tables(schema):
    return sorted(TABLES, key=lambda n: len(schema.tables[n].fks) if n in schema.tables else 0)


def run_dataset(directory, scope, is_full, ctx_base, fnd):
    schema = ctx_base.schema
    today = date.today()
    scans = {}
    started = time.perf_counter()
    needed = {(fk.ref_table, fk.ref_cols) for n in TABLES if n in schema.tables for fk in schema.tables[n].fks}
    ctx = Context(schema, ctx_base.null_token, {k: set() for k in needed}, ctx_base.astral_ok)
    log(f"[{scope}] 검증 시작: {directory}")

    present = {}
    for name in TABLES:
        path = directory / f"{name}.csv"
        if name not in schema.tables:
            continue
        if not path.is_file():
            fnd.add(FAIL, scope, name, "파일 존재", f"없음: {path}")
            for k in ctx.keysets:
                if k[0] == name:
                    ctx.keysets[k] = None
            continue
        present[name] = path
        fnd.add(PASS, scope, name, "파일 존재", f"{path.name} ({human_size(path.stat().st_size)})")

    for name in order_tables(schema):
        if name not in present:
            continue
        scan = scan_table(schema.tables[name], present[name], ctx, today)
        scans[name] = scan
        if not scan.header_ok:
            fnd.add(FAIL, scope, name, "컬럼명", f"헤더 불일치: CSV={scan.header} / 스키마={list(schema.tables[name].columns)}")
            for k in ctx.keysets:
                if k[0] == name:
                    ctx.keysets[k] = None
            continue
        fnd.add(PASS, scope, name, "컬럼명", ", ".join(scan.header))
        fnd.add(PASS if scan.rows else WARNING, scope, name, "레코드 수", f"{scan.rows:,}행" + ("" if scan.rows else " (헤더만 존재)"))
        scan_findings(scan, scope, fnd)
        fnd.add(PASS, scope, name, "컬럼 통계", "\n".join(stats_lines(scan)))
        log(f"[{scope}] {name}.csv {scan.rows:,}행 완료")

    post_checks(directory, scope, is_full, ctx, scans, fnd)
    log(f"[{scope}] 완료 ({format_duration(time.perf_counter() - started)})")
    return scans


def post_checks(directory, scope, is_full, ctx, scans, fnd):
    schema = ctx.schema
    game = scans.get("game")

    if is_full:
        if game is None or not game.header_ok:
            fnd.add(FAIL, scope, "game", "예상 레코드 수", "game.csv 를 읽을 수 없음")
        elif game.rows == EXPECTED_FULL_GAMES:
            fnd.add(PASS, scope, "game", "예상 레코드 수", f"{game.rows:,} == {EXPECTED_FULL_GAMES:,}")
        else:
            fnd.add(FAIL, scope, "game", "예상 레코드 수", f"{game.rows:,} != 예상 {EXPECTED_FULL_GAMES:,}")

    # 전처리 보고서/로그와 교차 검증
    report = parse_report(directory / "preprocess_report.md")
    excluded = read_log_ids(directory / "excluded_games.log")
    errored = read_log_ids(directory / "errors.log")
    if report is None:
        fnd.add(WARNING, scope, "-", "전처리 보고서 대조", "preprocess_report.md 없음 (교차 검증 생략)")
    else:
        for name, count in report["tables"].items():
            scan = scans.get(name)
            if scan and scan.header_ok and scan.rows != count:
                fnd.add(FAIL, scope, name, "보고서 대조", f"CSV {scan.rows:,}행 != 보고서 {count:,}행")
        if game and report["ok"] is not None and game.rows != report["ok"]:
            fnd.add(FAIL, scope, "game", "보고서 대조", f"game.csv {game.rows:,}행 != 보고서 정상 처리 {report['ok']:,}")
        if excluded is not None and report["excluded"] is not None and len(excluded) != report["excluded"]:
            fnd.add(FAIL, scope, "-", "로그 대조", f"excluded_games.log {len(excluded):,}건 != 보고서 제외 {report['excluded']:,}건")
        if errored is not None and report["errored"] is not None and len(errored) != report["errored"]:
            fnd.add(FAIL, scope, "-", "로그 대조", f"errors.log {len(errored):,}건 != 보고서 오류 {report['errored']:,}건")
        if game and None not in (report["inspected"],) and excluded is not None and errored is not None:
            total = game.rows + len(excluded) + len(errored)
            if total != report["inspected"]:
                fnd.add(FAIL, scope, "-", "게임 수 합계 대조",
                        f"game {game.rows:,} + 제외 {len(excluded):,} + 오류 {len(errored):,} = {total:,} != 검사 {report['inspected']:,}")
            else:
                fnd.add(PASS, scope, "-", "게임 수 합계 대조",
                        f"검사 {report['inspected']:,} = game {game.rows:,} + 제외 {len(excluded):,} + 오류 {len(errored):,}")
    if errored:
        fnd.add(WARNING, scope, "-", "오류 게임", f"errors.log 에 {len(errored):,}개 게임이 기록되어 있어 CSV 에서 빠져 있음")
    if excluded:
        listed = ", ".join(excluded[:10]) + (" ..." if len(excluded) > 10 else "")
        leaked = set(excluded) & {str(i) for i in (game.pk_values if game else set())}
        if leaked:
            fnd.add(FAIL, scope, "game", "제외 게임 혼입", f"제외된 AppID 가 game.csv 에 존재: {sorted(leaked)[:10]}")
        else:
            fnd.add(PASS, scope, "game", "제외 게임 미포함", f"제외 {len(excluded):,}건 ({listed}) 모두 game.csv 에 없음")

    # UNIQUE + collation
    declared = ctx.schema.collation
    for name, scan in scans.items():
        if not scan.header_ok:
            continue
        for idx_name, (cols, values) in scan.uniq.items():
            table = scan.table
            if len(cols) != 1 or table.columns[cols[0]].type not in ("VARCHAR", "CHAR"):
                continue
            if declared.endswith("_bin"):
                fnd.add(PASS, scope, name, f"collation 충돌 ({idx_name})", f"{declared}: 바이너리 비교이므로 정확 일치 검사로 충분")
                continue
            sims = [s for s in COLLATION_SIMS if not declared or s[0] == declared] or list(COLLATION_SIMS)
            results = [(sim_name, collision_groups(values, fn)) for sim_name, fn in sims]
            hits = [(n, g) for n, g in results if g]
            if not hits:
                fnd.add(PASS, scope, name, f"collation 충돌 ({idx_name})",
                        f"{', '.join(n for n, _ in results)} 근사 기준 충돌 없음 (고유 값 {len(values):,}개; 근사 검사임)")
                continue
            lines = []
            status = WARNING
            for sim_name, groups in hits:
                lines.append(f"{sim_name} 근사: {len(groups)}그룹 | 예: " + " / ".join(str(g[:4]) for g in groups[:EXAMPLES]))
                if declared == sim_name or sim_name == "utf8mb4_0900_ai_ci":
                    status = FAIL  # 선언된 collation 이거나 MySQL 8 기본 collation
            lines.append("병합하지 않음. 적재 시 UNIQUE 오류가 날 수 있으므로 사용자가 직접 판단해야 함")
            fnd.add(status, scope, name, f"collation 충돌 ({idx_name})", "\n".join(lines))
        # AUTO_INCREMENT PK 연속성
        pk = scan.table.pk
        if len(pk) == 1 and scan.table.columns[pk[0]].auto_increment and scan.pk_values:
            ids = scan.pk_values
            if min(ids) == 1 and max(ids) == len(ids):
                fnd.add(PASS, scope, name, "ID 연속성", f"{pk[0]} 가 1~{len(ids):,} 연속")
            else:
                fnd.add(WARNING, scope, name, "ID 연속성", f"{pk[0]} 범위 {min(ids)}~{max(ids)}, 개수 {len(ids):,} (결번 존재)")

    # 분류 없는 게임 / 미사용 분류
    if game and game.header_ok:
        game_ids = game.pk_values
        linked_any = set()
        for link in ("game_genre", "game_tag", "game_category"):
            scan = scans.get(link)
            if not scan or not scan.header_ok:
                continue
            tbl = scan.table
            game_fk = next((fk for fk in tbl.fks if fk.ref_table == "game"), None)
            cat_fk = next((fk for fk in tbl.fks if fk.ref_table != "game"), None)
            if not game_fk or not cat_fk:
                continue
            linked = scan.child_sets[game_fk.name]
            linked_any |= linked
            missing = len(game_ids - linked)
            label = LABELS.get(cat_fk.ref_table, cat_fk.ref_table)
            pct = f"{missing / len(game_ids) * 100:.2f}%" if game_ids else "-"
            status = WARNING if game_ids and not scan.rows else PASS
            fnd.add(status, scope, link, f"{label} 없는 게임 수", f"{missing:,}개 / 전체 {len(game_ids):,}개 ({pct})")
            parent = scans.get(cat_fk.ref_table)
            if parent and parent.header_ok:
                unused = len(parent.pk_values - scan.child_sets[cat_fk.name])
                fnd.add(PASS if unused == 0 else WARNING, scope, cat_fk.ref_table, f"미사용 {label}",
                        f"{unused:,}개 (연결 레코드가 없는 {label})" if unused else "모든 항목이 1건 이상 연결됨")
        if len(linked_any) or game_ids:
            fnd.add(PASS, scope, "game", "세 분류 모두 없는 게임 수",
                    f"{len(game_ids - linked_any):,}개 / 전체 {len(game_ids):,}개")


# ---------------------------------------------------------------- 샘플 vs 전체 / 대표 레코드
def compare_sample_with_full(fnd):
    sample_path, full_path = SAMPLE_DIR / "game.csv", PROCESSED_DIR / "game.csv"
    scope = "샘플-전체 대조"
    if not (sample_path.is_file() and full_path.is_file()):
        fnd.add(WARNING, scope, "game", "대조", "game.csv 가 없어 생략")
        return
    sample = {}
    with open(sample_path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            if row:
                sample[row[0]] = row
            if len(sample) > MAX_SAMPLE_COMPARE:
                fnd.add(WARNING, scope, "game", "대조", f"샘플이 {MAX_SAMPLE_COMPARE:,}행을 넘어 생략")
                return
    found, different = 0, []
    with open(full_path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            if row and row[0] in sample:
                found += 1
                if sample[row[0]] != row:
                    different.append(row[0])
    missing = len(sample) - found
    if missing or different:
        fnd.add(FAIL if different else WARNING, scope, "game", "샘플 레코드 일치",
                f"전체에 없음 {missing}건, 내용 다름 {len(different)}건 {different[:5]}")
    else:
        fnd.add(PASS, scope, "game", "샘플 레코드 일치", f"샘플 {len(sample):,}행이 전체 game.csv 와 동일")


def pick_rows(path, total):
    wanted = sorted({0, total // 2, total - 1}) if total else []
    rows = []
    if not wanted:
        return rows
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader, None)
        for i, row in enumerate(reader):
            if i in wanted:
                rows.append((i + 1, row))
            if i >= wanted[-1]:
                break
    return rows


def print_samples(scope, scans):
    print(f"\n[{scope}] 테이블별 대표 레코드 (첫 행 / 중간 행 / 마지막 행)")
    for name in TABLES:
        scan = scans.get(name)
        if not scan or not scan.header_ok:
            print(f"  - {name}: (없음 또는 헤더 오류)")
            continue
        print(f"  - {name} ({scan.rows:,}행)")
        try:
            rows = pick_rows(scan.path, scan.rows)
        except (csv.Error, UnicodeDecodeError, OSError) as exc:
            print(f"      읽기 오류: {exc}")
            continue
        for rownum, row in rows:
            pairs = ", ".join(f"{h}={short(v, 60) if v != '' else '<NULL>'}" for h, v in zip(scan.header, row))
            print(f"      #{rownum}: {pairs}")


# ---------------------------------------------------------------- 출력
def render(fnd, scopes):
    for scope in scopes:
        print("\n" + "=" * 78)
        print(f"[{scope}]")
        print("=" * 78)
        items = [i for i in fnd.items if i[1] == scope]
        passes = {}
        for status, _scope, table, check, detail in items:
            if status == PASS and not detail:
                passes.setdefault(table, []).append(check)
                continue
            print(f"[{status:<7}] {table} · {check}")
            for line in detail.split("\n") if detail else []:
                print(f"            {line}")
        for table, checks in passes.items():
            print(f"[{PASS:<7}] {table} · " + ", ".join(checks))


def render_summary(fnd):
    counts = Counter(i[0] for i in fnd.items)
    print("\n" + "=" * 78)
    print("최종 검증 결과")
    print("=" * 78)
    for status in (FAIL, WARNING):
        for st, scope, table, check, _d in fnd.items:
            if st == status:
                print(f"  [{status}] {scope} / {table} / {check}")
    print(f"\n  PASS {counts[PASS]}건 | WARNING {counts[WARNING]}건 | FAIL {counts[FAIL]}건")
    print(f"  ==> 최종 판정: {fnd.worst()}")
    print("\n  검증 한계: MySQL 서버에 접속하지 않으므로 collation 은 근사 규칙(utf8mb4_0900_ai_ci / "
          "utf8mb4_general_ci 모방)으로만 검사했고,")
    print("  서버 SQL_MODE 에 따른 자동 변환·경고는 재현하지 않았습니다. 최종 확인은 실제 적재 시의 오류 여부로 해야 합니다.")


def parse_args():
    parser = argparse.ArgumentParser(description="SteamMate 전처리 CSV 독립 검증 (읽기 전용)")
    parser.add_argument("--schema", type=Path, default=None, help="검증 기준 SQL 파일 (기본: sql/ 폴더의 최신 .sql)")
    return parser.parse_args()


def main():
    args = parse_args()
    started = time.perf_counter()
    csv.field_size_limit(2**24)
    try:
        schema_path = args.schema or find_latest_schema()
        if not schema_path.is_file():
            raise FatalError(f"스키마 파일이 없습니다: {schema_path}")
        schema = parse_schema(schema_path.resolve())
    except FatalError as exc:
        print(f"치명적 오류: {exc}", file=sys.stderr)
        return 2

    fnd = Findings()
    schema_findings(schema, fnd)
    token, note = read_null_token()
    fnd.add(WARNING if note else PASS, "스키마", "-", "NULL 표현",
            f"NULL_TOKEN = {token!r}" + (" (빈 필드)" if token == "" else "") + (f" - {note}" if note else ""))
    astral_ok = schema.charset in ("utf8mb4", "")
    base = Context(schema, token, {}, astral_ok)

    scopes = ["전체 (data/processed)", "샘플 (data/processed/sample)"]
    full_scans = run_dataset(PROCESSED_DIR, scopes[0], True, base, fnd)
    sample_scans = run_dataset(SAMPLE_DIR, scopes[1], False, base, fnd)
    compare_sample_with_full(fnd)

    render(fnd, ["스키마", *scopes, "샘플-전체 대조"])
    print_samples(scopes[0], full_scans)
    print_samples(scopes[1], sample_scans)
    render_summary(fnd)
    print(f"\n  총 소요 시간: {format_duration(time.perf_counter() - started)}")
    return 1 if fnd.worst() == FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
