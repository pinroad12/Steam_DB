"""SteamMate 원본 데이터셋(JSON/CSV) 검증 스크립트 (읽기 전용).

- data/raw/ 의 JSON 은 ijson 으로 스트리밍, CSV 는 csv 모듈로 순차 처리한다.
- 게임 레코드를 리스트로 누적하지 않고 통계, 고유 ID, 고유 이름만 보관한다.
- 원본 파일, MySQL, .env 에는 접근하지 않으며 어떤 데이터도 수정하지 않는다.
- sql/ 폴더의 스키마 파일은 텍스트로만 읽는다.

사용 예:
    python scripts/inspect_json.py
    python scripts/inspect_json.py --limit 20000     # 앞부분만 빠르게 점검
"""

import argparse
import csv
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

try:
    import ijson
except ImportError:
    sys.exit("ijson 이 설치되어 있지 않습니다. 'pip install ijson' 실행 후 다시 시도하세요.")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = PROJECT_ROOT / "data" / "raw"
SQL_DIR = PROJECT_ROOT / "sql"

UINT_MAX = 4_294_967_295
PROGRESS_EVERY = 50_000
EXAMPLE_LIMIT = 5
ID_RE = re.compile(r"0|[1-9][0-9]*")

# 논리 필드 -> 실제 필드명 후보 (먼저 발견되는 이름을 실제 필드명으로 사용)
FIELD_CANDIDATES = {
    "name": ("name", "Name", "game_name"),
    "release_date": ("release_date", "Release date", "releaseDate"),
    "price": ("price", "Price"),
    "header_image": ("header_image", "Header image", "headerImage"),
    "avg_playtime": ("average_playtime_forever", "Average playtime forever", "avg_playtime"),
    "genres": ("genres", "Genres"),
    "tags": ("tags", "Tags"),
    "categories": ("categories", "Categories"),
}
LABELS = {
    "name": "게임 이름",
    "release_date": "출시일",
    "price": "가격",
    "header_image": "헤더 이미지",
    "avg_playtime": "전체 평균 플레이 시간",
    "genres": "장르",
    "tags": "태그",
    "categories": "카테고리",
}
INNER_ID_CANDIDATES = ("appid", "app_id", "AppID", "steam_appid", "id")

DATE_FORMATS = (
    ("%b %d, %Y", "full"),
    ("%B %d, %Y", "full"),
    ("%Y-%m-%d", "full"),
    ("%d %b, %Y", "full"),
    ("%d %b %Y", "full"),
    ("%b %Y", "month_only"),
    ("%B %Y", "month_only"),
    ("%Y", "year_only"),
)
MYSQL_DATE_MIN = datetime(1000, 1, 1)

conflict_count = 0


# ---------------------------------------------------------------- 출력 도구
def h1(title):
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def h2(title):
    print("\n" + "-" * 78)
    print(f"[{title}]")
    print("-" * 78)


def kv(label, value, indent=2):
    print(f"{' ' * indent}{label}: {value}")


def human_size(n):
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:,.2f} {unit}" if unit != "B" else f"{int(size):,} B"
        size /= 1024


def note(level, message):
    global conflict_count
    if level == "충돌":
        conflict_count += 1
    print(f"  [{level}] {message}")


def progress(label, count):
    print(f"  ... {label} {count:,}건 처리", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 값 분석 도구
def type_name(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, (float, Decimal)):
        return "float"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "dict"
    return type(v).__name__


def is_number(v):
    return isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)


def truncate(v, n=100):
    s = v if isinstance(v, str) else repr(v)
    s = s.replace("\n", " ").replace("\r", " ")
    return s if len(s) <= n else f"{s[:n]}...(+{len(s) - n}자)"


def preview(v, limit=5):
    """출력용 축약본. 원본 객체를 참조하지 않는 작은 복사본을 만든다."""
    if isinstance(v, str):
        return truncate(v, 80)
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, list):
        out = [preview(x) for x in v[:limit]]
        if len(v) > limit:
            out.append(f"... 총 {len(v)}개")
        return out
    if isinstance(v, dict):
        out = {str(k): preview(x) for k, x in list(v.items())[:limit]}
        if len(v) > limit:
            out["..."] = f"총 {len(v)}개"
        return out
    return v


def classify(v):
    if v is None:
        return "null"
    if isinstance(v, str):
        if v == "":
            return "empty_str"
        if not v.strip():
            return "blank_str"
    elif isinstance(v, list) and not v:
        return "empty_list"
    elif isinstance(v, dict) and not v:
        return "empty_dict"
    return "value"


def structure_of(v):
    if isinstance(v, list):
        labels = set()
        for x in v:
            if isinstance(x, dict):
                labels.add("dict{" + ",".join(sorted(x.keys())) + "}")
            else:
                labels.add(type_name(x))
        return "list<" + ("|".join(sorted(labels)) if labels else "empty") + ">"
    if isinstance(v, dict):
        vals = {type_name(x) for x in v.values()}
        return "dict<str->" + ("|".join(sorted(vals)) if vals else "empty") + ">"
    return type_name(v)


