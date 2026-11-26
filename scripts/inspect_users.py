"""SteamMate 사용자 행동 데이터(steam-200k.csv) 품질 및 게임 DB 결합 가능성 분석 스크립트 (읽기 전용).

분석 대상
- data/raw/steam-200k.csv      : 사용자 행동 원본 (헤더/컬럼 수/추가 컬럼을 가정하지 않고 직접 검출)
- data/processed/game.csv      : 전처리 완료 게임 데이터 (game_id, game_name 사용)
- sql/schema_01.sql            : 현재 DB 구조 (텍스트로만 파싱)

생성 파일 (data/reports/)
- user_inspection_report.txt   : 전체 검증 결과
- user_title_match_report.csv  : 원본 제목별 매칭 상태/방법/AppID/후보 수/사용자 수/플레이 시간
- unmatched_game_titles.csv    : 미매칭 제목과 영향도, 검토용 후보(확정 아님)
- ambiguous_game_titles.csv    : 복수 AppID 후보 제목과 후보 목록
- user_coverage_report.csv     : 사용자별 매칭 전후 게임 수와 데이터 보존율

사용 예:
    python scripts/inspect_users.py
    python scripts/inspect_users.py --no-fuzzy            # 3차 후보 탐색(유사 문자열) 생략, 빠른 실행
    python scripts/inspect_users.py --fuzzy-threshold 0.9

표준 라이브러리만 사용한다 (pandas 불필요, Python 3.10+).

제약 (절대 하지 않는 것)
- 원본/전처리 CSV, SQL, ERD, 기존 Python 파일을 수정하지 않는다. 쓰기는 data/reports/ 에만 한다.
- 사용자 데이터를 삭제/필터링/전처리/적재하지 않는다. (분석 계산에서 형식 오류 행을 제외할 뿐이며 원본은 그대로다.)
- MySQL 접속, .env 접근 없음.
- 3차 후보(표기 차이/유사 문자열/에디션 등)는 확정 매칭으로 계산하지 않고 검토용으로만 출력한다.
- 동일 제목에 복수 AppID 가 있으면 ambiguous 로 분류하고 자동 확정하지 않는다.
- 시리즈 번호, 연도, DLC, 에디션 표기를 제거해 동일 게임으로 간주하지 않는다.
- 사용자 ID 를 steam_id 로 간주하지 않는다. 출시일로 행동 시점을 추정하지 않는다.

분석 정의 (검토용 가정, 확정된 전처리 규칙이 아님)
- 보유 게임   : 사용자-게임 제목 조합에 purchase 또는 play 기록이 하나라도 있는 경우 (purchase 기준 수치도 병기).
- 플레이 게임 : play 기록의 값이 0 보다 큰 조합.
- 조합별 플레이 시간 : 동일 (사용자, 제목, play) 가 중복이면 최댓값을 사용 (합산 값은 참고용으로 병기).
- play 값의 단위는 시간(hour)이라고 알려져 있으나 데이터만으로는 확인되지 않는다. 분 변환은 값*60 으로 계산한다.
- 매칭 확정 = 완전 일치 또는 정규화 일치이면서 후보 AppID 가 정확히 1개인 경우만.
"""

import argparse
import csv
import difflib
import io
import math
import re
import statistics
import sys
import time
import unicodedata
from collections import Counter, defaultdict, deque
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = PROJECT_ROOT / "data" / "raw"
PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"
DEFAULT_RAW = RAW_DIR / "steam-200k.csv"
DEFAULT_GAME = PROCESSED_DIR / "game.csv"
DEFAULT_SCHEMA = PROJECT_ROOT / "sql" / "schema_01.sql"
DEFAULT_REPORTS = PROJECT_ROOT / "data" / "reports"

BEHAVIORS = ("purchase", "play")
UID_RE = re.compile(r"^\d+$")
INT_RE = re.compile(r"^[+-]?\d+$")
VALUE_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
UINT_MAX = 4_294_967_295  # INT UNSIGNED
SIXTY = Decimal(60)

PERCENTILES = (1, 5, 10, 25, 50, 75, 90, 95, 99)
ROW_PERCENTILES = PERCENTILES + (99.9,)
REPORT_FILES = (
    "user_inspection_report.txt",
    "user_title_match_report.csv",
    "unmatched_game_titles.csv",
    "ambiguous_game_titles.csv",
    "user_coverage_report.csv",
)
TOP_N = 30
HEAD_N, TAIL_N = 10, 5
EXAMPLES = 10

OWNED_BUCKETS = (
    ("1개", 1, 1),
    ("2~4개", 2, 4),
    ("5~9개", 5, 9),
    ("10~19개", 10, 19),
    ("20~49개", 20, 49),
    ("50개 이상", 50, None),
)
MIN_OWNED, MIN_PLAYED, MIN_HOURS = 5, 3, 10  # 검토용 기준

CANDIDATE_POOL = 200      # 3차 후보 탐색 시 제목당 점수 계산 대상 수
TOKEN_DF_LIMIT = 2000     # 이 이상의 게임에 등장하는 흔한 토큰은 후보 수집에 쓰지 않음
CANDIDATES_PER_TITLE = 5
APOSTROPHES = "'\u2019\u2018`\u00b4"
TM_TABLE = {ord(c): None for c in "\u2122\u00ae\u00a9\u2120"}
ROMAN = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii"}

KEYWORDS = {
    "DLC/확장팩": (
        "dlc", "expansion", "add on", "addon", "season pass", "map pack", "content pack",
        "character pack", "skin pack", "booster pack", "starter pack", "upgrade", "bonus content", "pack",
    ),
    "에디션": (
        "edition", "deluxe", "goty", "game of the year", "complete", "collection", "bundle",
        "remastered", "remaster", "definitive", "ultimate", "gold", "premium", "anniversary",
        "enhanced", "special", "directors cut", "legendary", "hd",
    ),
    "데모/베타": ("demo", "beta", "playtest", "alpha", "trial", "prototype"),
    "사운드트랙/부가자료": (
        "soundtrack", "ost", "original score", "artbook", "art book", "wallpaper", "wallpapers",
        "making of", "digital art", "comic",
    ),
    "소프트웨어/도구": (
        "sdk", "editor", "dedicated server", "server", "benchmark", "software", "tool", "tools",
        "toolkit", "creation kit",
    ),
}


# --------------------------------------------------------------------------- #
# 공통 유틸
# --------------------------------------------------------------------------- #
def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def fmt_int(n):
    return f"{n:,}"


def pct(part, total, digits=2):
    return f"{part / total * 100:.{digits}f}%" if total else "n/a"


def fnum(x, digits=2):
    if x is None:
        return "n/a"
    if isinstance(x, float) and (math.isinf(x) or math.isnan(x)):
        return str(x)
    if float(x).is_integer():
        return f"{int(x):,}"
    return f"{x:,.{digits}f}"


def percentile(sorted_vals, p):
    """선형 보간 백분위 (numpy 기본 방식과 동일)."""
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return float(sorted_vals[int(k)])
    return float(sorted_vals[lo]) * (hi - k) + float(sorted_vals[hi]) * (k - lo)


def describe(values, percentiles=PERCENTILES):
    vals = sorted(float(v) for v in values)
    if not vals:
        return None
    return SimpleNamespace(
        n=len(vals),
        min=vals[0],
        max=vals[-1],
        mean=statistics.fmean(vals),
        median=statistics.median(vals),
        pcts={p: percentile(vals, p) for p in percentiles},
    )


class Report:
    def __init__(self):
        self.lines = []

    def add(self, text=""):
        self.lines.append(text)

    def section(self, title):
        self.lines.extend(["", "=" * 78, title, "=" * 78])

    def sub(self, title):
        self.lines.extend(["", f"--- {title} ---"])

    def stat(self, label, values, percentiles=PERCENTILES, indent="  "):
        d = describe(values, percentiles)
        if d is None:
            self.add(f"{indent}[{label}] 데이터 없음")
            return
        self.add(f"{indent}[{label}] 대상 {fmt_int(d.n)}")
        self.add(
            f"{indent}  평균 {fnum(d.mean)} / 중앙값 {fnum(d.median)} / 최소 {fnum(d.min)} / 최대 {fnum(d.max)}"
        )
        self.add(f"{indent}  백분위: " + ", ".join(f"p{p:g}={fnum(v)}" for p, v in d.pcts.items()))

    def text(self):
        return "\n".join(self.lines) + "\n"