def extract_names(v):
    """list<str>, list<dict(name)>, dict<이름->값> 에서 이름만 추출한다."""
    if isinstance(v, list):
        for x in v:
            if isinstance(x, str):
                yield x
            elif isinstance(x, dict):
                for k in ("name", "description", "tag"):
                    if isinstance(x.get(k), str):
                        yield x[k]
                        break
    elif isinstance(v, dict):
        for k in v.keys():
            yield k


# ---------------------------------------------------------------- 집계 클래스
class FieldStats:
    __slots__ = ("present", "kinds", "types")

    def __init__(self):
        self.present = 0
        self.kinds = Counter()
        self.types = Counter()

    def add(self, v):
        self.present += 1
        self.kinds[classify(v)] += 1
        self.types[type_name(v)] += 1


class IdTracker:
    def __init__(self):
        self.ids = set()
        self.total = 0
        self.missing = 0
        self.invalid = 0
        self.out_of_range = 0
        self.duplicates = 0
        self.invalid_examples = []
        self.duplicate_examples = []

    def add(self, raw):
        self.total += 1
        if raw is None or (isinstance(raw, str) and raw.strip() == ""):
            self.missing += 1
            return
        value = None
        if isinstance(raw, bool):
            pass
        elif isinstance(raw, int) and raw >= 0:
            value = raw
        elif isinstance(raw, str) and ID_RE.fullmatch(raw):
            value = int(raw)
        if value is None:
            self.invalid += 1
            if len(self.invalid_examples) < EXAMPLE_LIMIT:
                self.invalid_examples.append(truncate(raw, 40))
            return
        if value > UINT_MAX:
            self.out_of_range += 1
        if value in self.ids:
            self.duplicates += 1
            if len(self.duplicate_examples) < EXAMPLE_LIMIT:
                self.duplicate_examples.append(value)
        else:
            self.ids.add(value)


class TextAgg:
    def __init__(self):
        self.lengths = Counter()
        self.max_len = -1
        self.max_example = None
        self.non_str = Counter()
        self.non_http = 0

    def add(self, v):
        if not isinstance(v, str):
            self.non_str[type_name(v)] += 1
            return
        n = len(v)
        self.lengths[n] += 1
        if n > self.max_len:
            self.max_len = n
            self.max_example = truncate(v, 120)
        if v and not v.startswith(("http://", "https://")):
            self.non_http += 1

    def over(self, limit):
        return sum(c for n, c in self.lengths.items() if n > limit)


class NumAgg:
    def __init__(self):
        self.n = 0
        self.min = None
        self.max = None
        self.zero = 0
        self.negative = 0
        self.non_integer = 0
        self.over_2dp = 0
        self.non_numeric = Counter()

    def add(self, v):
        if not is_number(v):
            self.non_numeric[type_name(v)] += 1
            return
        x = float(v)
        self.n += 1
        if self.min is None or x < self.min:
            self.min = x
        if self.max is None or x > self.max:
            self.max = x
        if x == 0:
            self.zero += 1
        if x < 0:
            self.negative += 1
        if x != int(x):
            self.non_integer += 1
        if isinstance(v, Decimal):
            try:
                if v != v.quantize(Decimal("0.01")):
                    self.over_2dp += 1
            except InvalidOperation:
                self.over_2dp += 1
        elif abs(x * 100 - round(x * 100)) > 1e-6:
            self.over_2dp += 1


class DateAgg:
    def __init__(self):
        self.shapes = Counter()
        self.shape_examples = {}
        self.kinds = Counter()
        self.unparsable = 0
        self.unparsable_examples = []
        self.non_str = Counter()
        self.min = None
        self.max = None
        self.below_mysql_min = 0

    def add(self, v):
        if not isinstance(v, str):
            self.non_str[type_name(v)] += 1
            return
        if v == "":
            self.shapes["(빈 문자열)"] += 1
            return
        shape = re.sub(r"[A-Za-z]+", "A", re.sub(r"\d+", "9", v))
        self.shapes[shape] += 1
        if shape not in self.shape_examples and len(self.shape_examples) < 30:
            self.shape_examples[shape] = v
        for fmt, kind in DATE_FORMATS:
            try:
                parsed = datetime.strptime(v, fmt)
            except ValueError:
                continue
            self.kinds[kind] += 1
            if self.min is None or parsed < self.min:
                self.min = parsed
            if self.max is None or parsed > self.max:
                self.max = parsed
            if parsed < MYSQL_DATE_MIN:
                self.below_mysql_min += 1
            return
        self.unparsable += 1
        if len(self.unparsable_examples) < EXAMPLE_LIMIT * 2:
            self.unparsable_examples.append(truncate(v, 60))


class NameAgg:
    """genres / tags / categories 처럼 이름 목록을 가진 필드."""

    def __init__(self):
        self.structures = Counter()
        self.examples = {}
        self.names = Counter()
        self.records_with_items = 0
        self.max_items = 0
        self.dup_in_record = 0
        self.dup_examples = []

    def add(self, v):
        sig = structure_of(v)
        self.structures[sig] += 1
        if sig not in self.examples and len(self.examples) < 20:
            self.examples[sig] = preview(v)
        names = list(extract_names(v))
        if names:
            self.records_with_items += 1
            self.max_items = max(self.max_items, len(names))
            self.names.update(names)
            if len(set(names)) != len(names):
                self.dup_in_record += 1
                if len(self.dup_examples) < EXAMPLE_LIMIT:
                    self.dup_examples.append(preview(names))

    def max_name(self):
        if not self.names:
            return 0, None
        longest = max(self.names, key=len)
        return len(longest), truncate(longest, 80)

    def over(self, limit):
        return [n for n in self.names if len(n) > limit]

    def collisions(self):
        groups = defaultdict(list)
        for n in self.names:
            groups[n.strip().casefold()].append(n)
        return [g for g in groups.values() if len(g) > 1]


class JsonScan:
    def __init__(self):
        self.top_type = None
        self.total = 0
        self.non_dict = 0
        self.ids = IdTracker()
        self.inner_id_fields = Counter()
        self.inner_id_mismatch = 0
        self.fields = {}
        self.kinds = {k: Counter() for k in FIELD_CANDIDATES}
        self.types = {k: Counter() for k in FIELD_CANDIDATES}
        self.resolved = {k: Counter() for k in FIELD_CANDIDATES}
        self.aggs = {
            "name": TextAgg(),
            "release_date": DateAgg(),
            "price": NumAgg(),
            "header_image": TextAgg(),
            "avg_playtime": NumAgg(),
            "genres": NameAgg(),
            "tags": NameAgg(),
            "categories": NameAgg(),
        }
        self.samples_rich = []
        self.samples_first = []
        self.error = None
        self.elapsed = 0.0

    @property
    def records(self):
        return self.total - self.non_dict

    def add_record(self, key, rec):
        self.total += 1
        if self.top_type == "object":
            self.ids.add(key)
        if not isinstance(rec, dict):
            self.non_dict += 1
            if self.top_type == "array":
                self.ids.add(None)
            return

        for field, value in rec.items():
            stats = self.fields.get(field)
            if stats is None:
                stats = self.fields[field] = FieldStats()
            stats.add(value)

        inner = None
        for cand in INNER_ID_CANDIDATES:
            if cand in rec:
                self.inner_id_fields[cand] += 1
                if inner is None:
                    inner = rec[cand]
        if self.top_type == "array":
            self.ids.add(inner)
        elif inner is not None and str(inner) != str(key):
            self.inner_id_mismatch += 1

        picked = {}
        for logical, candidates in FIELD_CANDIDATES.items():
            for cand in candidates:
                if cand in rec:
                    value = rec[cand]
                    self.resolved[logical][cand] += 1
                    self.kinds[logical][classify(value)] += 1
                    self.types[logical][type_name(value)] += 1
                    self.aggs[logical].add(value)
                    picked[logical] = value
                    break
            else:
                self.kinds[logical]["missing"] += 1

        if len(self.samples_first) < 3 or len(self.samples_rich) < 3:
            sample = {"AppID": key if self.top_type == "object" else inner}
            for logical in FIELD_CANDIDATES:
                sample[logical] = preview(picked[logical]) if logical in picked else "<필드 없음>"
            if len(self.samples_first) < 3:
                self.samples_first.append(sample)
            complete = all(
                logical in picked and classify(picked[logical]) == "value"
                for logical in ("name", "release_date", "header_image", "genres", "tags", "categories")
            )
            if complete and len(self.samples_rich) < 3:
                self.samples_rich.append(sample)


class CsvScan:
    def __init__(self):
        self.header = []
        self.records = 0
        self.blank_rows = 0
        self.row_lengths = Counter()
        self.ids = IdTracker()
        self.id_index = None
        self.first_row = None
        self.mismatch_row = None
        self.error = None
        self.elapsed = 0.0


# ---------------------------------------------------------------- 스캔
def detect_top_level(f):
    head = f.read(4096)
    f.seek(0)
    first = head.lstrip(b"\xef\xbb\xbf \t\r\n")[:1]
    if first == b"{":
        return "object"
    if first == b"[":
        return "array"
    return "unknown"


def scan_json(path, scan, limit):
    started = time.time()
    try:
        with open(path, "rb") as f:
            scan.top_type = detect_top_level(f)
            if scan.top_type == "object":
                stream = ijson.kvitems(f, "")
            elif scan.top_type == "array":
                stream = ((None, rec) for rec in ijson.items(f, "item"))
            else:
                raise ValueError("JSON 최상위가 객체({)도 배열([)도 아닙니다.")
            for key, rec in stream:
                scan.add_record(key, rec)
                if scan.total % PROGRESS_EVERY == 0:
                    progress("JSON", scan.total)
                if limit and scan.total >= limit:
                    break
    except Exception as exc:  # 부분 결과라도 보고하기 위해 예외를 기록한다
        scan.error = f"{type(exc).__name__}: {exc}"
    scan.elapsed = time.time() - started