def write_csv(path, header, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


def hours_out(value):
    return round(float(value), 2)


# --------------------------------------------------------------------------- #
# 원본 파일 스캔
# --------------------------------------------------------------------------- #
def detect_encoding(raw):
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig", "UTF-8 BOM 존재"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16", "UTF-16 BOM 존재"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        for enc in ("cp1252", "cp949"):
            try:
                raw.decode(enc)
                return enc, f"UTF-8 디코딩 실패(offset {exc.start}); {enc} 로 디코딩 가능(추정)"
            except UnicodeDecodeError:
                continue
        return "latin-1", "UTF-8/cp1252/cp949 모두 실패; latin-1 로 강제 디코딩"
    return "utf-8", "UTF-8 로 엄격 디코딩 성공"


def map_header(header):
    """헤더 이름으로 컬럼 위치를 추정한다. 실패하면 None."""
    names = [h.strip().casefold() for h in header]

    def find(*keys):
        for i, name in enumerate(names):
            if any(k in name for k in keys):
                return i
        return None

    idx = (find("user"), find("title", "game", "name"), find("behav", "action"), find("value", "hour"))
    if None in idx or len(set(idx)) != 4:
        return None
    return idx


def scan_raw(path):
    s = SimpleNamespace()
    raw = path.read_bytes()
    s.size = len(raw)
    s.encoding, s.encoding_note = detect_encoding(raw)
    text = raw.decode(s.encoding, errors="replace")
    s.nul_chars = text.count("\x00")
    s.replacement_chars = text.count("\ufffd")
    s.non_ascii_chars = sum(1 for ch in text if ord(ch) > 127)
    s.crlf = text.count("\r\n")
    s.lf_only = text.count("\n") - s.crlf
    s.cr_only = text.count("\r") - s.crlf
    s.ends_with_newline = text.endswith("\n")
    s.physical_lines = text.count("\n") + (0 if (not text or text.endswith("\n")) else 1)

    reader = csv.reader(io.StringIO(text, newline=""))
    rows = []
    s.csv_errors = []
    s.blank_lines = 0
    s.multiline_records = 0
    prev_line = 0
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            s.csv_errors.append((reader.line_num, str(exc)))
            prev_line = reader.line_num
            continue
        line_no = reader.line_num
        if not row:
            s.blank_lines += 1
            prev_line = line_no
            continue
        if line_no - prev_line > 1:
            s.multiline_records += 1
        prev_line = line_no
        rows.append((line_no, row))
    del text

    s.parsed_rows = len(rows)
    s.col_counts = Counter(len(r) for _, r in rows)
    s.expected_cols = s.col_counts.most_common(1)[0][0] if rows else 0
    s.max_cols = max(s.col_counts) if rows else 0

    # 헤더 검출: 첫 행의 1번째 값이 숫자가 아니고 3번째 값이 행동 값이 아닐 때만 헤더로 본다.
    s.header = None
    s.header_mapping = None
    s.mapping_note = "헤더 없음: 위치 기반 (0=user, 1=title, 2=behavior, 3=value)"
    start = 0
    if rows:
        first = rows[0][1]
        if not UID_RE.match(first[0]) and (len(first) < 3 or first[2] not in BEHAVIORS):
            s.header = first
            start = 1
    cols = (0, 1, 2, 3)
    if s.header is not None:
        mapped = map_header(s.header)
        if mapped:
            cols = mapped
            s.mapping_note = f"헤더 이름 기반 매핑 {mapped}"
        else:
            s.mapping_note = "헤더 발견했으나 이름으로 역할을 특정하지 못해 위치 기반(0~3) 사용 - 확인 필요"
    s.cols = cols
    iu, it, ib, iv = cols

    data_rows = rows[start:]
    s.record_count = len(data_rows)
    s.head = data_rows[:HEAD_N]
    s.tail = list(deque(data_rows, maxlen=TAIL_N))

    profiles = [
        SimpleNamespace(n=0, empty=0, int_like=0, decimal_like=0, text=0, values=Counter())
        for _ in range(s.max_cols)
    ]
    s.problems = Counter()
    s.problem_examples = defaultdict(list)
    s.behavior_counter = Counter()
    s.title_ws_issue = 0
    s.records = []
    s.full_row_counter = Counter()

    def flag(kind, line_no, row):
        s.problems[kind] += 1
        if len(s.problem_examples[kind]) < EXAMPLES:
            s.problem_examples[kind].append((line_no, row))

    for line_no, row in data_rows:
        s.full_row_counter["\x1f".join(row)] += 1
        for ci, cell in enumerate(row):
            p = profiles[ci]
            p.n += 1
            p.values[cell] += 1
            stripped = cell.strip()
            if not stripped:
                p.empty += 1
            elif INT_RE.match(stripped):
                p.int_like += 1
            elif VALUE_RE.match(stripped):
                p.decimal_like += 1
            else:
                p.text += 1

        if len(row) < 4:
            flag("컬럼 수 부족(<4)", line_no, row)
            continue
        bad = False
        if len(row) != s.expected_cols:
            flag(f"컬럼 수 불일치(최빈값 {s.expected_cols}개와 다름)", line_no, row)
            bad = True
        uid_s, title, beh, val_s = row[iu], row[it], row[ib], row[iv]
        s.behavior_counter[beh] += 1
        if not UID_RE.match(uid_s):
            flag("사용자 ID 가 0 이상의 정수 형식이 아님", line_no, row)
            bad = True
        if not title.strip():
            flag("게임 제목 비어 있음", line_no, row)
            bad = True
        elif title != title.strip() or "  " in title:
            s.title_ws_issue += 1
        if beh not in BEHAVIORS:
            flag("행동 값이 purchase/play 가 아님", line_no, row)
            bad = True
        value = None
        if not VALUE_RE.match(val_s):
            flag("Value 가 숫자 형식이 아님", line_no, row)
            bad = True
        else:
            try:
                value = Decimal(val_s)
            except InvalidOperation:
                flag("Value 가 숫자 형식이 아님", line_no, row)
                bad = True
            else:
                if value < 0:
                    flag("Value 가 음수", line_no, row)
                    bad = True
        if not bad:
            s.records.append((int(uid_s), title, beh, value))

    s.profiles = profiles
    s.invalid_rows = s.record_count - len(s.records)
    return s


# --------------------------------------------------------------------------- #
# 스키마 / 게임 데이터 로딩
# --------------------------------------------------------------------------- #
def parse_schema(path):
    """CREATE TABLE 블록에서 컬럼 정의와 PK 를 텍스트로 추출한다."""
    text = path.read_text(encoding="utf-8", errors="replace")
    tables = {}
    for m in re.finditer(r"CREATE TABLE IF NOT EXISTS\s+`[^`]+`\.`(\w+)`\s*\((.*?)\)\s*ENGINE", text, re.S):
        name, body = m.group(1), m.group(2)
        cols = {}
        for line in body.splitlines():
            cm = re.match(r"^\s*`(\w+)`\s+(.+?),?\s*$", line)
            if cm:
                cols[cm.group(1)] = cm.group(2)
        pk = re.search(r"PRIMARY KEY\s*\(([^)]*)\)", body)
        tables[name] = SimpleNamespace(
            cols=cols, pk=[c.strip(" `") for c in pk.group(1).split(",")] if pk else []
        )
    return tables


def load_games(path):
    g = SimpleNamespace()
    g.rows = []  # (game_id, game_name)
    g.meta = {}  # game_id -> (name, release_date, price)
    g.bad_id = 0
    g.empty_name = 0
    g.dup_id = 0
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        g.columns = reader.fieldnames or []
        if "game_id" not in g.columns or "game_name" not in g.columns:
            raise ValueError(f"game.csv 에 game_id/game_name 컬럼이 없습니다: {g.columns}")
        for row in reader:
            gid_s = (row.get("game_id") or "").strip()
            name = row.get("game_name") or ""
            if not UID_RE.match(gid_s):
                g.bad_id += 1
                continue
            if not name.strip():
                g.empty_name += 1
                continue
            gid = int(gid_s)
            if gid in g.meta:
                g.dup_id += 1
                continue
            g.rows.append((gid, name))
            g.meta[gid] = (name, row.get("release_date") or "", row.get("price") or "")
    return g


# --------------------------------------------------------------------------- #
# 제목 정규화 / 매칭
# --------------------------------------------------------------------------- #
def normalize_title(s):
    """2차 매칭용: NFKC + 대소문자 통일 + 앞뒤 공백 제거 + 연속 공백 통일."""
    return " ".join(unicodedata.normalize("NFKC", s).casefold().split())


def loose_text(s):
    """3차 후보 탐색 전용: 상표 기호/구두점을 제거해 표기 차이를 흡수한다. 숫자/연도/에디션 표기는 유지한다."""
    s = unicodedata.normalize("NFKC", s.translate(TM_TABLE)).casefold().replace("&", " and ")
    out = [ch if ch.isalnum() else " " for ch in s if ch not in APOSTROPHES]
    return " ".join("".join(out).split())


def keyword_flags(text):
    padded = f" {loose_text(text)} "
    return [cat for cat, words in KEYWORDS.items() if any(f" {w} " in padded for w in words)]


class Match:
    __slots__ = ("status", "method", "ids")

    def __init__(self, status, method, ids):
        self.status, self.method, self.ids = status, method, ids

    @property
    def confirmed(self):
        return self.status in ("exact", "normalized")

    @property
    def game_id(self):
        return self.ids[0] if self.confirmed else None


def build_indexes(games):
    exact = defaultdict(set)
    norm = defaultdict(set)
    for gid, name in games.rows:
        exact[name].add(gid)
        norm[normalize_title(name)].add(gid)
    return (
        {k: tuple(sorted(v)) for k, v in exact.items()},
        {k: tuple(sorted(v)) for k, v in norm.items()},
    )


def match_titles(titles, exact_index, norm_index):
    result = {}
    for t in titles:
        ids = exact_index.get(t)
        if ids:
            result[t] = Match("exact", "exact", ids) if len(ids) == 1 else Match("ambiguous", "exact_multi_appid", ids)
            continue
        ids = norm_index.get(normalize_title(t))
        if ids:
            result[t] = (
                Match("normalized", "nfkc_casefold_space", ids)
                if len(ids) == 1
                else Match("ambiguous", "normalized_multi_appid", ids)
            )
        else:
            result[t] = Match("unmatched", "none", ())
    return result


def find_candidates(unmatched_titles, games, threshold, fuzzy=True):
    """미매칭 제목에 대한 3차 후보 (검토용, 확정 아님). title -> [(gid, name, score, reasons, flags)]."""
    loose_games = [loose_text(name) for _, name in games.rows]
    compact_index = defaultdict(list)
    for idx, lk in enumerate(loose_games):
        compact_index[lk.replace(" ", "")].append(idx)

    title_info = {}
    needed = set()
    for t in unmatched_titles:
        lk = loose_text(t)
        title_info[t] = (lk, lk.split())
        needed.update(lk.split())

    postings = defaultdict(list)
    if fuzzy:
        for idx, lk in enumerate(loose_games):
            for tok in set(lk.split()):
                if tok in needed:
                    postings[tok].append(idx)

    def numbers(tokens):
        return {t for t in tokens if t.isdigit() or t in ROMAN}

    results = {}
    sm = difflib.SequenceMatcher(None, autojunk=False)
    for n, t in enumerate(unmatched_titles, 1):
        if n % 500 == 0:
            log(f"  3차 후보 탐색 {n}/{len(unmatched_titles)}")
        lk, toks = title_info[t]
        if not lk:
            results[t] = []
            continue
        ck = lk.replace(" ", "")
        found = {}  # idx -> [priority, score, reasons]

        for idx in compact_index.get(ck, ()):
            found[idx] = [0, 1.0, {"표기차이(구두점/기호/띄어쓰기)"}]

        if fuzzy:
            overlap = Counter()
            for tok in set(toks):
                plist = postings.get(tok, ())
                if 0 < len(plist) <= TOKEN_DF_LIMIT:
                    for idx in plist:
                        overlap[idx] += 1
            sm.set_seq2(lk)
            tnums = numbers(toks)
            for idx, _ in overlap.most_common(CANDIDATE_POOL):
                if idx in found:
                    continue
                cl = loose_games[idx]
                sm.set_seq1(cl)
                reasons = set()
                priority = 3
                short, long_ = (lk, cl) if len(lk) <= len(cl) else (cl, lk)
                if len(short) >= 4 and f" {short} " in f" {long_} ":
                    reasons.add("제목 확장/부분 포함(에디션·DLC·부가물·명칭 확장 가능)")
                    priority = 1
                    score = sm.ratio()
                else:
                    if sm.real_quick_ratio() < threshold or sm.quick_ratio() < threshold:
                        continue
                    score = sm.ratio()
                    if score < threshold:
                        continue
                    reasons.add("유사 문자열(명칭 변경/오탈자 가능)")
                    priority = 2
                if numbers(cl.split()) != tnums:
                    reasons.add("숫자/로마숫자 불일치(다른 작품 가능성)")
                found[idx] = [priority, score, reasons]

        ranked = sorted(found.items(), key=lambda kv: (kv[1][0], -kv[1][1], games.rows[kv[0]][0]))
        out = []
        for idx, (_, score, reasons) in ranked[:CANDIDATES_PER_TITLE]:
            gid, name = games.rows[idx]
            out.append((gid, name, score, sorted(reasons), keyword_flags(name)))
        results[t] = out
    return results


def candidate_text(cands):
    return " ; ".join(
        f"{gid}|{name}|{score:.3f}|{'/'.join(reasons)}" + (f"|후보키워드:{','.join(flags)}" if flags else "")
        for gid, name, score, reasons, flags in cands
    )


def suspected_cause(cands, flags):
    parts = []
    reasons = {r for c in cands for r in c[3]}
    if any(r.startswith("표기차이") for r in reasons):
        parts.append("표기 차이(구두점/기호) 후보 존재")
    if any(r.startswith("제목 확장") for r in reasons):
        parts.append("에디션/부가콘텐츠/명칭 확장 후보 존재")
    if any(r.startswith("유사 문자열") for r in reasons):
        parts.append("유사 문자열 후보 존재(명칭 변경/오탈자 가능성)")
    if flags:
        parts.append("제목 키워드: " + ",".join(flags))
    if not parts:
        parts.append("후보 없음: 게임 DB 누락/제외/명칭 변경/비게임 가능성 (원인 미확정)")
    return "추정: " + "; ".join(parts)


# --------------------------------------------------------------------------- #
# 집계 구조
# --------------------------------------------------------------------------- #
class Combo:
    __slots__ = ("p", "l", "pmax", "psum")

    def __init__(self):
        self.p = 0
        self.l = 0
        self.pmax = None
        self.psum = Decimal(0)

    @property
    def rows(self):
        return self.p + self.l

    @property
    def hours(self):
        return self.pmax if self.pmax is not None else Decimal(0)

    @property
    def played(self):
        return self.pmax is not None and self.pmax > 0


def build_aggregates(records):
    key_values = defaultdict(list)
    for uid, title, beh, value in records:
        key_values[(uid, title, beh)].append(value)
    combos = {}
    for (uid, title, beh), vals in key_values.items():
        c = combos.get((uid, title))
        if c is None:
            c = combos[(uid, title)] = Combo()
        if beh == "purchase":
            c.p += len(vals)
        else:
            c.l += len(vals)
            m = max(vals)
            c.pmax = m if c.pmax is None else max(c.pmax, m)
            c.psum += sum(vals, Decimal(0))
    return key_values, combos


def meets_conditions(owned, played, hours):
    return owned >= MIN_OWNED and played >= MIN_PLAYED and hours >= MIN_HOURS


# --------------------------------------------------------------------------- #
# 리포트 섹션
# --------------------------------------------------------------------------- #
def section_inputs(rep, args, schema, games, raw_scan):
    rep.section("1. 분석 대상 및 현재 DB 구조")
    rep.add(f"실행 시각       : {time.strftime('%Y-%m-%d %H:%M:%S')}")
    rep.add(f"원본 사용자 파일 : {args.raw}")
    rep.add(f"게임 데이터      : {args.game}")
    rep.add(f"스키마 파일      : {args.schema}")
    rep.add("")
    rep.add(f"game.csv 컬럼    : {', '.join(games.columns)}")
    rep.add(
        f"game.csv 유효 행 : {fmt_int(len(games.rows))} (game_id 형식 오류 {games.bad_id}, "
        f"이름 비어 있음 {games.empty_name}, 중복 game_id {games.dup_id})"
    )
    rep.sub("schema 의 user / user_game / game 테이블")
    for tname in ("game", "user", "user_game"):
        t = schema.get(tname)
        if not t:
            rep.add(f"  {tname}: 스키마에서 찾지 못함")
            continue
        rep.add(f"  {tname} (PK: {', '.join(t.pk) or '없음'})")
        for col, definition in t.cols.items():
            rep.add(f"    {col:<18} {definition}")
    rep.add("")
    rep.add("확인된 사실(스키마 기준):")
    rep.add("  - user.user_id 는 AUTO_INCREMENT 이며 원본 데이터셋의 사용자 ID 를 보존하는 전용 컬럼이 없다.")
    rep.add("  - user.nickname 은 NOT NULL 이지만 원본에는 닉네임이 없다.")
    rep.add("  - user.steam_id 는 VARCHAR(20) NULL 이다. 원본 사용자 ID 가 실제 Steam 계정 ID 인지는 확인되지 않았으므로")
    rep.add("    steam_id 로 간주하지 않는다.")
    rep.add("  - user_game PK 는 (user_id, game_id) 이므로 사용자-게임 조합당 1행만 허용하고, playtime_minutes 는 NOT NULL INT UNSIGNED 이다.")
    rep.add("  (스키마 변경/적재 방식은 이 스크립트의 범위 밖이며 결정하지 않는다.)")


def section_structure(rep, s):
    rep.section("2. 원본 데이터 구조 검증")
    rep.add(f"파일 크기          : {fmt_int(s.size)} bytes ({s.size / 1024 / 1024:.2f} MiB)")
    rep.add(f"인코딩             : {s.encoding} ({s.encoding_note})")
    rep.add(f"NUL 문자 / U+FFFD  : {s.nul_chars} / {s.replacement_chars}")
    rep.add(f"비ASCII 문자 수    : {fmt_int(s.non_ascii_chars)}")
    rep.add(f"줄바꿈             : CRLF {fmt_int(s.crlf)}, LF {fmt_int(s.lf_only)}, CR {fmt_int(s.cr_only)}; 마지막 줄 개행 {'있음' if s.ends_with_newline else '없음'}")
    rep.add(f"물리적 줄 수       : {fmt_int(s.physical_lines)} (빈 줄 {s.blank_lines}, 여러 줄에 걸친 레코드 {s.multiline_records}, CSV 파싱 오류 {len(s.csv_errors)})")
    for line_no, msg in s.csv_errors[:EXAMPLES]:
        rep.add(f"  CSV 오류 line {line_no}: {msg}")
    rep.add("")
    rep.add(f"컬럼 수 분포       : " + ", ".join(f"{k}개={fmt_int(v)}행" for k, v in sorted(s.col_counts.items())))
    rep.add(f"최빈 컬럼 수       : {s.expected_cols} (알려진 4컬럼과 {'일치' if s.expected_cols == 4 else '다름 - 추가 컬럼 존재'})")
    if s.header is None:
        rep.add("헤더 존재 여부   : 없음 (첫 행이 사용자 ID 정수 + 행동 값 구조의 데이터 행) -> 첫 행부터 모두 데이터로 처리")
    else:
        rep.add(f"헤더 존재 여부   : 있음 -> {s.header}")
    rep.add(f"컬럼 매핑          : {s.mapping_note}")
    rep.add(f"전체 레코드 수     : {fmt_int(s.record_count)} (헤더 제외)")
    rep.add(f"분석 가능 레코드   : {fmt_int(len(s.records))} / 형식 오류로 분석 계산에서 제외 {fmt_int(s.invalid_rows)} (원본 파일은 변경하지 않음)")

    rep.sub(f"처음 {HEAD_N}개 레코드")
    for line_no, row in s.head:
        rep.add(f"  line {line_no}: {row}")
    rep.sub(f"마지막 {TAIL_N}개 레코드")
    for line_no, row in s.tail:
        rep.add(f"  line {line_no}: {row}")

    rep.sub("컬럼별 프로파일 (공백만 있는 값은 결측으로 계산)")
    roles = {s.cols[0]: "사용자 ID", s.cols[1]: "게임 제목", s.cols[2]: "행동", s.cols[3]: "값(Value)"}
    for ci, p in enumerate(s.profiles):
        role = roles.get(ci, "추가 컬럼(의미 미확인 - 데이터만으로 확정 불가)")
        rep.add(f"  컬럼 {ci} [{role}]")
        rep.add(
            f"    값 보유 행 {fmt_int(p.n)}, 결측 {fmt_int(p.empty)}, 정수형 {fmt_int(p.int_like)}, "
            f"소수형 {fmt_int(p.decimal_like)}, 문자열 {fmt_int(p.text)}, 고유 값 {fmt_int(len(p.values))}"
        )
        if len(p.values) <= 20 or ci not in roles:
            top = p.values.most_common(10)
            rep.add("    값 분포(상위 10): " + ", ".join(f"{k!r}={fmt_int(v)}" for k, v in top))
    if s.max_cols > 4:
        rep.add("  * 4번째 이후 컬럼이 존재한다. 위 분포로 의미를 단정할 수 없으며 분석에서는 사용하지 않는다.")
    rep.add(f"  * 제목 앞뒤 공백/연속 공백이 있는 레코드: {fmt_int(s.title_ws_issue)}")

    rep.sub("잘못된 형식의 레코드")
    if not s.problems:
        rep.add("  없음")
    for kind, cnt in s.problems.most_common():
        rep.add(f"  {kind}: {fmt_int(cnt)}행")
        for line_no, row in s.problem_examples[kind][:5]:
            rep.add(f"      line {line_no}: {row}")
    rep.add(f"  행동 값 분포: " + ", ".join(f"{k!r}={fmt_int(v)}" for k, v in s.behavior_counter.most_common()))


def section_behavior(rep, s, key_values, combos, schema):
    rep.section("3. 사용자 행동 데이터 검증")
    records = s.records
    total = len(records)
    users = {r[0] for r in records}
    titles = {r[1] for r in records}
    rep.add(f"분석 가능 레코드      : {fmt_int(total)}")
    rep.add(f"고유 사용자 ID 수     : {fmt_int(len(users))}")
    uid_max_type = UINT_MAX
    user_tbl = schema.get("user")
    if user_tbl and "user_id" in user_tbl.cols and not re.match(r"^\s*INT\s+UNSIGNED", user_tbl.cols["user_id"], re.I):
        rep.add(f"  ! 스키마 user_id 타입이 INT UNSIGNED 가 아님: {user_tbl.cols['user_id']} (INT UNSIGNED 기준으로 검사)")
    if users:
        lo, hi = min(users), max(users)
        rep.add(f"사용자 ID 최솟값/최댓값: {lo} / {hi}")
        rep.add(f"INT UNSIGNED(0~{UINT_MAX:,}) 범위: {'모두 충족' if lo >= 0 and hi <= uid_max_type else '범위 초과 존재'}")
        rep.add("  (사용자 ID 는 실제 Steam 계정 ID 로 검증되지 않았으므로 steam_id 로 간주하지 않는다.)")
    rep.add(f"고유 게임 제목 수     : {fmt_int(len(titles))} (원본 문자열 기준, 정규화 전)")
    rep.add(f"제목 최대 길이        : {max((len(t) for t in titles), default=0)}자 (스키마 game_name VARCHAR(500))")

    rep.sub("행동별 레코드")
    by_beh = Counter(r[2] for r in records)
    for b in BEHAVIORS:
        rep.add(f"  {b:<9}: {fmt_int(by_beh[b])} ({pct(by_beh[b], total)})")

    purchase_vals = [r[3] for r in records if r[2] == "purchase"]
    not_one = Counter(v for v in purchase_vals if v != 1)
    rep.add(f"  purchase Value 가 모두 1: {'예' if not not_one else '아니오'} (1 이 아닌 행 {fmt_int(sum(not_one.values()))})")
    for v, cnt in not_one.most_common(5):
        rep.add(f"      Value={v}: {fmt_int(cnt)}행")
    play_vals = [r[3] for r in records if r[2] == "play"]
    zero_play = sum(1 for v in play_vals if v == 0)
    rep.add(
        f"  Value 형식 위반(전체 행동 기준, 분석 제외): 숫자 아님 {fmt_int(s.problems.get('Value 가 숫자 형식이 아님', 0))}, "
        f"음수 {fmt_int(s.problems.get('Value 가 음수', 0))}"
    )
    rep.add(f"  play Value == 0 인 행   : {fmt_int(zero_play)} ({pct(zero_play, len(play_vals))})")

    rep.sub("play 값(플레이 시간, 원본 단위 추정=hour) 분포 - 행 기준")
    rep.stat("play Value", play_vals, ROW_PERCENTILES)
    if play_vals:
        rep.add(f"  * 최댓값 {fnum(float(max(play_vals)))} 시간 = 약 {fnum(float(max(play_vals)) / 24)} 일 (비현실적 값 여부는 별도 확인 필요)")

    rep.sub("분 단위 변환 (값 x 60, 반올림은 ROUND_HALF_UP 가정)")
    exact_cnt = rounding = zero_after = overflow = 0
    max_diff = Decimal(0)
    for v in play_vals:
        m = v * SIXTY
        if m == m.to_integral_value():
            exact_cnt += 1
        else:
            rounding += 1
        try:
            q = m.quantize(Decimal(1), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            overflow += 1
            continue
        max_diff = max(max_diff, abs(q - m))
        if q == 0 and v > 0:
            zero_after += 1
        if q > UINT_MAX:
            overflow += 1
    rep.add(f"  정수 분으로 정확히 표현 : {fmt_int(exact_cnt)} ({pct(exact_cnt, len(play_vals))})")
    rep.add(f"  반올림 필요             : {fmt_int(rounding)} ({pct(rounding, len(play_vals))}), 최대 반올림 오차 {max_diff} 분")
    rep.add(f"  반올림 후 0분이 되는 양수 값: {fmt_int(zero_after)}")
    rep.add(f"  INT UNSIGNED 초과       : {fmt_int(overflow)}")

    rep.sub("중복")
    dup_rows = {k: v for k, v in s.full_row_counter.items() if v > 1}
    rep.add(f"  전체 행 중복(모든 컬럼 동일): 중복 그룹 {fmt_int(len(dup_rows))}, 초과 행 {fmt_int(sum(v - 1 for v in dup_rows.values()))}")
    for beh in BEHAVIORS:
        groups = extra = mismatch = 0
        for (uid, title, b), vals in key_values.items():
            if b != beh or len(vals) < 2:
                continue
            groups += 1
            extra += len(vals) - 1
            if len(set(vals)) > 1:
                mismatch += 1
        rep.add(f"  동일 (사용자,게임,{beh}) 중복: 그룹 {fmt_int(groups)}, 초과 행 {fmt_int(extra)}, 값 불일치 그룹 {fmt_int(mismatch)}")
    rep.add("  * 중복 play 의 값이 다를 때 이 스크립트는 최댓값을 검토용으로 사용한다 (원인/올바른 선택은 미확인).")
    all_max = sum((c.hours for c in combos.values()), Decimal(0))
    all_sum = sum((c.psum for c in combos.values()), Decimal(0))
    rep.add(f"  전체 플레이 시간: 최댓값 정책 {fnum(float(all_max))} h / 합산 정책 {fnum(float(all_sum))} h (차이 {fnum(float(all_sum - all_max))} h)")

    rep.sub("사용자-게임(원본 제목) 조합 유형")
    p_only = sum(1 for c in combos.values() if c.p and not c.l)
    l_only = sum(1 for c in combos.values() if c.l and not c.p)
    both = sum(1 for c in combos.values() if c.p and c.l)
    n = len(combos)
    rep.add(f"  고유 조합 수           : {fmt_int(n)}")
    rep.add(f"  purchase 만 존재        : {fmt_int(p_only)} ({pct(p_only, n)})")
    rep.add(f"  play 만 존재            : {fmt_int(l_only)} ({pct(l_only, n)})")
    rep.add(f"  purchase + play 모두    : {fmt_int(both)} ({pct(both, n)})")


def user_aggregates(combos):
    users = defaultdict(lambda: [0, 0, 0, Decimal(0)])  # owned_any, owned_purchase, played, hours
    for (uid, _), c in combos.items():
        u = users[uid]
        u[0] += 1
        if c.p:
            u[1] += 1
        if c.played:
            u[2] += 1
        u[3] += c.hours
    return users


def bucket_table(rep, values, label):
    total = len(values)
    rep.add(f"  {label} 구간별 사용자 수")
    for name, lo, hi in OWNED_BUCKETS:
        cnt = sum(1 for v in values if v >= lo and (hi is None or v <= hi))
        rep.add(f"    {name:<10}: {fmt_int(cnt):>9} ({pct(cnt, total)})")


def section_users(rep, ua):
    rep.section("4. 사용자별 데이터 충분성 분석 (검토용 기준, 확정 필터 아님)")
    owned = [u[0] for u in ua.values()]
    owned_p = [u[1] for u in ua.values()]
    played = [u[2] for u in ua.values()]
    hours = [float(u[3]) for u in ua.values()]
    rep.add(f"대상 사용자: {fmt_int(len(ua))}")
    rep.stat("사용자별 고유 보유 게임 수 (purchase 또는 play)", owned)
    rep.stat("사용자별 고유 보유 게임 수 (purchase 기록 기준, 참고)", owned_p)
    rep.stat("사용자별 실제 플레이 게임 수 (play Value>0)", played)
    rep.stat("사용자별 총 플레이 시간(h)", hours)
    rep.sub("보유 게임 수 구간")
    bucket_table(rep, owned, "보유 게임")
    rep.sub("검토용 조건 충족 사용자")
    total = len(ua)
    c1 = sum(1 for v in owned if v >= MIN_OWNED)
    c1p = sum(1 for v in owned_p if v >= MIN_OWNED)
    c2 = sum(1 for v in played if v >= MIN_PLAYED)
    c3 = sum(1 for v in hours if v >= MIN_HOURS)
    c_all = sum(1 for u in ua.values() if meets_conditions(u[0], u[2], u[3]))
    rep.add(f"  보유 게임 {MIN_OWNED}개 이상       : {fmt_int(c1)} ({pct(c1, total)})  [purchase 기준 {fmt_int(c1p)} ({pct(c1p, total)})]")
    rep.add(f"  플레이 게임 {MIN_PLAYED}개 이상      : {fmt_int(c2)} ({pct(c2, total)})")
    rep.add(f"  총 플레이 {MIN_HOURS}시간 이상      : {fmt_int(c3)} ({pct(c3, total)})")
    rep.add(f"  세 조건 모두 충족          : {fmt_int(c_all)} ({pct(c_all, total)})")


def section_matching(rep, games, matches, title_stats, exact_index, norm_index, totals):
    rep.section("5. 기존 게임 데이터와 제목 매칭 분석")
    dup_exact = sum(1 for v in exact_index.values() if len(v) > 1)
    dup_norm = sum(1 for v in norm_index.values() if len(v) > 1)
    rep.add(f"game.csv 고유 이름 수(원본 문자열): {fmt_int(len(exact_index))} / 복수 AppID 를 가진 이름 {fmt_int(dup_exact)}")
    rep.add(f"game.csv 정규화 키 수           : {fmt_int(len(norm_index))} / 복수 AppID 를 가진 키 {fmt_int(dup_norm)}")
    rep.add("매칭 규칙: 1차 원본 완전 일치 -> 2차(1차 미매칭만) NFKC+대소문자+공백 정규화 -> 후보가 1개일 때만 확정, 2개 이상이면 ambiguous.")
    rep.add("3차(표기 차이/에디션/유사 문자열)는 검토용 후보이며 확정 매칭 수치에 포함하지 않는다.")
    rep.add("시리즈 번호/연도/DLC/에디션 표기는 제거하지 않는다 (숫자 불일치 후보는 별도 표시).")

    rep.section("6. 매칭 성과 분석")
    status_titles = Counter(m.status for m in matches.values())
    agg = {st: [0, 0, 0, Decimal(0)] for st in ("exact", "normalized", "ambiguous", "unmatched")}
    for t, ts in title_stats.items():
        a = agg[matches[t].status]
        a[0] += 1
        a[1] += ts.rows
        a[2] += ts.users
        a[3] += ts.hours
    nt = len(matches)
    rows_total = sum(a[1] for a in agg.values())
    combos_total = sum(a[2] for a in agg.values())
    hours_total = sum((a[3] for a in agg.values()), Decimal(0))
    names = {"exact": "완전 일치", "normalized": "정규화 추가 일치", "ambiguous": "복수 후보(ambiguous)", "unmatched": "미매칭"}
    rep.add(f"전체 고유 게임 제목 수: {fmt_int(nt)}")
    rep.add(f"{'구분':<20}{'제목 수':>10}{'비율':>9}{'행동 레코드':>14}{'비율':>9}{'사용자-게임 조합':>16}{'비율':>9}{'플레이 시간(h)':>17}{'비율':>9}")
    for st, label in names.items():
        a = agg[st]
        rep.add(
            f"{label:<20}{fmt_int(a[0]):>10}{pct(a[0], nt):>9}{fmt_int(a[1]):>14}{pct(a[1], rows_total):>9}"
            f"{fmt_int(a[2]):>16}{pct(a[2], combos_total):>9}{fnum(float(a[3])):>17}{pct(float(a[3]), float(hours_total)):>9}"
        )
    conf = [agg["exact"], agg["normalized"]]
    kept_titles = sum(a[0] for a in conf)
    kept_rows = sum(a[1] for a in conf)
    kept_combos = sum(a[2] for a in conf)
    kept_hours = sum((a[3] for a in conf), Decimal(0))
    rep.sub("확정 매칭(완전+정규화) 기준 보존율")
    rep.add(f"  제목                 : {fmt_int(kept_titles)} / {fmt_int(nt)} ({pct(kept_titles, nt)})")
    rep.add(f"  원본 행동 레코드     : {fmt_int(kept_rows)} / {fmt_int(rows_total)} ({pct(kept_rows, rows_total)})")
    rep.add(f"  고유 사용자-게임 조합: {fmt_int(kept_combos)} / {fmt_int(combos_total)} ({pct(kept_combos, combos_total)})")
    rep.add(f"  전체 플레이 시간     : {fnum(float(kept_hours))} / {fnum(float(hours_total))} h ({pct(float(kept_hours), float(hours_total))})")
    rep.add(f"  서로 다른 원본 제목이 같은 game_id 로 매핑된 경우: game_id {fmt_int(totals.shared_gid_games)}개 / 원본 제목 {fmt_int(totals.shared_gid_titles)}개")
    return agg, hours_total


def section_user_effect(rep, cov, ua):
    users = list(cov.items())
    n = len(users)
    rep.add("")
    rep.sub("사용자 영향 (확정 매칭 기준)")
    after_users = sum(1 for _, u in users if u.owned_matched > 0)
    rep.add(f"  고유 사용자 수: 매칭 전 {fmt_int(n)} -> 후 {fmt_int(after_users)} (확정 매칭 기록이 1개 이상인 사용자) / 소실 {fmt_int(n - after_users)}")
    rep.add(f"  보유 게임이 모두 누락되는 사용자: {fmt_int(n - after_users)} ({pct(n - after_users, n)})")
    rep.add("  * '후' 게임 수는 매칭된 game_id 기준 고유 수이며, ambiguous/미매칭 제목은 제외한다.")
    rep.stat("보유 게임 수 - 매칭 전", [u.owned_before for _, u in users])
    rep.stat("보유 게임 수 - 매칭 후", [len(u.games) for _, u in users])
    rep.stat("플레이 게임 수 - 매칭 전", [u.played_before for _, u in users])
    rep.stat("플레이 게임 수 - 매칭 후", [len(u.played_games) for _, u in users])
    rep.stat("총 플레이 시간(h) - 매칭 전", [float(u.hours_before) for _, u in users])
    rep.stat("총 플레이 시간(h) - 매칭 후", [float(u.hours_after) for _, u in users])
    rep.sub("검토용 조건 충족 사용자 (매칭 전 -> 후)")
    b = {
        "owned": sum(1 for _, u in users if u.owned_before >= MIN_OWNED),
        "played": sum(1 for _, u in users if u.played_before >= MIN_PLAYED),
        "hours": sum(1 for _, u in users if u.hours_before >= MIN_HOURS),
        "all": sum(1 for _, u in users if u.before_ok),
    }
    a = {
        "owned": sum(1 for _, u in users if len(u.games) >= MIN_OWNED),
        "played": sum(1 for _, u in users if len(u.played_games) >= MIN_PLAYED),
        "hours": sum(1 for _, u in users if u.hours_after >= MIN_HOURS),
        "all": sum(1 for _, u in users if u.after_ok),
    }
    for key, label in (("owned", f"보유 게임 {MIN_OWNED}개 이상"), ("played", f"플레이 게임 {MIN_PLAYED}개 이상"),
                       ("hours", f"총 플레이 {MIN_HOURS}시간 이상"), ("all", "세 조건 모두 충족")):
        rep.add(f"  {label:<22}: {fmt_int(b[key]):>9} ({pct(b[key], n)}) -> {fmt_int(a[key]):>9} ({pct(a[key], n)})")
    rep.sub("사용자별 데이터 보존율 분포 (확정 매칭 기준)")
    ratios = [u.owned_matched / u.owned_before for _, u in users]
    rep.stat("보유 게임 보존율(%)", [r * 100 for r in ratios])
    edges = (("0% (전부 누락)", lambda r: r == 0), ("0% 초과 ~ 25% 미만", lambda r: 0 < r < 0.25),
             ("25% ~ 50% 미만", lambda r: 0.25 <= r < 0.5), ("50% ~ 75% 미만", lambda r: 0.5 <= r < 0.75),
             ("75% ~ 100% 미만", lambda r: 0.75 <= r < 1), ("100% (전부 보존)", lambda r: r == 1))
    for label, fn in edges:
        cnt = sum(1 for r in ratios if fn(r))
        rep.add(f"    {label:<20}: {fmt_int(cnt):>9} ({pct(cnt, n)})")
    play_ratios = [u.hours_after / u.hours_before * 100 for _, u in users if u.hours_before > 0]
    rep.stat(f"플레이 시간 보존율(%) (플레이 시간이 있는 사용자 {fmt_int(len(play_ratios))}명 대상)", [float(r) for r in play_ratios])


def section_unmatched(rep, matches, title_stats, candidates, total_users):
    rep.section("7. 미매칭 원인 분석")
    unmatched = [t for t, m in matches.items() if m.status == "unmatched"]
    rep.add("[확인된 사실] 아래 순위/수치는 데이터에서 직접 계산한 값이다.")
    rep.add("[추정] 'DLC/에디션/데모 등' 구분과 원인 문장은 제목 키워드/후보 유사도에 기반한 추정이며 확정이 아니다.")
    rep.add("[참고] 게임 데이터의 출시일은 사용자 행동 시점을 추정하는 데 사용하지 않았다.")

    def rank(key_fn, label):
        rep.sub(label)
        top = sorted(unmatched, key=key_fn)[:TOP_N]
        for i, t in enumerate(top, 1):
            ts = title_stats[t]
            flags = keyword_flags(t)
            rep.add(f"  {i:>2}. {t!r}  사용자 {fmt_int(ts.users)} / 플레이어 {fmt_int(ts.played)} / {fnum(float(ts.hours))}h"
                    + (f"  [추정:{','.join(flags)}]" if flags else "")
                    + (f"  후보 {len(candidates.get(t, []))}개" if t in candidates else ""))

    rank(lambda t: (-title_stats[t].users, -title_stats[t].hours, t), f"미매칭 게임 중 사용자 수 상위 {TOP_N}")
    rank(lambda t: (-title_stats[t].hours, -title_stats[t].users, t), f"미매칭 게임 중 총 플레이 시간 상위 {TOP_N}")

    rep.sub("복수 AppID 후보가 존재하는 제목 (ambiguous, 사용자 수 상위)")
    amb = sorted((t for t, m in matches.items() if m.status == "ambiguous"),
                 key=lambda t: (-title_stats[t].users, t))
    rep.add(f"  총 {fmt_int(len(amb))}개 (전체 목록은 ambiguous_game_titles.csv)")
    for t in amb[:TOP_N]:
        m = matches[t]
        rep.add(f"  - {t!r} [{m.method}] 후보 AppID: {', '.join(map(str, m.ids))}")

    rep.sub("DLC/확장팩/에디션/데모/부가자료/도구로 '추정'되는 제목 (미매칭+ambiguous 대상)")
    cat_counter = Counter()
    cat_titles = defaultdict(list)
    for t, m in matches.items():
        if m.status in ("unmatched", "ambiguous"):
            for f in keyword_flags(t):
                cat_counter[f] += 1
                cat_titles[f].append(t)
    for cat in KEYWORDS:
        lst = sorted(cat_titles[cat], key=lambda t: (-title_stats[t].users, t))
        rep.add(f"  {cat}: {fmt_int(cat_counter[cat])}개 (추정)")
        for t in lst[:10]:
            rep.add(f"      {t!r} (사용자 {fmt_int(title_stats[t].users)}, {fnum(float(title_stats[t].hours))}h)")

    rep.sub("미매칭 제목의 3차 후보 요약 (검토용, 확정 아님)")
    if not candidates:
        rep.add("  3차 후보 탐색 미수행(--no-fuzzy 또는 미매칭 없음)")
    else:
        with_c = sum(1 for t in unmatched if candidates.get(t))
        reason_counter = Counter()
        for t in unmatched:
            for r in {r for c in candidates.get(t, []) for r in c[3]}:
                reason_counter[r] += 1
        rep.add(f"  후보가 1개 이상 있는 미매칭 제목: {fmt_int(with_c)} / {fmt_int(len(unmatched))} ({pct(with_c, len(unmatched))})")
        for r, cnt in reason_counter.most_common():
            rep.add(f"    {r}: {fmt_int(cnt)}개 제목")
        rep.add("  * 후보 없음 = 이 탐색 방식으로 찾지 못했다는 뜻이며 원인은 미확정 (DB 누락/제외/명칭 변경/비게임 등).")
        rep.add("  * 전처리 단계의 data/processed/excluded_games.log 와의 대조는 이 스크립트에서 수행하지 않았다.")


def section_summary(rep, s, ua, agg, hours_total, cov, nt, total_users, matches):
    rep.section("9. 종합 요약 (실제 수치 기반)")
    rows_total = sum(a[1] for a in agg.values())
    kept_rows = agg["exact"][1] + agg["normalized"][1]
    kept_hours = float(agg["exact"][3] + agg["normalized"][3])
    ht = float(hours_total)
    n = len(cov)
    before_ok = sum(1 for u in cov.values() if u.before_ok)
    after_ok = sum(1 for u in cov.values() if u.after_ok)
    lost = sum(1 for u in cov.values() if u.owned_matched == 0)
    conf_titles = agg["exact"][0] + agg["normalized"][0]
    rep.add(f"- 구조: 컬럼 {s.expected_cols}개, 헤더 {'있음' if s.header else '없음'}, 레코드 {fmt_int(s.record_count)}, 형식 오류 {fmt_int(s.invalid_rows)}, 사용자 {fmt_int(n)}, 제목 {fmt_int(nt)}.")
    rep.add(f"- 확정 매칭 제목 {fmt_int(conf_titles)}/{fmt_int(nt)} ({pct(conf_titles, nt)}), ambiguous {fmt_int(agg['ambiguous'][0])}, 미매칭 {fmt_int(agg['unmatched'][0])}.")
    rep.add(f"- 보존율: 행동 레코드 {pct(kept_rows, rows_total)}, 플레이 시간 {pct(kept_hours, ht)}.")
    rep.add(f"- 검토용 조건(보유>={MIN_OWNED}, 플레이>={MIN_PLAYED}, {MIN_HOURS}h 이상) 충족 사용자: 매칭 전 {fmt_int(before_ok)} -> 후 {fmt_int(after_ok)}. 보유 게임 전부 누락 사용자 {fmt_int(lost)}.")
    ratio = kept_hours / ht if ht else 0
    level = "낮음" if ratio >= 0.95 else "중간" if ratio >= 0.85 else "높음"
    rep.add(f"- 추가 매칭 작업 필요성(플레이 시간 보존율 95%/85% 기준의 검토용 휴리스틱): {level}.")
    rep.add("- 주의: 사용자 ID 는 steam_id 로 확정되지 않았고, 추가 컬럼 의미/중복 play 값 처리/play 단위(hour)는 미확인이다.")
    rep.add("- 이 리포트는 어떤 데이터도 삭제/필터링/적재하지 않았다. 3차 후보는 사람이 검토한 뒤 별도 단계에서 결정해야 한다.")


# --------------------------------------------------------------------------- #
# 메인
# --------------------------------------------------------------------------- #
def parse_args():
    ap = argparse.ArgumentParser(description="SteamMate 사용자 행동 데이터 검증 및 게임 제목 매칭 분석 (읽기 전용)")
    ap.add_argument("--raw", type=Path, default=DEFAULT_RAW)
    ap.add_argument("--game", type=Path, default=DEFAULT_GAME)
    ap.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    ap.add_argument("--reports-dir", type=Path, default=DEFAULT_REPORTS)
    ap.add_argument("--fuzzy-threshold", type=float, default=0.85, help="3차 유사 문자열 후보 최소 점수 (기본 0.85)")
    ap.add_argument("--no-fuzzy", action="store_true", help="유사 문자열 후보 탐색 생략 (표기 차이 후보만 탐색)")
    return ap.parse_args()


def main():
    t0 = time.time()
    args = parse_args()
    for p in (args.raw, args.game, args.schema):
        if not p.is_file():
            print(f"입력 파일을 찾을 수 없습니다: {p}", file=sys.stderr)
            return 2
    out_dir = args.reports_dir.resolve()
    if out_dir in (RAW_DIR.resolve(), PROCESSED_DIR.resolve()):
        print("리포트 폴더는 data/raw 또는 data/processed 일 수 없습니다 (원본 보호).", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    log("스키마 / 게임 데이터 로딩")
    schema = parse_schema(args.schema)
    games = load_games(args.game)
    log(f"원본 사용자 파일 스캔: {args.raw.name}")
    s = scan_raw(args.raw)
    if not s.records:
        print("분석 가능한 레코드가 없습니다.", file=sys.stderr)
        return 2

    log("집계")
    key_values, combos = build_aggregates(s.records)
    ua = user_aggregates(combos)

    title_stats = {}
    for (uid, title), c in combos.items():
        ts = title_stats.get(title)
        if ts is None:
            ts = title_stats[title] = SimpleNamespace(rows=0, users=0, played=0, hours=Decimal(0))
        ts.rows += c.rows
        ts.users += 1
        ts.hours += c.hours
        if c.played:
            ts.played += 1

    log("1·2차 제목 매칭")
    exact_index, norm_index = build_indexes(games)
    matches = match_titles(list(title_stats), exact_index, norm_index)

    gid_titles = defaultdict(list)
    for t, m in matches.items():
        if m.confirmed:
            gid_titles[m.game_id].append(t)
    shared = {g: ts_ for g, ts_ in gid_titles.items() if len(ts_) > 1}
    totals = SimpleNamespace(shared_gid_games=len(shared), shared_gid_titles=sum(len(v) for v in shared.values()))

    unmatched_titles = sorted(t for t, m in matches.items() if m.status == "unmatched")
    log(f"3차 후보 탐색 (미매칭 {len(unmatched_titles)}개)")
    candidates = find_candidates(unmatched_titles, games, args.fuzzy_threshold, fuzzy=not args.no_fuzzy) if unmatched_titles else {}

    log("사용자별 보존율 계산")
    cov = {}
    for (uid, title), c in combos.items():
        u = cov.get(uid)
        if u is None:
            u = cov[uid] = SimpleNamespace(
                owned_before=0, owned_matched=0, owned_ambiguous=0, owned_unmatched=0,
                played_before=0, played_matched=0, games=set(), played_games=set(),
                hours_before=Decimal(0), hours_after=Decimal(0), before_ok=False, after_ok=False,
            )
        m = matches[title]
        u.owned_before += 1
        u.hours_before += c.hours
        if c.played:
            u.played_before += 1
        if m.confirmed:
            u.owned_matched += 1
            u.games.add(m.game_id)
            u.hours_after += c.hours
            if c.played:
                u.played_matched += 1
                u.played_games.add(m.game_id)
        elif m.status == "ambiguous":
            u.owned_ambiguous += 1
        else:
            u.owned_unmatched += 1
    for u in cov.values():
        u.before_ok = meets_conditions(u.owned_before, u.played_before, u.hours_before)
        u.after_ok = meets_conditions(len(u.games), len(u.played_games), u.hours_after)

    log("리포트 작성")
    rep = Report()
    rep.add("SteamMate 사용자 행동 데이터 검증 리포트 (읽기 전용 분석, 데이터 변경 없음)")
    section_inputs(rep, args, schema, games, s)
    section_structure(rep, s)
    section_behavior(rep, s, key_values, combos, schema)
    section_users(rep, ua)
    agg, hours_total = section_matching(rep, games, matches, title_stats, exact_index, norm_index, totals)
    section_user_effect(rep, cov, ua)
    section_unmatched(rep, matches, title_stats, candidates, len(cov))
    rep.section("8. 분석 결과 파일")
    for name in REPORT_FILES:
        rep.add(f"  {out_dir / name}")
    rep.add("  (CSV 는 Excel 호환을 위해 UTF-8 BOM 으로 저장)")
    section_summary(rep, s, ua, agg, hours_total, cov, len(matches), len(cov), matches)

    log("CSV 저장")
    ordered_titles = sorted(matches, key=lambda t: (-title_stats[t].users, t))
    rank_users = {t: i for i, t in enumerate(sorted(matches, key=lambda t: (-title_stats[t].users, -title_stats[t].hours, t)), 1)}
    total_hours_f = float(hours_total) or 1.0

    write_csv(
        out_dir / "user_title_match_report.csv",
        ["raw_title", "match_status", "match_method", "game_id", "matched_game_name", "candidate_count",
         "candidate_game_ids", "normalized_key_game_count", "review_candidate_count", "keyword_flags_estimated",
         "n_records", "n_users", "n_played_users", "total_play_hours"],
        [
            [
                t, matches[t].status, matches[t].method,
                matches[t].game_id if matches[t].confirmed else "",
                games.meta[matches[t].game_id][0] if matches[t].confirmed else "",
                len(matches[t].ids),
                "|".join(map(str, matches[t].ids)) if matches[t].status == "ambiguous" else "",
                len(norm_index.get(normalize_title(t), ())),
                len(candidates.get(t, [])),
                ",".join(keyword_flags(t)),
                title_stats[t].rows, title_stats[t].users, title_stats[t].played, hours_out(title_stats[t].hours),
            ]
            for t in ordered_titles
        ],
    )

    unmatched_sorted = sorted(unmatched_titles, key=lambda t: (-title_stats[t].users, -title_stats[t].hours, t))
    rank_hours = {t: i for i, t in enumerate(sorted(unmatched_titles, key=lambda t: (-title_stats[t].hours, -title_stats[t].users, t)), 1)}
    write_csv(
        out_dir / "unmatched_game_titles.csv",
        ["raw_title", "rank_by_users", "rank_by_play_hours", "n_records", "n_users", "n_played_users",
         "total_play_hours", "share_of_total_play_hours_pct", "share_of_users_pct", "keyword_flags_estimated",
         "review_candidate_count", "review_candidates_unconfirmed", "suspected_cause_estimated"],
        [
            [
                t, i, rank_hours[t], title_stats[t].rows, title_stats[t].users, title_stats[t].played,
                hours_out(title_stats[t].hours), round(float(title_stats[t].hours) / total_hours_f * 100, 4),
                round(title_stats[t].users / len(cov) * 100, 4), ",".join(keyword_flags(t)),
                len(candidates.get(t, [])), candidate_text(candidates.get(t, [])),
                suspected_cause(candidates.get(t, []), keyword_flags(t)),
            ]
            for i, t in enumerate(unmatched_sorted, 1)
        ],
    )

    amb_rows = []
    for t in sorted((t for t, m in matches.items() if m.status == "ambiguous"), key=lambda t: (-title_stats[t].users, t)):
        m = matches[t]
        for gid in m.ids:
            name, rel, price = games.meta[gid]
            amb_rows.append([t, m.method, len(m.ids), gid, name, rel, price,
                             title_stats[t].users, title_stats[t].played, hours_out(title_stats[t].hours)])
    write_csv(
        out_dir / "ambiguous_game_titles.csv",
        ["raw_title", "match_stage", "candidate_count", "candidate_game_id", "candidate_game_name",
         "candidate_release_date(reference_only)", "candidate_price(reference_only)",
         "n_users", "n_played_users", "total_play_hours"],
        amb_rows,
    )

    def ratio_or_blank(a, b):
        return round(float(a) / float(b), 4) if b else ""

    write_csv(
        out_dir / "user_coverage_report.csv",
        ["user_id", "owned_before_titles", "owned_matched_titles", "owned_after_games", "owned_ambiguous_titles",
         "owned_unmatched_titles", "owned_retention", "played_before_titles", "played_matched_titles",
         "played_after_games", "played_retention", "play_hours_before", "play_hours_after", "playtime_retention",
         "all_owned_missing", "meets_review_conditions_before", "meets_review_conditions_after"],
        [
            [
                uid, u.owned_before, u.owned_matched, len(u.games), u.owned_ambiguous, u.owned_unmatched,
                ratio_or_blank(u.owned_matched, u.owned_before),
                u.played_before, u.played_matched, len(u.played_games), ratio_or_blank(u.played_matched, u.played_before),
                hours_out(u.hours_before), hours_out(u.hours_after), ratio_or_blank(u.hours_after, u.hours_before),
                int(u.owned_matched == 0), int(u.before_ok), int(u.after_ok),
            ]
            for uid, u in sorted(cov.items())
        ],
    )

    (out_dir / "user_inspection_report.txt").write_text(rep.text(), encoding="utf-8")
    print(rep.text())
    log(f"완료 ({time.time() - t0:.1f}초)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