def scan_csv(path, scan, limit):
    started = time.time()
    csv.field_size_limit(2**31 - 1)
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            scan.header = next(reader)
            if "AppID" in scan.header:
                scan.id_index = scan.header.index("AppID")
            else:
                scan.id_index = 0
            for row in reader:
                if not row:
                    scan.blank_rows += 1
                    continue
                scan.records += 1
                scan.row_lengths[len(row)] += 1
                raw = row[scan.id_index] if len(row) > scan.id_index else None
                scan.ids.add(raw)
                if scan.first_row is None:
                    scan.first_row = [truncate(x, 50) for x in row]
                if scan.mismatch_row is None and len(row) != len(scan.header):
                    scan.mismatch_row = [truncate(x, 50) for x in row]
                if scan.records % PROGRESS_EVERY == 0:
                    progress("CSV", scan.records)
                if limit and scan.records >= limit:
                    break
    except Exception as exc:
        scan.error = f"{type(exc).__name__}: {exc}"
    scan.elapsed = time.time() - started


# ---------------------------------------------------------------- 스키마 파싱
CREATE_RE = re.compile(
    r"CREATE TABLE(?:\s+IF NOT EXISTS)?\s+(?:`?\w+`?\.)?`?(\w+)`?\s*\((.*?)\)\s*ENGINE",
    re.S | re.I,
)
COL_RE = re.compile(r"^\s*`(\w+)`\s+(\w+)(?:\((\d+)(?:\s*,\s*(\d+))?\))?(\s+UNSIGNED)?(.*)$", re.I)


def load_schema():
    schema = {}
    files = sorted(SQL_DIR.glob("*.sql")) if SQL_DIR.is_dir() else []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for table, body in CREATE_RE.findall(text):
            cols = schema.setdefault(table, {})
            for line in body.splitlines():
                m = COL_RE.match(line)
                if not m:
                    continue
                name, typ, length, scale, unsigned, rest = m.groups()
                cols[name] = {
                    "type": typ.upper(),
                    "length": int(length) if length else None,
                    "scale": int(scale) if scale else None,
                    "unsigned": bool(unsigned),
                    "not_null": "NOT NULL" in rest.upper(),
                }
    return schema, files


def col_def(schema, table, col):
    return schema.get(table, {}).get(col)


def fmt_col(c):
    if c is None:
        return "(스키마에서 찾지 못함)"
    t = c["type"]
    if c["length"] is not None:
        t += f"({c['length']}" + (f",{c['scale']}" if c["scale"] is not None else "") + ")"
    if c["unsigned"]:
        t += " UNSIGNED"
    return t + (" NOT NULL" if c["not_null"] else " NULL")


def col_len(schema, table, col, default):
    c = col_def(schema, table, col)
    return c["length"] if c and c["length"] else default


# ---------------------------------------------------------------- 보고: 1. 기본 구조
def report_files(files, json_path, csv_path):
    h1("0. 대상 파일")
    if not files:
        print("  data/raw/ 에 파일이 없습니다.")
        return
    for p in files:
        mark = ""
        if p == json_path:
            mark = "  <- JSON 검증 대상"
        elif p == csv_path:
            mark = "  <- CSV 검증 대상"
        print(f"  {p.name:<30} {human_size(p.stat().st_size):>14}{mark}")


def report_basic(scan, json_path):
    h1("1. 기본 구조 검증 (JSON)")
    if json_path is None:
        print("  JSON 파일이 없어 건너뜁니다.")
        return
    kv("파일명", json_path.name)
    kv("파일 크기", f"{human_size(json_path.stat().st_size)} ({json_path.stat().st_size:,} bytes)")
    kv("ijson 백엔드", getattr(ijson, "backend", "unknown"))
    kv("스캔 소요 시간", f"{scan.elapsed:,.1f}초")
    if scan.error:
        print(f"  [경고] 스캔 중 오류로 중단되었습니다. 아래는 부분 결과입니다: {scan.error}")

    h2("최상위 구조 / AppID 위치 / 레코드 수")
    top = {"object": "객체(dict)", "array": "배열(list)"}.get(scan.top_type, "알 수 없음")
    kv("최상위 구조", top)
    if scan.top_type == "object":
        kv("AppID 위치", "객체의 키 (키가 AppID 문자열)")
        if scan.inner_id_fields:
            fields = ", ".join(f"{k}={v:,}건" for k, v in scan.inner_id_fields.items())
            kv("내부 ID 필드", f"존재 ({fields}); 키와 불일치 {scan.inner_id_mismatch:,}건")
        else:
            kv("내부 ID 필드", "없음 (레코드 내부에는 AppID 필드가 없음)")
    elif scan.top_type == "array":
        kv("AppID 위치", "각 요소의 내부 필드: " + (", ".join(scan.inner_id_fields) or "찾지 못함"))
    kv("전체 게임 레코드 수", f"{scan.total:,}")
    if scan.non_dict:
        kv("객체가 아닌 레코드", f"{scan.non_dict:,}")

    h2("전체 JSON 필드명 및 자료형")
    print(f"  {'필드명':<28}{'존재 레코드':>12}  자료형(개수)")
    for name, st in sorted(scan.fields.items(), key=lambda kv_: -kv_[1].present):
        types = ", ".join(f"{t}={c:,}" for t, c in st.types.most_common())
        print(f"  {name:<28}{st.present:>12,}  {types}")

    h2("대표 게임 3개 (필요 필드, 긴 값은 축약 표시)")
    samples = list(scan.samples_rich)
    seen = {s["AppID"] for s in samples}
    for s in scan.samples_first:
        if len(samples) >= 3:
            break
        if s["AppID"] not in seen:
            samples.append(s)
            seen.add(s["AppID"])
    for i, s in enumerate(samples, 1):
        print(f"  # 게임 {i}  AppID={s['AppID']}")
        for logical in FIELD_CANDIDATES:
            actual = "/".join(c for c in scan.resolved[logical]) or "-"
            print(f"    {LABELS[logical]} ({actual}): {s[logical]}")


# ---------------------------------------------------------------- 보고: 2. 데이터 품질
KIND_LABELS = (
    ("missing", "필드 누락"),
    ("null", "null"),
    ("empty_str", "빈 문자열(\"\")"),
    ("blank_str", "공백만 있는 문자열"),
    ("empty_list", "빈 배열([])"),
    ("empty_dict", "빈 객체({})"),
    ("value", "정상 값"),
)


def report_presence(scan, logical):
    names = ", ".join(f"{n}({c:,})" for n, c in scan.resolved[logical].most_common()) or "찾지 못함"
    kv("실제 필드명", f"{names}  (후보: {', '.join(FIELD_CANDIDATES[logical])})")
    kinds = scan.kinds[logical]
    print("  " + " | ".join(f"{label} {kinds.get(key, 0):,}" for key, label in KIND_LABELS))
    types = ", ".join(f"{t}={c:,}" for t, c in scan.types[logical].most_common()) or "-"
    kv("자료형별 개수", types)


def report_text(scan, logical, limit_hint):
    agg = scan.aggs[logical]
    kv("최대 문자열 길이", f"{agg.max_len:,}자" if agg.max_len >= 0 else "-")
    if agg.max_example is not None:
        kv("최장 값 예시", agg.max_example)
    if limit_hint:
        kv(f"스키마 길이({limit_hint:,}) 초과", f"{agg.over(limit_hint):,}건")
    if logical == "header_image":
        kv("http(s)로 시작하지 않는 값", f"{agg.non_http:,}건")


def report_num(agg, unit_note):
    kv("최솟값 / 최댓값", f"{agg.min} / {agg.max}")
    kv("0 값 / 음수 값", f"{agg.zero:,} / {agg.negative:,}")
    kv("정수가 아닌 값", f"{agg.non_integer:,}")
    kv("소수 3자리 이상 값", f"{agg.over_2dp:,}")
    if agg.non_numeric:
        kv("숫자가 아닌 값", ", ".join(f"{t}={c:,}" for t, c in agg.non_numeric.items()))
    print(f"  ({unit_note})")


def report_names(scan, logical):
    agg = scan.aggs[logical]
    print("  저장 구조:")
    for sig, c in agg.structures.most_common():
        print(f"    {sig:<40}{c:>10,}건  예: {truncate(agg.examples.get(sig), 140)}")
    max_len, example = agg.max_name()
    kv("고유 이름 개수", f"{len(agg.names):,}")
    kv("이름이 있는 레코드 / 레코드당 최대 개수", f"{agg.records_with_items:,} / {agg.max_items}")
    kv("이름 최대 길이", f"{max_len}자  예: {example}")
    top = ", ".join(f"{n}({c:,})" for n, c in agg.names.most_common(10))
    kv("상위 10개", top or "-")


def report_quality(scan):
    h1("2. 데이터 품질 검증 (JSON)")
    ids = scan.ids
    h2("AppID")
    kv("총 검사 건수", f"{ids.total:,}")
    kv("고유 AppID", f"{len(ids.ids):,}")
    kv("누락", f"{ids.missing:,}")
    kv("잘못된 형식(숫자 아님/0 패딩/음수 등)", f"{ids.invalid:,}  예: {ids.invalid_examples}")
    kv("중복", f"{ids.duplicates:,}  예: {ids.duplicate_examples}")
    kv(f"INT UNSIGNED({UINT_MAX:,}) 초과", f"{ids.out_of_range:,}")
    if scan.top_type == "object":
        print("  (JSON 객체의 중복 키는 json.load() 에서는 마지막 값만 남지만, 스트리밍에서는 모두 센다)")

    for logical in FIELD_CANDIDATES:
        h2(f"{LABELS[logical]} [{logical}]")
        report_presence(scan, logical)
        agg = scan.aggs[logical]
        if logical == "name":
            report_text(scan, logical, 0)
        elif logical == "header_image":
            report_text(scan, logical, 0)
        elif logical == "release_date":
            print("  형식(숫자=9, 영문=A) 분포:")
            for shape, c in agg.shapes.most_common(10):
                print(f"    {shape:<20}{c:>10,}건  예: {agg.shape_examples.get(shape, '')}")
            kv("파싱 결과", ", ".join(f"{k}={v:,}" for k, v in agg.kinds.items()) or "-")
            kv("파싱 불가", f"{agg.unparsable:,}  예: {agg.unparsable_examples}")
            if agg.min is not None:
                kv("가장 이른/늦은 날짜", f"{agg.min:%Y-%m-%d} / {agg.max:%Y-%m-%d}")
        elif logical == "price":
            report_num(agg, "가격 단위(통화)는 데이터만으로 판단할 수 없음")
        elif logical == "avg_playtime":
            report_num(agg, "플레이 시간 단위는 데이터만으로 판단할 수 없음(Steam 은 분 단위가 일반적)")
        else:
            report_names(scan, logical)


# ---------------------------------------------------------------- 보고: 3. CSV vs JSON
def report_csv_compare(scan, csv_scan, csv_path):
    h1("3. CSV 와 JSON 비교")
    if csv_path is None:
        print("  CSV 파일이 없어 건너뜁니다.")
        return
    kv("CSV 파일", f"{csv_path.name} ({human_size(csv_path.stat().st_size)})")
    kv("CSV 스캔 소요 시간", f"{csv_scan.elapsed:,.1f}초")
    if csv_scan.error:
        print(f"  [경고] CSV 스캔 중 오류로 중단되었습니다. 부분 결과입니다: {csv_scan.error}")

    h2("레코드 수 / 고유 AppID")
    kv("CSV 데이터 레코드 수(헤더 제외, 따옴표 내 줄바꿈 포함 처리)", f"{csv_scan.records:,}")
    kv("JSON 게임 레코드 수", f"{scan.total:,}")
    kv("차이 (CSV - JSON)", f"{csv_scan.records - scan.total:+,}")
    kv("CSV 고유 AppID / JSON 고유 AppID", f"{len(csv_scan.ids.ids):,} / {len(scan.ids.ids):,}")
    kv("CSV AppID 누락/형식오류/중복", f"{csv_scan.ids.missing:,} / {csv_scan.ids.invalid:,} / {csv_scan.ids.duplicates:,}")
    kv("CSV 빈 줄(레코드 제외)", f"{csv_scan.blank_rows:,}")

    j, c = scan.ids.ids, csv_scan.ids.ids
    only_json, only_csv = j - c, c - j
    h2("AppID 교집합")
    kv("공통 AppID", f"{len(j & c):,}")
    kv("JSON 에만 존재", f"{len(only_json):,}  예: {sorted(only_json)[:EXAMPLE_LIMIT]}")
    kv("CSV 에만 존재", f"{len(only_csv):,}  예: {sorted(only_csv)[:EXAMPLE_LIMIT]}")

    h2("CSV 헤더 / 실제 필드 수 (DiscountDLC count 병합 문제)")
    header = csv_scan.header
    kv("헤더 컬럼 수", len(header))
    merged = [h for h in header if h.replace(" ", "").lower().startswith("discountdlc")]
    kv("병합 의심 헤더", merged or "없음")
    print("  데이터 레코드의 필드 수 분포:")
    for n, cnt in csv_scan.row_lengths.most_common(8):
        diff = n - len(header)
        print(f"    {n}개 필드: {cnt:,}건  (헤더 대비 {diff:+d})")
    if csv_scan.row_lengths:
        dominant = csv_scan.row_lengths.most_common(1)[0][0]
        if dominant != len(header):
            note("충돌", f"대부분의 레코드({dominant}개)가 헤더({len(header)}개)와 달라 컬럼명 매핑이 밀립니다.")
        else:
            note("OK", "대부분의 레코드 필드 수가 헤더와 일치합니다.")

    sample = csv_scan.mismatch_row or csv_scan.first_row
    if sample:
        print("  첫 불일치(없으면 첫) 레코드의 위치별 헤더와 값 (값은 50자까지):")
        for i in range(max(len(header), len(sample))):
            h = header[i] if i < len(header) else "(헤더 없음)"
            v = sample[i] if i < len(sample) else "(값 없음)"
            print(f"    {i:>2}  {h:<26} {v}")
        hi = header.index("Header image") if "Header image" in header else None
        vi = next((i for i, v in enumerate(sample) if "header" in v and v.startswith("http")), None)
        if hi is not None and vi is not None:
            kv("Header image 위치(헤더 -> 실제 값)", f"{hi} -> {vi} (밀림 {vi - hi:+d})")


# ---------------------------------------------------------------- 보고: 4. 스키마 검증
def column_notes_for_names(scan, logical, schema, table, col, default_len):
    agg = scan.aggs[logical]
    limit = col_len(schema, table, col, default_len)
    over = agg.over(limit)
    if over:
        note("충돌", f"{col} VARCHAR({limit}) 초과 고유 값 {len(over):,}개, 예: {[truncate(x, 40) for x in over[:3]]}")
    else:
        max_len, _ = agg.max_name()
        note("OK", f"최대 길이 {max_len}자 <= VARCHAR({limit})")
    collisions = agg.collisions()
    if collisions:
        note("충돌", f"대소문자/공백만 다른 이름 {len(collisions):,}묶음 (UNIQUE 인덱스 충돌 가능), 예: {collisions[:3]}")
    if agg.dup_in_record:
        note("충돌", f"한 게임 안에서 같은 이름이 중복된 레코드 {agg.dup_in_record:,}건 -> 연결 테이블 PK 중복, 예: {agg.dup_examples[:2]}")
    if any(sig.startswith("dict<") for sig in agg.structures):
        note("주의", "dict(이름->값) 구조: 값(예: 태그 투표 수)을 저장할 컬럼이 스키마에 없어 이름만 적재됨")
    if any("dict{" in sig for sig in agg.structures):
        note("주의", "요소가 객체(dict) 입니다. 이름 필드를 추출하는 규칙을 확인하세요.")


def report_schema(scan, schema, sql_files):
    h1("4. 기존 DB 스키마 검증 및 매핑 제안")
    if not sql_files:
        print("  sql/ 폴더에서 .sql 파일을 찾지 못했습니다.")
        return
    kv("참고한 SQL 파일", ", ".join(p.name for p in sql_files))
    kv("파싱된 테이블", ", ".join(f"{t}({len(c)}컬럼)" for t, c in schema.items()) or "없음")

    mapping = [
        ("AppID(객체 키)", "game", "game_id"),
        ("name", "game", "game_name"),
        ("release_date", "game", "release_date"),
        ("price", "game", "price"),
        ("header_image", "game", "header_image"),
        ("average_playtime_forever", "game", "avg_playtime"),
        ("genres (이름 목록)", "genre", "genre_name"),
        ("tags (이름 목록)", "tag", "tag_name"),
        ("categories (이름 목록)", "category", "category_name"),
    ]
    h2("JSON 필드 -> MySQL 컬럼 매핑 제안")
    for src, table, col in mapping:
        print(f"  {src:<28} -> {table}.{col:<15} {fmt_col(col_def(schema, table, col))}")
    print("  genres  -> game_genre(game_id, genre_id), genre 고유 이름 적재 후 연결")
    print("  tags    -> game_tag(game_id, tag_id),     tag 고유 이름 적재 후 연결")
    print("  categories -> game_category(game_id, category_id), category 고유 이름 적재 후 연결")
    print("  user, user_game 테이블은 이 데이터셋에서 채울 수 있는 원천이 없음")

    h2("충돌 가능성 점검")
    ids = scan.ids
    print("  # game.game_id")
    if ids.invalid or ids.missing or ids.duplicates or ids.out_of_range:
        note("충돌", f"누락 {ids.missing:,}, 형식오류 {ids.invalid:,}, 중복 {ids.duplicates:,}, 범위초과 {ids.out_of_range:,}")
    else:
        note("OK", "AppID 가 모두 유효하고 고유하며 INT UNSIGNED 범위 안에 있음")

    print("  # game.game_name")
    name_len = col_len(schema, "game", "game_name", 255)
    over = scan.aggs["name"].over(name_len)
    k = scan.kinds["name"]
    bad = k.get("missing", 0) + k.get("null", 0) + k.get("empty_str", 0) + k.get("blank_str", 0)
    c = col_def(schema, "game", "game_name")
    if c and c["not_null"] and bad:
        note("충돌", f"NOT NULL 컬럼에 누락/null/빈 값 {bad:,}건 (임의 보정하지 않음, 적재 정책 필요)")
    elif bad:
        note("주의", f"누락/null/빈 값 {bad:,}건")
    else:
        note("OK", "이름 누락/null/빈 값 없음")
    if over:
        note("충돌", f"VARCHAR({name_len}) 초과 {over:,}건 (strict 모드에서는 삽입 오류)")
    else:
        note("OK", f"최대 길이 {scan.aggs['name'].max_len}자 <= VARCHAR({name_len})")

    print("  # game.release_date")
    d = scan.aggs["release_date"]
    k = scan.kinds["release_date"]
    empties = k.get("missing", 0) + k.get("null", 0) + k.get("empty_str", 0)
    partial = d.kinds.get("month_only", 0) + d.kinds.get("year_only", 0)
    if d.unparsable:
        note("충돌", f"DATE 로 변환할 수 없는 문자열 {d.unparsable:,}건, 예: {d.unparsable_examples[:3]}")
    if partial:
        note("주의", f"일(day)이 없는 날짜 {partial:,}건 -> DATE 로 바꾸려면 보정 규칙(예: NULL 처리)이 필요")
    if d.below_mysql_min:
        note("충돌", f"MySQL DATE 최소값(1000-01-01) 이전 {d.below_mysql_min:,}건")
    if empties:
        note("주의", f"비어 있는 출시일 {empties:,}건 -> 컬럼이 NULL 허용이므로 ''를 NULL 로 변환해야 함")
    note("주의", "'Mon D, YYYY' 같은 문자열이므로 적재 시 STR_TO_DATE 또는 Python 변환이 필요")

    print("  # game.price")
    p = scan.aggs["price"]
    c = col_def(schema, "game", "price")
    if c and c["length"] and p.max is not None:
        max_int = 10 ** (c["length"] - (c["scale"] or 0))
        if p.max >= max_int:
            note("충돌", f"최댓값 {p.max} 가 DECIMAL({c['length']},{c['scale']}) 범위 초과")
        else:
            note("OK", f"최댓값 {p.max} 는 DECIMAL 범위 안")
    if p.over_2dp:
        note("충돌", f"소수 3자리 이상 값 {p.over_2dp:,}건 (반올림 발생)")
    if p.negative:
        note("주의", f"음수 가격 {p.negative:,}건")
    if p.non_numeric:
        note("충돌", f"숫자가 아닌 값 {dict(p.non_numeric)}")

    print("  # game.header_image")
    h = scan.aggs["header_image"]
    h_len = col_len(schema, "game", "header_image", 2048)
    if h.over(h_len):
        note("충돌", f"VARCHAR({h_len}) 초과 {h.over(h_len):,}건")
    else:
        note("OK", f"최대 길이 {h.max_len}자 <= VARCHAR({h_len})")
    k = scan.kinds["header_image"]
    empties = k.get("missing", 0) + k.get("null", 0) + k.get("empty_str", 0)
    if empties:
        note("주의", f"비어 있는 이미지 URL {empties:,}건 -> ''대신 NULL 로 적재 권장")

    print("  # game.avg_playtime")
    a = scan.aggs["avg_playtime"]
    if a.negative:
        note("충돌", f"UNSIGNED 컬럼에 음수 {a.negative:,}건")
    if a.non_integer:
        note("주의", f"정수가 아닌 값 {a.non_integer:,}건 (INT 변환 시 반올림/절삭)")
    if a.max is not None and a.max > UINT_MAX:
        note("충돌", f"최댓값 {a.max:,.0f} 가 INT UNSIGNED 초과")
    if a.non_numeric:
        note("충돌", f"숫자가 아닌 값 {dict(a.non_numeric)}")
    if not (a.negative or a.non_integer or a.non_numeric or (a.max or 0) > UINT_MAX):
        note("OK", f"범위 {a.min} ~ {a.max}, INT UNSIGNED 와 호환")

    for logical, table, col, default in (
        ("genres", "genre", "genre_name", 100),
        ("tags", "tag", "tag_name", 100),
        ("categories", "category", "category_name", 150),
    ):
        print(f"  # {table}.{col}")
        column_notes_for_names(scan, logical, schema, table, col, default)

    h2("스키마에 매핑되지 않는 JSON 필드")
    mapped = {n for cands in FIELD_CANDIDATES.values() for n in cands}
    mapped |= set(INNER_ID_CANDIDATES)
    unmapped = sorted(f for f in scan.fields if f not in mapped)
    print("  " + (", ".join(unmapped) if unmapped else "없음"))
    print("  (필요 없는 필드이면 무시, 필요하면 스키마 확장을 검토)")

    h1("요약")
    kv("[충돌] 항목 수", conflict_count)
    print("  [충돌]은 적재 전에 보정 정책이나 스키마 변경이 필요한 항목입니다. 이 스크립트는 데이터를 수정하지 않습니다.")


# ---------------------------------------------------------------- 실행
def pick_file(files, suffix, override):
    if override:
        path = Path(override)
        return path if path.is_absolute() else (PROJECT_ROOT / path)
    cands = [p for p in files if p.suffix.lower() == suffix]
    return max(cands, key=lambda p: p.stat().st_size) if cands else None


def guarded(fn, *args):
    try:
        fn(*args)
    except Exception as exc:
        print(f"  [오류] {fn.__name__} 실행 실패: {type(exc).__name__}: {exc}")


def main():
    parser = argparse.ArgumentParser(description="data/raw JSON/CSV 검증 (읽기 전용)")
    parser.add_argument("--json", help="검증할 JSON 파일 (기본: data/raw 의 가장 큰 .json)")
    parser.add_argument("--csv", help="검증할 CSV 파일 (기본: data/raw 의 가장 큰 .csv)")
    parser.add_argument("--limit", type=int, default=0, help="각 파일에서 처리할 최대 레코드 수 (0=전체)")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    files = sorted(p for p in RAW_DIR.iterdir() if p.is_file()) if RAW_DIR.is_dir() else []
    json_path = pick_file(files, ".json", args.json)
    csv_path = pick_file(files, ".csv", args.csv)
    for label, p in (("JSON", json_path), ("CSV", csv_path)):
        if p is not None and not p.is_file():
            sys.exit(f"{label} 파일을 찾을 수 없습니다: {p}")

    started = time.time()
    print("SteamMate 원본 데이터셋 검증 (읽기 전용)")
    print(f"시작: {datetime.now():%Y-%m-%d %H:%M:%S}")
    if args.limit:
        print(f"[주의] --limit {args.limit:,} 적용: 전체가 아닌 앞부분만 검사합니다.")

    report_files(files, json_path, csv_path)

    scan = JsonScan()
    if json_path:
        print("\nJSON 스트리밍 스캔 중... (진행 상황은 stderr 에 표시)", file=sys.stderr)
        scan_json(json_path, scan, args.limit)
    csv_scan = CsvScan()
    if csv_path:
        print("CSV 스캔 중...", file=sys.stderr)
        scan_csv(csv_path, csv_scan, args.limit)
    schema, sql_files = load_schema()

    if json_path:
        guarded(report_basic, scan, json_path)
        guarded(report_quality, scan)
    else:
        h1("1~2. JSON 검증")
        print("  data/raw/ 에 JSON 파일이 없습니다.")
    if json_path:
        guarded(report_csv_compare, scan, csv_scan, csv_path)
        guarded(report_schema, scan, schema, sql_files)
    print(f"\n총 소요 시간: {time.time() - started:,.1f}초")


if __name__ == "__main__":
    main()
