"""SteamMate 과거(2019) Steam 게임 메타데이터를 활용한 추가 제목 매칭 분석 스크립트 (읽기 전용, 후보 제시용).

기존 scripts/inspect_users.py, scripts/match_users.py 를 수정 없이 import 하여 같은 규칙으로 기준선(1·2차 + 확장 정규화)을
재계산하고, 과거 데이터(steam.csv)로 다음을 분석한다. 이전 보고서 수치는 계산에 쓰지 않고, game_title_mapping_v2.csv 와 대조만 한다.

  1) 과거 데이터셋 자체 검증          2) 기존 game.csv 와 AppID 단위 비교
  3) 기존 미매칭 제목의 과거 제목 매칭 (A~E 분류)   4) 검토 보류 / 복수 AppID 후보 분석
  5) 주요 미매칭 게임 특별 점검       6) 기존 확정 매칭의 충돌 검사
  7) 누락 게임 메타데이터 분석        8) 시나리오 A~D 개선 효과        9) 남은 수동 매핑 대상

입력 파일 위치
  과거 데이터는 기본적으로 data/raw/historical/steam.csv 를 찾고, 없으면 data/historical/steam.csv 를 사용한다(--historical 로 지정 가능).

사용 예:
    python scripts/match_historical_games.py
    python scripts/match_historical_games.py --release-tolerance-days 3 --manual-top 500

생성 파일 (data/reports/, CSV 는 UTF-8 BOM)
  historical_matching_report.txt, historical_dataset_profile.txt, historical_appid_comparison.csv,
  game_title_mapping_v3_candidates.csv, historical_existing_matches.csv, historical_missing_games.csv,
  historical_edition_review.csv, historical_ambiguous_review.csv, historical_match_conflicts.csv,
  historical_remaining_unmatched.csv, historical_manual_mapping_priority.csv, historical_scenario_comparison.csv

원칙 (하지 않는 것)
  - 원본/전처리 데이터, 기존 보고서, 기존 Python/SQL/ERD 수정 없음. 기존 매칭 결과는 덮어쓰지 않고 후보로만 출력한다.
  - MySQL/인터넷/외부 API 없음. 누락 게임을 실제로 추가하지 않는다. 없는 값은 생성하지 않는다.
  - 과거 데이터가 오래됐다는 이유로 기존 게임 정보를 덮어쓰지 않는다.
  - 유사 문자열/부분 포함으로 매칭하지 않는다. (특별 점검의 부분 문자열 검색은 사람이 읽는 참고 정보이며 매칭에 쓰지 않는다.)
  - 후보 AppID 가 하나라는 사실, AppID 가 작거나 출시일이 빠르다는 사실만으로 확정/선택하지 않는다.
  - 시나리오 B~D 는 검토용 잠재 개선이며 확정 성과가 아니다.
  - 외부 지식 기반 설명은 '가설'로 표기하고 파일에서 확인된 사실과 구분한다.
"""

import argparse
import csv
import io
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inspect_users as iu  # noqa: E402
import match_users as mu  # noqa: E402

PROJECT_ROOT = iu.PROJECT_ROOT
PROCESSED = iu.PROCESSED_DIR
DEFAULT_HIST = PROJECT_ROOT / "data" / "raw" / "historical" / "steam.csv"
FALLBACK_HIST = PROJECT_ROOT / "data" / "historical" / "steam.csv"
RESULT_FILES = (
    "historical_matching_report.txt",
    "historical_dataset_profile.txt",
    "historical_appid_comparison.csv",
    "game_title_mapping_v3_candidates.csv",
    "historical_existing_matches.csv",
    "historical_missing_games.csv",
    "historical_edition_review.csv",
    "historical_ambiguous_review.csv",
    "historical_match_conflicts.csv",
    "historical_remaining_unmatched.csv",
    "historical_manual_mapping_priority.csv",
    "historical_scenario_comparison.csv",
)
HIST_EXPECTED = ("appid", "name", "release_date", "english", "developer", "publisher", "platforms", "required_age",
                 "categories", "genres", "steamspy_tags", "achievements", "positive_ratings", "negative_ratings",
                 "average_playtime", "median_playtime", "owners", "price")
UINT_MAX = iu.UINT_MAX
TOP_REMAIN = 50
UPPER_NS = (10, 30, 50)
RELEASE_FAR_DAYS = 365
REMAKE_YEAR_GAP = 5

# 휴리스틱 사전 (모두 '추정' 용도)
SOFTWARE_GENRES = {g.casefold() for g in (
    "Audio Production", "Animation & Modeling", "Video Production", "Design & Illustration", "Game Development",
    "Utilities", "Web Publishing", "Accounting", "Photo Editing", "Software Training")}
NONGAME_STRONG = {"soundtrack", "ost", "original score", "artbook", "art book", "wallpaper", "wallpapers",
                  "demo", "playtest", "sdk", "dedicated server"}
NONGAME_WEAK = {"beta", "alpha", "trial", "prototype", "editor", "tool", "tools", "toolkit", "software",
                "benchmark", "creation kit"}
EDITION_STRONG = {"edition", "deluxe", "goty", "game of the year", "definitive", "anniversary", "remastered",
                  "remaster", "remake", "directors cut"}
DLC_CAT = "DLC/확장팩"
EDITION_CAT = "에디션"

SPECIAL_LABELS = (
    "Counter-Strike Global Offensive", "Sid Meier's Civilization V",
    "Football Manager 2009", "Football Manager 2010", "Football Manager 2011", "Football Manager 2012",
    "Football Manager 2013", "Football Manager 2014", "Football Manager 2015",
    "Call of Duty Modern Warfare 2", "Call of Duty Modern Warfare 2 - Multiplayer",
    "Grand Theft Auto V", "Grand Theft Auto Vice City", "Total War SHOGUN 2", "Robocraft", "Heroes & Generals",
)
CSGO_APPID = 730  # 사용자가 제공한 '알려진 AppID'. 파일에서 직접 조회해 확인한다.

fmt_int, fnum, pct = iu.fmt_int, iu.fnum, iu.pct


# --------------------------------------------------------------------------- #
# 공통 유틸
# --------------------------------------------------------------------------- #
def write_dict_csv(path, fields, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore", restval="")
        w.writeheader()
        w.writerows(rows)


def parse_date(s):
    s = (s or "").strip()
    if not s:
        return None, "empty"
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), "YYYY-MM-DD"
        except ValueError:
            return None, "invalid_calendar_date"
    if re.fullmatch(r"\d{4}-\d{2}", s):
        return None, "YYYY-MM"
    if re.fullmatch(r"\d{4}", s):
        return None, "YYYY"
    return None, "other"


def days_between(a, b):
    return abs((a - b).days) if a and b else None


def split_list(s):
    s = (s or "").strip()
    if not s:
        return [], 0, 0
    items = [x for x in s.split(";")]
    empty = sum(1 for x in items if not x.strip())
    ws = sum(1 for x in items if x.strip() and x != x.strip())
    return [x.strip() for x in items if x.strip()], empty, ws


def to_decimal(s):
    s = (s or "").strip()
    if not re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)", s):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def to_int(s):
    s = (s or "").strip()
    return int(s) if re.fullmatch(r"[+-]?\d+", s) else None


def genre_set(names):
    return {n.casefold() for n in names}


def genre_relation(a, b):
    if not a or not b:
        return "한쪽 장르 없음"
    if a == b:
        return "동일"
    if a < b:
        return "과거 ⊂ 현재"
    if b < a:
        return "현재 ⊂ 과거"
    return "일부 겹침" if a & b else "겹침 없음"


def name_relation(hist_name, db_name):
    """같은 AppID 의 과거/현재 제목 관계. (코드, 실질 변경 여부)"""
    if hist_name == db_name:
        return "identical", False
    if iu.normalize_title(hist_name) == iu.normalize_title(db_name):
        return "basic_normalized_equal", False
    ka, kb = mu.extended_key(hist_name), mu.extended_key(db_name)
    if not ka or not kb:
        return "unknown(empty_key)", False
    if ka == kb:
        return "notation_only", False
    if kb.startswith(ka + " "):
        return "db_title_longer(과거 제목 + 접미 추가)", True
    if ka.startswith(kb + " "):
        return "db_title_shorter(과거 제목의 접두)", True
    if mu.numeric_signature(hist_name) != mu.numeric_signature(db_name):
        return "different_name_numbers_differ", True
    return "different_name", True


# --------------------------------------------------------------------------- #
# 과거 데이터 로딩 / 프로파일
# --------------------------------------------------------------------------- #
def load_historical(path):
    h = SimpleNamespace(path=path)
    raw = path.read_bytes()
    h.size = len(raw)
    h.encoding, h.encoding_note = iu.detect_encoding(raw)
    text = raw.decode(h.encoding, errors="replace")
    h.nul = text.count("\x00")
    h.replacement = text.count("\ufffd")
    h.non_ascii = sum(1 for ch in text if ord(ch) > 127)
    h.crlf = text.count("\r\n")
    h.lf = text.count("\n") - h.crlf
    reader = csv.reader(io.StringIO(text, newline=""))
    rows, h.csv_errors, h.blank = [], [], 0
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            h.csv_errors.append((reader.line_num, str(exc)))
            continue
        if not row:
            h.blank += 1
            continue
        rows.append((reader.line_num, row))
    del text
    h.header = rows[0][1] if rows else []
    data = rows[1:]
    h.n_rows = len(data)
    h.col_counts = Counter(len(r) for _, r in data)
    h.missing_cols = [c for c in HIST_EXPECTED if c not in h.header]
    h.extra_cols = [c for c in h.header if c not in HIST_EXPECTED]
    h.header_matches_known = list(h.header) == list(HIST_EXPECTED)
    idx = {name: i for i, name in enumerate(h.header)}

    def cell(row, name):
        i = idx.get(name)
        return row[i] if i is not None and i < len(row) else ""

    h.problems = Counter()
    h.examples = defaultdict(list)

    def flag(kind, line_no, row):
        h.problems[kind] += 1
        if len(h.examples[kind]) < iu.EXAMPLES:
            h.examples[kind].append((line_no, row[:3]))

    h.records = []
    h.list_stats = {k: SimpleNamespace(empty_items=0, ws_items=0, other_delims=0, counts=Counter(), per_row=[])
                    for k in ("categories", "genres", "steamspy_tags")}
    for line_no, row in data:
        if len(row) != len(h.header):
            flag("컬럼 수 불일치", line_no, row)
        rec = SimpleNamespace(line=line_no)
        aid_s = cell(row, "appid").strip()
        rec.appid = int(aid_s) if re.fullmatch(r"\d+", aid_s) else None
        if rec.appid is None:
            flag("appid 가 0 이상 정수가 아님", line_no, row)
        elif rec.appid > UINT_MAX:
            flag("appid 가 INT UNSIGNED 초과", line_no, row)
        rec.name = cell(row, "name")
        if not rec.name.strip():
            flag("name 결측", line_no, row)
        elif rec.name != rec.name.strip() or "  " in rec.name:
            h.problems["name 앞뒤/연속 공백(정보)"] += 1
        rec.release_raw = cell(row, "release_date")
        rec.release, rec.release_fmt = parse_date(rec.release_raw)
        if rec.release is None:
            flag(f"release_date 파싱 불가({rec.release_fmt})", line_no, row)
        rec.price_raw = cell(row, "price")
        rec.price = to_decimal(rec.price_raw)
        if rec.price is None:
            flag("price 숫자 아님", line_no, row)
        elif rec.price < 0:
            flag("price 음수", line_no, row)
        rec.avg_raw = cell(row, "average_playtime")
        rec.avg = to_int(rec.avg_raw)
        if rec.avg is None:
            flag("average_playtime 정수 아님", line_no, row)
        elif rec.avg < 0:
            flag("average_playtime 음수", line_no, row)
        rec.median = to_int(cell(row, "median_playtime"))
        rec.positive = to_int(cell(row, "positive_ratings")) or 0
        rec.negative = to_int(cell(row, "negative_ratings")) or 0
        rec.achievements = to_int(cell(row, "achievements"))
        rec.owners = cell(row, "owners")
        for col, key in (("categories", "categories"), ("genres", "genres"), ("steamspy_tags", "tags")):
            raw_v = cell(row, col)
            items, empty, ws = split_list(raw_v)
            st = h.list_stats[col]
            st.empty_items += empty
            st.ws_items += ws
            if not raw_v.strip():
                st.per_row.append(0)
            else:
                st.per_row.append(len(items))
            if ";" not in raw_v and any(d in raw_v for d in ("|", ",", "/")):
                st.other_delims += 1
            st.counts.update(items)
            setattr(rec, key, items)
        h.records.append(rec)

    valid = [r for r in h.records if r.appid is not None and r.name.strip()]
    h.valid = valid
    h.appid_counts = Counter(r.appid for r in valid)
    h.by_appid = {}
    for r in valid:
        h.by_appid.setdefault(r.appid, r)
    h.dup_appids = {a: c for a, c in h.appid_counts.items() if c > 1}
    names_by_appid = defaultdict(set)
    for r in valid:
        names_by_appid[r.appid].add(r.name)
    h.dup_conflicting = [a for a in h.dup_appids if len(names_by_appid[a]) > 1]
    by_name = defaultdict(set)
    for r in valid:
        by_name[r.name].add(r.appid)
    h.dup_names = {n: ids for n, ids in by_name.items() if len(ids) > 1}
    return h


def hist_indexes(h):
    exact, basic, ext = defaultdict(set), defaultdict(set), defaultdict(set)
    for r in h.valid:
        exact[r.name].add(r.appid)
        basic[iu.normalize_title(r.name)].add(r.appid)
        k = mu.extended_key(r.name)
        if k:
            ext[k].add(r.appid)
    freeze = lambda d: {k: tuple(sorted(v)) for k, v in d.items()}  # noqa: E731
    return freeze(exact), freeze(basic), freeze(ext)


def schema_limits(schema):
    cols = schema["game"].cols if "game" in schema else {}
    lim = SimpleNamespace(name_len=500, precision=10, scale=2, has_header_image="header_image" in cols)
    m = re.search(r"VARCHAR\((\d+)\)", cols.get("game_name", ""), re.I)
    if m:
        lim.name_len = int(m.group(1))
    m = re.search(r"DECIMAL\((\d+),\s*(\d+)\)", cols.get("price", ""), re.I)
    if m:
        lim.precision, lim.scale = int(m.group(1)), int(m.group(2))
    return lim


def load_names(path, id_col, name_col):
    out = {}
    if not path.is_file():
        return out
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            out[int(row[id_col])] = row[name_col]
    return out


def load_links(link_path, id_col, names, wanted):
    out = defaultdict(set)
    if not link_path.is_file():
        return out
    with link_path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            gid = int(row["game_id"])
            if gid in wanted:
                out[gid].add(names.get(int(row[id_col]), f"<id {row[id_col]}>"))
    return out


def load_db_numeric(path):
    out = {}
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            gid = to_int(row.get("game_id"))
            if gid is not None:
                out[gid] = (to_decimal(row.get("price")), to_int(row.get("avg_playtime")))
    return out


def profile_lines(h, ctx, args):
    rep = iu.Report()
    lim = ctx.limits
    rep.add("과거 게임 데이터셋(steam.csv) 자체 검증 (읽기 전용)")
    rep.section("1. 파일/구조")
    rep.add(f"경로            : {h.path}")
    if ctx.hist_path_note:
        rep.add(f"경로 참고       : {ctx.hist_path_note}")
    rep.add(f"파일 크기       : {fmt_int(h.size)} bytes ({h.size / 1024 / 1024:.2f} MiB)")
    rep.add(f"인코딩          : {h.encoding} ({h.encoding_note})")
    rep.add(f"NUL / U+FFFD    : {h.nul} / {h.replacement}, 비ASCII 문자 {fmt_int(h.non_ascii)}, 줄바꿈 CRLF {fmt_int(h.crlf)} / LF {fmt_int(h.lf)}")
    rep.add(f"CSV 파싱 오류   : {len(h.csv_errors)}, 빈 줄 {h.blank}")
    rep.add(f"헤더            : {', '.join(h.header)}")
    rep.add(f"  전체 컬럼 {len(h.header)}개 / 알려진 steam.csv 스키마와 {'동일' if h.header_matches_known else '다름'}"
            f" (누락 {h.missing_cols or '없음'}, 추가 {h.extra_cols or '없음'})")
    rep.add(f"데이터 행 수    : {fmt_int(h.n_rows)} / 컬럼 수 분포 " + ", ".join(f"{k}개={fmt_int(v)}" for k, v in sorted(h.col_counts.items())))
    rep.add(f"유효 행(appid 정수 + name 존재): {fmt_int(len(h.valid))}")
    rep.add(f"고유 AppID 수   : {fmt_int(len(h.appid_counts))}")
    rep.sub("형식 오류 요약")
    if not h.problems:
        rep.add("  없음")
    for kind, cnt in h.problems.most_common():
        rep.add(f"  {kind}: {fmt_int(cnt)}")
        for line_no, row in h.examples.get(kind, [])[:3]:
            rep.add(f"      line {line_no}: {row}")

    rep.section("2. AppID / 제목")
    rep.add(f"AppID 중복: {len(h.dup_appids)}개 (초과 행 {sum(c - 1 for c in h.dup_appids.values())}), 제목이 서로 다른 중복 {len(h.dup_conflicting)}개")
    rep.add(f"제목 결측: {h.problems.get('name 결측', 0)}")
    rep.add(f"동일 제목(원본 문자열)에 복수 AppID: {fmt_int(len(h.dup_names))}개 제목")
    for n, ids in list(sorted(h.dup_names.items(), key=lambda kv: kv[0]))[:10]:
        rep.add(f"    {n!r}: {', '.join(map(str, sorted(ids)))}")
    lens = [len(r.name) for r in h.valid]
    rep.add(f"제목 최대 길이: {max(lens, default=0)}자 (스키마 game_name VARCHAR({lim.name_len}))")
    ids = sorted(h.appid_counts)
    if ids:
        rep.add(f"AppID 범위: {ids[0]} ~ {ids[-1]}")

    rep.section("3. 출시일")
    fmt_counter = Counter(r.release_fmt for r in h.records)
    rep.add("형식 분포: " + ", ".join(f"{k}={fmt_int(v)}" for k, v in fmt_counter.most_common()))
    dates = sorted(r.release for r in h.records if r.release)
    if dates:
        rep.add(f"범위: {dates[0]} ~ {dates[-1]}")
        rep.add(f"연도별 상위: " + ", ".join(f"{y}={fmt_int(n)}" for y, n in Counter(d.year for d in dates).most_common(8)))
        rep.add(f"  * 파일 내 가장 늦은 출시일 {dates[-1]} 은 수집 시점의 '하한'이며 정확한 수집 시점은 아니다.")

    rep.section("4. 장르 / 태그 / 카테고리")
    names = {"genres": ("장르", ctx.db_genre_names), "steamspy_tags": ("태그(steamspy_tags)", ctx.db_tag_names),
             "categories": ("카테고리", ctx.db_category_names)}
    for col, (label, db_names) in names.items():
        st = h.list_stats[col]
        rep.add(f"[{label}] 컬럼 {col}: 구분자 ';' 사용. 다른 구분자(| , /)만 쓰는 행 {st.other_delims}, 빈 항목 {st.empty_items}, 항목 앞뒤 공백 {st.ws_items}")
        rep.add(f"   고유 이름 {fmt_int(len(st.counts))}개, 행당 항목 수 평균 {fnum(statistics.fmean(st.per_row) if st.per_row else 0)}, 항목 없는 행 {fmt_int(sum(1 for n in st.per_row if n == 0))}")
        rep.add("   상위: " + ", ".join(f"{k}={fmt_int(v)}" for k, v in st.counts.most_common(8)))
        known = {n.casefold() for n in db_names}
        new_names = sorted((n for n in st.counts if n.casefold() not in known), key=lambda n: -st.counts[n])
        rep.add(f"   기존 {label} 테이블({len(db_names)}개)에 없는 이름: {fmt_int(len(new_names))}개 (대소문자 무시 비교)")
        if new_names:
            rep.add("      " + ", ".join(f"{n}({st.counts[n]})" for n in new_names[:15]))

    rep.section("5. 가격 / 평균 플레이 시간")
    prices = [r.price for r in h.records if r.price is not None]
    rep.add(f"price: 숫자 {fmt_int(len(prices))} / 비숫자 {h.problems.get('price 숫자 아님', 0)}, 0원 {fmt_int(sum(1 for p in prices if p == 0))}, 음수 {h.problems.get('price 음수', 0)}")
    if prices:
        rep.stat("price 값", [float(p) for p in prices])
        over_scale = sum(1 for p in prices if -p.as_tuple().exponent > lim.scale)
        over_int = sum(1 for p in prices if len(p.as_tuple().digits) + p.as_tuple().exponent > lim.precision - lim.scale)
        rep.add(f"  DECIMAL({lim.precision},{lim.scale}) 호환: 소수 {lim.scale}자리 초과 {over_scale}건, 정수부 초과 {over_int}건")
    rep.add("  [확인된 사실] 통화 컬럼이 없다. 기존 game.csv 가격과 숫자 일치/비율은 4번(AppID 비교)에서 확인한다.")
    rep.add("  [가설: 외부 지식] 같은 컬럼 구성의 공개 데이터셋(Kaggle 'Steam Store Games')에서는 price 를 영국 파운드로 설명한다. 이 파일에서는 확인되지 않았다 -> 통화 미확인으로 유지.")
    for col, label in (("avg", "average_playtime"), ("median", "median_playtime")):
        vals = [getattr(r, col) for r in h.records if getattr(r, col) is not None]
        rep.add(f"{label}: 정수 {fmt_int(len(vals))}, 0 {fmt_int(sum(1 for v in vals if v == 0))}, 최대 {fmt_int(max(vals, default=0))} (INT UNSIGNED 호환: {'예' if all(0 <= v <= UINT_MAX for v in vals) else '아니오'})")
        if vals:
            rep.stat(label, vals)
    rep.add("  [확인된 사실] 단위 정보가 파일에 없다. [가설] 동일 구성 데이터셋은 분 단위로 설명한다. 기존 game.csv 의 avg_playtime 과의 비율은 4번에서 참고로만 제시한다 -> 단위 미확인으로 유지.")

    rep.section("6. 기존 ERD(schema_01.sql game 테이블)와의 호환성")
    ok_id = all(0 <= r.appid <= UINT_MAX for r in h.valid)
    rep.add(f"  game_id INT UNSIGNED  <- appid         : {'호환' if ok_id else '범위 초과 존재'}")
    rep.add(f"  game_name VARCHAR({lim.name_len}) NOT NULL <- name : 길이 초과 {sum(1 for n in lens if n > lim.name_len)}건, 결측 {h.problems.get('name 결측', 0)}건")
    rep.add(f"  release_date DATE NULL <- release_date : YYYY-MM-DD 파싱 성공 {fmt_int(sum(1 for r in h.records if r.release))} / {fmt_int(len(h.records))}")
    rep.add(f"  price DECIMAL({lim.precision},{lim.scale}) NULL <- price : 숫자 {fmt_int(len(prices))}건 (통화 미확인)")
    rep.add(f"  header_image VARCHAR(2048) NULL        : 원천 컬럼 없음 -> 전부 NULL 이 될 수밖에 없음(값을 생성하지 않음)")
    rep.add("  avg_playtime INT UNSIGNED NULL <- average_playtime : 정수 호환, 단위 미확인")
    rep.add("  genre/tag/category 테이블: 이름 기준 연결은 가능하나 4번 섹션의 '기존에 없는 이름'은 신규 행이 필요하다(추가하지 않음).")
    rep.add("  이 평가는 스키마를 변경하거나 적재하지 않는 호환성 점검이다.")

    rep.section("7. 출처 / 수집 시점 / 라이선스")
    rep.add("[확인된 사실]")
    rep.add(f"  - 파일에는 출처·수집 시점·라이선스를 알려 주는 컬럼/주석이 없다. 같은 폴더 파일: {ctx.hist_dir_files}")
    rep.add(f"  - 최신 출시일 {dates[-1] if dates else 'n/a'} (수집 시점의 하한).")
    rep.add(f"  - 헤더가 알려진 공개 steam.csv 구성과 {'동일' if h.header_matches_known else '다름'}.")
    rep.add("[사용자 제공 정보 (파일 내 근거 없음)] 2019년 Steam 게임 메타데이터.")
    rep.add("[가설: 외부 지식] Kaggle 'Steam Store Games (Clean dataset)' 계열로 보이며 2019년 5월경 수집으로 알려져 있다. 라이선스는 미확인 -> 사용 전 원 출처에서 확인 필요.")
    return rep


# --------------------------------------------------------------------------- #
# 4. AppID 비교
# --------------------------------------------------------------------------- #
def compare_datasets(ctx):
    h, games = ctx.h, ctx.games
    db_ids, h_ids = set(games.meta), set(h.by_appid)
    both, hist_only, db_only = h_ids & db_ids, h_ids - db_ids, db_ids - h_ids
    cmp = SimpleNamespace(both=both, hist_only=hist_only, db_only=db_only, rows=[], names=Counter(),
                          substantive=[], genre=Counter(), release_diff=[], release_buckets=Counter(),
                          price_equal=0, price_both=0, price_ratios=[], avg_ratios=[], flag_diff=0, cross=[])
    for aid in sorted(both):
        r = h.by_appid[aid]
        db_name, db_rel, _ = games.meta[aid]
        code, substantive = name_relation(r.name, db_name)
        cmp.names[code] += 1
        db_date, _ = parse_date(db_rel)
        diff = days_between(r.release, db_date)
        if diff is not None:
            cmp.release_diff.append(diff)
            cmp.release_buckets["0일" if diff == 0 else "1~3일" if diff <= 3 else "4~30일" if diff <= 30
                                else "31~365일" if diff <= 365 else "366일 이상"] += 1
        else:
            cmp.release_buckets["비교 불가"] += 1
        hg, dg = genre_set(r.genres), ctx.db_genres.get(aid, set())
        grel = genre_relation(hg, {g.casefold() for g in dg})
        cmp.genre[grel] += 1
        dbp, dba = ctx.db_numeric.get(aid, (None, None))
        if r.price is not None and dbp is not None:
            cmp.price_both += 1
            if r.price == dbp:
                cmp.price_equal += 1
            if r.price > 0 and dbp > 0:
                cmp.price_ratios.append(float(dbp / r.price))
        if r.avg and dba:
            cmp.avg_ratios.append(dba / r.avg)
        fl_diff = mu.strict_flags(mu.extended_key(r.name)).keys() != mu.strict_flags(mu.extended_key(db_name)).keys()
        cmp.flag_diff += int(fl_diff and substantive)
        row = {"record_type": "appid_both", "appid": aid, "in_current_db": 1, "in_historical": 1,
               "current_name": db_name, "historical_name": r.name, "name_relation": code,
               "substantive_rename_candidate": int(substantive), "edition_keyword_changed": int(fl_diff),
               "current_release_date": db_rel, "historical_release_date": r.release_raw, "release_diff_days": diff if diff is not None else "",
               "current_genres": ";".join(sorted(dg)), "historical_genres": ";".join(r.genres), "genre_relation": grel,
               "current_price": dbp if dbp is not None else "", "historical_price(currency_unverified)": r.price_raw,
               "current_avg_playtime": dba if dba is not None else "", "historical_average_playtime(unit_unverified)": r.avg_raw}
        cmp.rows.append(row)
        if substantive:
            cmp.substantive.append(row)
    for aid in sorted(hist_only):
        r = h.by_appid[aid]
        cmp.rows.append({"record_type": "appid_hist_only", "appid": aid, "in_current_db": 0, "in_historical": 1,
                         "historical_name": r.name, "historical_release_date": r.release_raw,
                         "historical_genres": ";".join(r.genres), "historical_price(currency_unverified)": r.price_raw,
                         "historical_average_playtime(unit_unverified)": r.avg_raw})
    if ctx.args.include_db_only:
        for aid in sorted(db_only):
            name, rel, price = games.meta[aid]
            cmp.rows.append({"record_type": "appid_db_only", "appid": aid, "in_current_db": 1, "in_historical": 0,
                             "current_name": name, "current_release_date": rel, "current_price": price})
    for key, hids in ctx.hist_ext.items():
        dids = ctx.ext_index.get(key, ())
        if dids and not (set(hids) & set(dids)):
            cmp.cross.append((key, hids, dids))
            cmp.rows.append({"record_type": "same_title_other_appid", "appid": "|".join(map(str, hids)),
                             "in_current_db": 0, "in_historical": 1,
                             "current_name": " ; ".join(f"{d}:{games.meta[d][0]}" for d in dids[:5]),
                             "historical_name": " ; ".join(f"{a}:{h.by_appid[a].name}" for a in hids[:5]),
                             "name_relation": "same_extended_key_different_appid"})
    return cmp


def section_compare(rep, ctx):
    c, h = ctx.cmp, ctx.h
    rep.section("4. 기존 게임 데이터와 과거 게임 데이터 비교 (AppID 기준)")
    rep.add(f"과거 데이터 AppID {fmt_int(len(h.by_appid))}개 / 기존 DB AppID {fmt_int(len(ctx.games.meta))}개")
    rep.add(f"  양쪽 모두 존재          : {fmt_int(len(c.both))} (과거 대비 {pct(len(c.both), len(h.by_appid))})")
    rep.add(f"  과거 데이터에만 존재     : {fmt_int(len(c.hist_only))} (기존 DB 에 없음)")
    rep.add(f"  기존 데이터에만 존재     : {fmt_int(len(c.db_only))} (목록은 --include-db-only 로 CSV 에 포함)")
    rep.add("  * 과거 데이터가 오래됐다는 이유로 기존 게임 정보를 덮어쓰지 않았다. 아래는 차이 보고일 뿐이다.")
    rep.sub("동일 AppID 의 제목 관계")
    for code, n in c.names.most_common():
        rep.add(f"  {code}: {fmt_int(n)}")
    sub = len(c.substantive)
    rep.add(f"  실질적 명칭 변경 후보(표기 차이 제외): {fmt_int(sub)} (그중 에디션 키워드 변화 {fmt_int(c.flag_diff)})")
    for r in c.substantive[:15]:
        rep.add(f"    AppID {r['appid']}: 과거 {r['historical_name']!r} -> 현재 {r['current_name']!r} [{r['name_relation']}]")
    rep.sub("동일 AppID 의 출시일 차이 (과거 vs 현재)")
    for k in ("0일", "1~3일", "4~30일", "31~365일", "366일 이상", "비교 불가"):
        rep.add(f"  {k}: {fmt_int(c.release_buckets[k])} ({pct(c.release_buckets[k], len(c.both))})")
    rep.sub("동일 AppID 의 장르 관계 (대소문자 무시)")
    for k, n in c.genre.most_common():
        rep.add(f"  {k}: {fmt_int(n)} ({pct(n, len(c.both))})")
    rep.sub("가격 / 평균 플레이 시간 참고 (단위·통화 미확인 상태 유지)")
    rep.add(f"  가격 숫자 동일: {fmt_int(c.price_equal)} / 비교 가능 {fmt_int(c.price_both)} ({pct(c.price_equal, c.price_both)})")
    if c.price_ratios:
        rep.add(f"  현재/과거 가격 비율 중앙값 {statistics.median(c.price_ratios):.3f} (양쪽 0 초과, {fmt_int(len(c.price_ratios))}건) - 통화/시점 차이 가능성, 확정 불가")
    if c.avg_ratios:
        rep.add(f"  현재/과거 avg_playtime 비율 중앙값 {statistics.median(c.avg_ratios):.3f} ({fmt_int(len(c.avg_ratios))}건) - 단위 동일성은 확인되지 않음")
    rep.sub("동일 제목(확장 정규화 키)인데 서로 다른 AppID")
    rep.add(f"  과거 제목 키가 현재 DB 에도 있으나 AppID 집합이 겹치지 않는 경우: {fmt_int(len(c.cross))}개 키")
    for key, hids, dids in c.cross[:10]:
        rep.add(f"    {key!r}: 과거 {list(hids)} / 현재 {list(dids)}")


# --------------------------------------------------------------------------- #
# 5. 과거 제목 매칭
# --------------------------------------------------------------------------- #
def hist_lookup(title, ctx):
    key = mu.extended_key(title)
    out = SimpleNamespace(stage="", ids=(), ext_ids=(), key=key)
    if not key:
        return out
    out.ext_ids = ctx.hist_ext.get(key, ())
    for stage, k, index in (("exact", title, ctx.hist_exact), ("basic", iu.normalize_title(title), ctx.hist_basic),
                            ("extended", key, ctx.hist_ext)):
        ids = index.get(k)
        if ids:
            out.stage, out.ids = stage, ids
            break
    return out


def strong_db_candidates(cands):
    return {c.gid for c in cands if "표기차이" in c.reasons and "숫자/로마숫자 불일치" not in c.reasons}


def grade_existing(t, key, H, ctx):
    games, r = ctx.games, ctx.h.by_appid[H]
    db_name, db_rel, _ = games.meta[H]
    diff = days_between(r.release, parse_date(db_rel)[0])
    raw_flags = mu.strict_flags(key)
    db_flags = mu.strict_flags(mu.extended_key(db_name))
    num_diff = mu.numeric_signature(t) != mu.numeric_signature(db_name)
    flag_diff = {w for ws in raw_flags.values() for w in ws} != {w for ws in db_flags.values() for w in ws}
    code, _ = name_relation(r.name, db_name)
    notes = [f"과거-현재 제목 관계 {code}"]
    if num_diff:
        notes.append("원본 제목과 현재 DB 제목의 숫자/로마숫자가 다름(동일 AppID 의 후속 교체 가능성 확인 필요)")
    if flag_diff:
        notes.append("에디션/DLC 키워드가 원본과 현재 DB 제목에서 다름")
    if raw_flags:
        notes.append("원본 제목에 DLC/에디션 등 키워드: " + mu.flags_text(raw_flags))
    if diff is None:
        grade = "약함(추정)"
        notes.append("출시일 비교 불가")
    else:
        notes.append(f"과거/현재 출시일 차 {diff}일")
        if diff <= ctx.args.release_tolerance_days and not num_diff and not flag_diff and not raw_flags:
            grade = "강함(추정)"
        elif diff <= RELEASE_FAR_DAYS:
            grade = "보통(추정)"
        else:
            grade = "약함(추정)"
    return SimpleNamespace(grade=grade, notes="; ".join(notes), diff=diff, num_diff=num_diff, flag_diff=flag_diff,
                           relation=code, raw_flags=raw_flags)


def classify_unmatched(t, r, hm, ctx):
    cands = ctx.prior_cands.get(t, [])
    strong_db = strong_db_candidates(cands)
    res = SimpleNamespace(status="E", note="", H=None, ev=None, strong_db=strong_db)
    if not hm.ids:
        res.note = "과거 데이터에서도 후보 없음"
        return res
    if len(hm.ids) > 1 or len(hm.ext_ids) > 1:
        res.status = "C"
        ids = hm.ids if len(hm.ids) > 1 else hm.ext_ids
        res.note = ("과거 데이터에서도 복수 AppID: " if len(hm.ids) > 1 else "단계 일치는 고유하지만 확장 정규화 키에서 복수 AppID: ") + ", ".join(map(str, ids))
        return res
    H = hm.ids[0]
    res.H = H
    if strong_db - {H}:
        res.status = "D"
        res.note = f"과거 후보 {H} 와 기존 DB 의 표기차이 후보 {sorted(strong_db - {H})} 가 충돌"
        return res
    if H in ctx.games.meta:
        res.status = "A"
        res.ev = grade_existing(t, hm.key, H, ctx)
        res.note = res.ev.notes
    else:
        res.status = "B"
        res.note = "기존 DB 에 AppID 없음. 과거 제목 일치만 근거(DB 대조 불가)"
        res.ev = SimpleNamespace(grade="제한적(추정)", notes=res.note, diff=None, raw_flags=mu.strict_flags(hm.key))
    return res


STATUS_NAMES = {"A": "historical_existing_appid", "B": "historical_missing_appid", "C": "historical_ambiguous",
                "D": "historical_conflict", "E": "unmatched"}


# --------------------------------------------------------------------------- #
# 6. 검토 보류 분석
# --------------------------------------------------------------------------- #
def hold_siblings(key, ctx, limit=3):
    """원본 키의 단어 접두인 DB 제목(기본 게임 후보). 참고용, 매칭에 쓰지 않는다."""
    toks = key.split()
    out = []
    for n in range(len(toks) - 1, 1, -1):
        pre = " ".join(toks[:n])
        for gid in ctx.ext_index.get(pre, ()):
            out.append((gid, ctx.games.meta[gid][0]))
        if len(out) >= limit:
            break
    return out[:limit]


def classify_hold(t, r, ctx):
    gid = r.ids[0]
    db_name, db_rel, _ = ctx.games.meta[gid]
    flags = r.raw_flags
    words = {w for ws in flags.values() for w in ws}
    cats = set(flags)
    hrec = ctx.h.by_appid.get(gid)
    hm = ctx.hmatch[t]
    facts, reasons = [], []
    db_edition = {w for ws in r.db_flags.values() for w in ws if w in EDITION_STRONG}
    raw_edition = {w for w in words if w in EDITION_STRONG}
    same_edition = raw_edition == db_edition
    facts.append(f"양쪽 제목 에디션 표기 {'동일' if same_edition else '다름'}({','.join(sorted(raw_edition)) or '없음'} / {','.join(sorted(db_edition)) or '없음'})")
    hist_same_name = bool(hrec) and mu.extended_key(hrec.name) == r.ext_key
    hist_other_name = bool(hrec) and not hist_same_name
    diff = days_between(hrec.release, parse_date(db_rel)[0]) if hrec else None
    if hrec:
        facts.append(f"과거 데이터에 AppID {gid} 존재: 과거 제목 {hrec.name!r}" + (" (원본 제목과 키 동일)" if hist_same_name else " (키 다름)"))
        if diff is not None:
            facts.append(f"출시일 차 {diff}일")
    else:
        facts.append(f"과거 데이터에 AppID {gid} 없음")
    other_hist = [a for a in hm.ext_ids if a != gid]
    if other_hist:
        facts.append(f"과거 데이터에서 같은 제목 키가 다른 AppID {other_hist} 로 존재")
    db_g = ctx.db_genres.get(gid, set())
    hist_g = set(hrec.genres) if hrec else set()
    soft = bool({g.casefold() for g in db_g | hist_g} & SOFTWARE_GENRES)
    if soft:
        facts.append("장르에 소프트웨어 계열 존재: " + ", ".join(sorted(g for g in db_g | hist_g if g.casefold() in SOFTWARE_GENRES)))
    facts.append("앱 유형(game/dlc/demo/soundtrack) 필드는 어느 데이터에도 없음 -> 유형은 추정")
    strong_ng = sorted(words & NONGAME_STRONG)
    weak_ng = sorted(words & NONGAME_WEAK)
    if r.gate_failed:
        verdict, reasons = "제외 권장", ["숫자/로마숫자/연도 불일치"]
    elif strong_ng or (weak_ng and soft):
        verdict = "제외 권장"
        reasons = [f"비게임/부가 콘텐츠 키워드 {strong_ng or weak_ng}" + (" + 소프트웨어 장르" if soft else "") + " (추정, 앱 유형 미확인)"]
    elif DLC_CAT in cats or weak_ng or other_hist or not same_edition or (words and not words <= EDITION_STRONG):
        verdict = "추가 검토"
        if DLC_CAT in cats:
            reasons.append("DLC/확장팩 키워드(별도 앱일 수 있음)")
        if weak_ng:
            reasons.append(f"앱 유형이 모호한 키워드 {weak_ng}")
        if other_hist:
            reasons.append("과거 데이터에 같은 제목의 다른 AppID 존재")
        if not same_edition:
            reasons.append("에디션 표기 불일치")
        if words and not words <= EDITION_STRONG and not (DLC_CAT in cats or weak_ng):
            reasons.append(f"번들/컬렉션 등 에디션 외 키워드 {sorted(words - EDITION_STRONG)}")
    else:
        verdict = "승인 권장"
        reasons = ["양쪽 제목이 같은 에디션 표기를 포함하고 키가 일치하며 단일 AppID" + ("; 과거 데이터도 같은 제목 키" if hist_same_name else "")]
        if hist_other_name:
            reasons.append("과거 제목은 키가 달라 에디션 표기가 후에 추가되었을 수 있음(추정)")
    return SimpleNamespace(verdict=verdict, reasons="; ".join(reasons), facts="; ".join(facts), gid=gid,
                           db_name=db_name, hist_name=hrec.name if hrec else "", siblings=hold_siblings(r.ext_key, ctx),
                           diff=diff, same_edition=same_edition, hist_same_name=hist_same_name)


# --------------------------------------------------------------------------- #
# 7. 복수 AppID 분석
# --------------------------------------------------------------------------- #
def review_ambiguous(t, r, ctx):
    games, h = ctx.games, ctx.h
    tkey = r.ext_key
    exact_eq = [g for g in r.ids if games.meta[g][0] == t]
    unique_exact = len(exact_eq) == 1
    rows = []
    for gid in r.ids:
        name, rel, price = games.meta[gid]
        hrec = h.by_appid.get(gid)
        dg = ctx.db_genres.get(gid, set())
        hg = set(hrec.genres) if hrec else set()
        score, why = 0, []
        hist_same = bool(hrec) and mu.extended_key(hrec.name) == tkey
        if hist_same:
            score += 2
            why.append("과거 데이터에 같은 AppID+같은 제목 키 존재(+2)")
        elif hrec:
            why.append(f"과거 데이터에 존재하나 제목 키 다름({hrec.name!r})")
        diff = days_between(hrec.release, parse_date(rel)[0]) if hrec else None
        if hrec and diff is not None and diff <= ctx.args.release_tolerance_days:
            score += 1
            why.append(f"과거/현재 출시일 일치(차 {diff}일)(+1: 메타데이터 일관성)")
        grel = genre_relation(genre_set(hg), {g.casefold() for g in dg}) if hrec else "과거 없음"
        if hrec and grel in ("동일", "과거 ⊂ 현재", "현재 ⊂ 과거", "일부 겹침"):
            score += 1
            why.append(f"과거/현재 장르 {grel}(+1)")
        if unique_exact and gid in exact_eq:
            score += 1
            why.append("원본 제목과 DB 제목 문자열이 정확히 동일(후보 중 유일)(+1)")
        soft = bool({g.casefold() for g in dg | hg} & SOFTWARE_GENRES)
        if soft:
            score -= 2
            why.append("소프트웨어 계열 장르(-2: 게임이 아닐 수 있음, 추정)")
        flags = mu.strict_flags(mu.extended_key(name))
        rows.append(SimpleNamespace(gid=gid, name=name, release=rel, price=price, hrec=hrec, db_genres=dg, hist_genres=hg,
                                    score=score, why=why, grel=grel, diff=diff, flags=flags, exact_eq=gid in exact_eq,
                                    basic_eq=iu.normalize_title(name) == iu.normalize_title(t)))
    rows.sort(key=lambda x: (-x.score, x.gid))
    top = rows[0]
    second = rows[1].score if len(rows) > 1 else -99
    if top.score >= 3 and top.score - second >= 2:
        verdict = "유력(추정)"
    elif top.score >= 2 and top.score - second >= 2:
        verdict = "약한 우세(추정)"
    else:
        verdict = "판단 불가"
    for i, x in enumerate(rows, 1):
        x.rank = i
    return SimpleNamespace(rows=rows, verdict=verdict, top=top if verdict != "판단 불가" else None)


# --------------------------------------------------------------------------- #
# 9. 기존 확정 매칭 충돌
# --------------------------------------------------------------------------- #
def conflict_rows(ctx):
    games, h, res, ts = ctx.games, ctx.h, ctx.res, ctx.title_stats
    out = []
    for t, r in res.items():
        if r.gid is None:
            continue
        hm = ctx.hmatch[t]
        G = r.gid
        types = []
        hist_ids = hm.ext_ids
        grec = h.by_appid.get(G)
        if hist_ids and G not in hist_ids:
            types.append("T1 동일 제목이 과거에는 다른 AppID")
        if hist_ids and G in hist_ids and len(hist_ids) > 1:
            types.append("T2 과거 데이터에도 같은 제목의 복수 AppID")
        grel = ""
        if grec and mu.extended_key(grec.name) != r.ext_key:
            code, substantive = name_relation(grec.name, games.meta[G][0])
            if substantive:
                types.append("T3 같은 AppID 의 과거 제목이 실질적으로 다름(명칭 변경 또는 다른 게임)")
                grel = code
        db_rel = parse_date(games.meta[G][1])[0]
        gap = None
        if types and "T1" in types[0]:
            years = [h.by_appid[a].release.year for a in hist_ids if h.by_appid[a].release]
            if years and db_rel:
                gap = abs(db_rel.year - min(years))
            remake_words = any(w in (mu.strict_flags(mu.extended_key(games.meta[G][0])).get(EDITION_CAT, [])) for w in ("remake", "remaster", "remastered"))
            if (gap is not None and gap >= REMAKE_YEAR_GAP) or remake_words:
                types.append("T4 원작-리메이크/리마스터 혼동 가능성(추정)")
        if not types:
            continue
        if types[0].startswith("T1") and grec and mu.extended_key(grec.name) != r.ext_key:
            sev = "높음(추정): 과거에 두 AppID 가 서로 다른 게임으로 공존"
        elif types[0].startswith("T1"):
            sev = "중간(추정)"
        else:
            sev = "낮음(정보)"
        st = ts[t]
        out.append({
            "raw_title": t, "baseline_status": r.status, "baseline_game_id": G, "current_db_name": games.meta[G][0],
            "current_release_date": games.meta[G][1], "historical_ids_same_title": "|".join(map(str, hist_ids)),
            "historical_names_same_title": " ; ".join(f"{a}:{h.by_appid[a].name}" for a in hist_ids),
            "historical_release_dates_same_title": " ; ".join(f"{a}:{h.by_appid[a].release_raw}" for a in hist_ids),
            "baseline_gid_in_historical": int(grec is not None), "historical_name_of_baseline_gid": grec.name if grec else "",
            "rename_relation": grel, "release_year_gap": gap if gap is not None else "",
            "conflict_types": " | ".join(types), "severity_estimated": sev,
            "n_users": st.users, "n_played_users": st.played, "total_play_hours": iu.hours_out(st.hours),
            "note": "기존 확정 매칭은 수정하지 않음. 별도 검토 목록",
        })
    out.sort(key=lambda r: (-float(r["total_play_hours"]), r["raw_title"]))
    return out


CONFLICT_FIELDS = ["raw_title", "baseline_status", "baseline_game_id", "current_db_name", "current_release_date",
                   "historical_ids_same_title", "historical_names_same_title", "historical_release_dates_same_title",
                   "baseline_gid_in_historical", "historical_name_of_baseline_gid", "rename_relation",
                   "release_year_gap", "conflict_types", "severity_estimated", "n_users", "n_played_users",
                   "total_play_hours", "note"]


# --------------------------------------------------------------------------- #
# 8. 주요 게임 특별 점검
# --------------------------------------------------------------------------- #
def keyword_search(items, key, limit):
    """items: [(key, payload)] -> key 와 같은 항목 + 단어 경계로 key 를 포함한 항목 (사람이 읽는 참고, 매칭 아님)."""
    padded = f" {key} "
    eq = [(k, p) for k, p in items if k == key]
    inc = sorted(((k, p) for k, p in items if k != key and padded in f" {k} "), key=lambda kp: (len(kp[0]), kp[0]))
    return eq, inc[:limit]


def section_special(rep, ctx):
    games, h, res = ctx.games, ctx.h, ctx.res
    rep.section("8. 주요 미매칭 게임 특별 점검")
    rep.add("[확인된 사실] 파일에서 직접 조회한 값. [가설] 외부 지식에 기반한 설명은 '가설'로 표기.")
    rep.add("부분 문자열 검색은 사람이 읽는 참고 목록이며 매칭 근거로 쓰지 않았다. 멀티플레이 전용 AppID 와 싱글 AppID 는 임의로 통합하지 않는다.")
    hist_items = [(mu.extended_key(r.name), r) for r in h.valid]
    db_items = list(ctx.ext_index.items())
    hist_items = [(k, r) for k, r in hist_items if k]
    user_items = [(r.ext_key, t) for t, r in res.items() if r.ext_key]
    for label in SPECIAL_LABELS:
        key = mu.extended_key(label)
        rep.sub(f"{label}  (확장 정규화 키 {key!r})")
        ue, ui = keyword_search(user_items, key, 6)
        for k, t in ue + ui:
            r, st = res[t], ctx.title_stats[t]
            v3 = ctx.v3_status.get(t, "")
            rep.add(f"  [사용자 제목{'(키 일치)' if k == key else '(포함)'}] {t!r}: 기준선 {r.status}"
                    f"{' → AppID ' + str(r.gid) if r.gid else ''} / v3 {v3} / 사용자 {fmt_int(st.users)}, {fnum(float(st.hours))}h")
        if not (ue or ui):
            rep.add("  [사용자 제목] 해당 키를 가진 제목이 없음")
        he, hi = keyword_search(hist_items, key, 6)
        for k, r in he + hi:
            in_db = games.meta.get(r.appid)
            rep.add(f"  [과거 데이터{'(키 일치)' if k == key else '(포함)'}] AppID {r.appid} {r.name!r} 출시 {r.release_raw}"
                    f" / 기존 DB: {('존재 ' + repr(in_db[0]) + ' 출시 ' + in_db[1]) if in_db else '없음'}")
        if not (he or hi):
            rep.add("  [과거 데이터] 해당 키를 가진 제목 없음")
        de, di = keyword_search(db_items, key, 6)
        for k, ids in de + di:
            for g in ids[:4]:
                rep.add(f"  [기존 DB{'(키 일치)' if k == key else '(포함)'}] AppID {g} {games.meta[g][0]!r} 출시 {games.meta[g][1]}")
        if not (de or di):
            rep.add("  [기존 DB] 해당 키를 가진 제목 없음")
    rep.sub(f"Counter-Strike Global Offensive: AppID {CSGO_APPID} 직접 조회")
    hr, dbm = h.by_appid.get(CSGO_APPID), games.meta.get(CSGO_APPID)
    rep.add(f"  [확인된 사실] 과거 데이터 AppID {CSGO_APPID}: " + (f"{hr.name!r}, 출시 {hr.release_raw}, 장르 {';'.join(hr.genres)}" if hr else "없음"))
    rep.add(f"  [확인된 사실] 기존 game.csv AppID {CSGO_APPID}: " + (f"{dbm[0]!r}, 출시 {dbm[1]}" if dbm else "없음"))
    t = "Counter-Strike Global Offensive"
    if t in res:
        rep.add(f"  [확인된 사실] 사용자 제목 {t!r}: 기준선 {res[t].status}, 과거 제목 매칭 단계 {ctx.hmatch[t].stage or '없음'} -> {list(ctx.hmatch[t].ids)}, v3 상태 {ctx.v3_status.get(t, '')}")
    rep.add("  [가설: 외부 지식] AppID 730 은 Counter-Strike: Global Offensive 였고 이후 같은 AppID 가 Counter-Strike 2 로 이름이 바뀐 것으로 알려져 있다.")
    rep.add("     파일 근거: 과거 제목이 사용자 제목과 일치하고, 같은 AppID 가 기존 DB 에 다른 제목으로 존재하며 출시일이 일치하는지 위 값으로 확인할 수 있다.")
    rep.add("     단, 현재 DB 제목에 숫자(2)가 추가되어 자동 확정하지 않고 검토 대상으로 유지한다. (동일 AppID 업그레이드인지 별개 게임인지는 파일만으로 증명되지 않음)")


# --------------------------------------------------------------------------- #
# 10. 누락 게임
# --------------------------------------------------------------------------- #
def missing_game_rows(ctx):
    h, games = ctx.h, ctx.games
    by_gid = defaultdict(list)
    for t, st in ctx.hstat.items():
        if st.status == "B":
            by_gid[st.H].append(t)
    users_by_gid = defaultdict(set)
    title_gid = {t: st.H for t, st in ctx.hstat.items() if st.status == "B"}
    for (uid, title), c in ctx.combos.items():
        gid = title_gid.get(title)
        if gid is not None:
            users_by_gid[gid].add(uid)
    known = {k: {n.casefold() for n in v} for k, v in (("g", ctx.db_genre_names), ("t", ctx.db_tag_names), ("c", ctx.db_category_names))}
    rows = []
    for gid, titles in by_gid.items():
        r = h.by_appid[gid]
        ts = [ctx.title_stats[t] for t in titles]
        present, missing = ["game_id", "game_name"], []
        (present if r.release else missing).append("release_date")
        (present if r.price is not None else missing).append("price")
        missing.append("header_image(원천 없음)")
        (present if r.avg is not None else missing).append("avg_playtime(단위 미확인)")
        new_g = [x for x in r.genres if x.casefold() not in known["g"]]
        new_t = [x for x in r.tags if x.casefold() not in known["t"]]
        new_c = [x for x in r.categories if x.casefold() not in known["c"]]
        rows.append({
            "game_id": gid, "game_name": r.name, "release_date": r.release_raw, "price(currency_unverified)": r.price_raw,
            "header_image": "", "avg_playtime(unit_unverified)": r.avg_raw, "genres": ";".join(r.genres),
            "tags(steamspy_tags)": ";".join(r.tags), "categories": ";".join(r.categories),
            "data_source": f"{h.path.name} line {r.line}", "mapped_user_titles": " ; ".join(sorted(titles)),
            "n_users": len(users_by_gid[gid]), "n_user_game_combos": sum(s.users for s in ts),
            "n_played_combos": sum(s.played for s in ts), "total_play_hours": iu.hours_out(sum((s.hours for s in ts), Decimal(0))),
            "schema_fields_present": ",".join(present), "schema_fields_missing_or_unverified": ",".join(missing),
            "name_length_ok": int(len(r.name) <= ctx.limits.name_len),
            "new_genre_names": ";".join(new_g), "new_tag_names": ";".join(new_t), "new_category_names": ";".join(new_c),
            "evidence_note": "과거 제목 일치만 근거(추정). 실제 추가/적재하지 않음",
        })
    rows.sort(key=lambda x: (-x["total_play_hours"], x["game_id"]))
    return rows


MISSING_FIELDS = ["game_id", "game_name", "release_date", "price(currency_unverified)", "header_image",
                  "avg_playtime(unit_unverified)", "genres", "tags(steamspy_tags)", "categories", "data_source",
                  "mapped_user_titles", "n_users", "n_user_game_combos", "n_played_combos", "total_play_hours",
                  "schema_fields_present", "schema_fields_missing_or_unverified", "name_length_ok", "new_genre_names",
                  "new_tag_names", "new_category_names", "evidence_note"]


def section_missing(rep, ctx, rows):
    rep.section("10. 누락 게임 메타데이터 분석 (과거 데이터에서 매칭되었으나 기존 game.csv 에 AppID 없음)")
    n = len(rows)
    rep.add(f"대상 AppID {fmt_int(n)}개 (연결된 사용자 제목 {fmt_int(sum(1 for s in ctx.hstat.values() if s.status == 'B'))}개). 실제 추가/적재는 하지 않았다.")
    if not rows:
        return
    rep.add(f"관련 사용자-게임 조합 {fmt_int(sum(r['n_user_game_combos'] for r in rows))}, 총 플레이 시간 {fnum(sum(r['total_play_hours'] for r in rows))}h")
    rep.sub("기존 스키마 필수/선택 필드 충족도")
    for label, cond in (("game_id/game_name (NOT NULL)", lambda r: True), ("release_date", lambda r: bool(r["release_date"]) and "release_date" in r["schema_fields_present"]),
                        ("price (통화 미확인)", lambda r: "price" in r["schema_fields_present"]),
                        ("header_image", lambda r: False), ("avg_playtime (단위 미확인)", lambda r: "avg_playtime" in r["schema_fields_present"]),
                        ("장르 1개 이상", lambda r: bool(r["genres"])), ("태그 1개 이상", lambda r: bool(r["tags(steamspy_tags)"])),
                        ("카테고리 1개 이상", lambda r: bool(r["categories"]))):
        k = sum(1 for r in rows if cond(r))
        rep.add(f"  {label:<32}: {fmt_int(k):>6} / {fmt_int(n)} ({pct(k, n)})")
    rep.add("  없는 값(header_image 등)은 임의로 생성하지 않았다. 가격 통화/평균 플레이 시간 단위는 미확인으로 유지.")
    for key, label in (("new_genre_names", "장르"), ("new_tag_names", "태그"), ("new_category_names", "카테고리")):
        cnt = Counter(x for r in rows for x in r[key].split(";") if x)
        rep.add(f"  기존 {label} 테이블에 없는 신규 이름: {fmt_int(len(cnt))}개 " + (", ".join(f"{k}({v})" for k, v in cnt.most_common(10))))
    rep.sub("플레이 시간 상위 10")
    for r in rows[:10]:
        rep.add(f"  AppID {r['game_id']} {r['game_name']!r} 출시 {r['release_date']} / 사용자 {fmt_int(r['n_users'])} / {fnum(r['total_play_hours'])}h / 제목 {r['mapped_user_titles'][:80]}")


# --------------------------------------------------------------------------- #
# 11. 시나리오
# --------------------------------------------------------------------------- #
def scenario_row(name, desc, note, ev, ctx, base_ev, added):
    tot, nt = ctx.totals, len(ctx.title_stats)
    row = {
        "scenario": name, "description": desc, "result_nature": note, "added_titles_vs_previous": added,
        "titles_matched": ev.titles, "title_match_rate": round(ev.titles / nt, 6),
        "rows_retained": ev.rows, "row_retention": round(ev.rows / tot.rows, 6),
        "combos_retained": ev.combos, "combo_retention": round(ev.combos / tot.combos, 6),
        "pairs_after_appid_merge": ev.pairs, "pairs_ratio_vs_combos": round(ev.pairs / tot.combos, 6),
        "play_hours_sum_policy": iu.hours_out(ev.hours), "playtime_retention_sum_policy": round(float(ev.hours / tot.hours), 6),
        "play_hours_max_policy_by_appid": iu.hours_out(ev.hours_max_policy),
        "playtime_retention_max_policy": round(float(ev.hours_max_policy / tot.hours), 6),
        "users_retained": ev.users_after, "users_all_records_missing": ev.lost_users,
        "users_owned_ge5": ev.cond["owned"], "users_played_ge3": ev.cond["played"], "users_hours_ge10": ev.cond["hours"],
        "users_all_three": ev.cond["all"],
    }
    row["delta_title_rate_pp_vs_A"] = round((row["title_match_rate"] - round(base_ev.titles / nt, 6)) * 100, 4)
    row["delta_playtime_pp_vs_A"] = round((row["playtime_retention_sum_policy"] - round(float(base_ev.hours / tot.hours), 6)) * 100, 4)
    row["delta_users_all_three_vs_A"] = ev.cond["all"] - base_ev.cond["all"]
    return row


SCENARIO_FIELDS = ["scenario", "description", "result_nature", "added_titles_vs_previous", "titles_matched",
                   "title_match_rate", "rows_retained", "row_retention", "combos_retained", "combo_retention",
                   "pairs_after_appid_merge", "pairs_ratio_vs_combos", "play_hours_sum_policy",
                   "playtime_retention_sum_policy", "play_hours_max_policy_by_appid", "playtime_retention_max_policy",
                   "users_retained", "users_all_records_missing", "users_owned_ge5", "users_played_ge3",
                   "users_hours_ge10", "users_all_three", "delta_title_rate_pp_vs_A", "delta_playtime_pp_vs_A",
                   "delta_users_all_three_vs_A"]


def section_scenarios(rep, ctx):
    rep.section("11. 매칭 개선 효과 시나리오 (B~D 는 검토용 잠재 개선, 확정 성과 아님)")
    tot = ctx.totals
    rep.add(f"전체: 제목 {fmt_int(len(ctx.title_stats))}, 레코드 {fmt_int(tot.rows)}, 조합 {fmt_int(tot.combos)}, 플레이 시간 {fnum(float(tot.hours))}h (중복 play 최댓값 정책 동일)")
    names = [r["scenario"] for r in ctx.scenario_rows]
    rep.add(f"  {'지표':<40}" + "".join(f"{n:>16}" for n in names))

    def line(label, key, fmt):
        rep.add(f"  {label:<40}" + "".join(f"{fmt(r[key]):>16}" for r in ctx.scenario_rows))

    line("매칭 제목 수", "titles_matched", fmt_int)
    line("고유 게임 제목 매칭률", "title_match_rate", mu.ratio_fmt)
    line("행동 레코드 보존율", "row_retention", mu.ratio_fmt)
    line("사용자-게임 관계 보존율", "combo_retention", mu.ratio_fmt)
    line("AppID 통합 후 사용자-게임 관계 수", "pairs_after_appid_merge", fmt_int)
    line("플레이 시간 보존율(합산)", "playtime_retention_sum_policy", mu.ratio_fmt)
    line("플레이 시간 보존율(AppID 통합 최댓값)", "playtime_retention_max_policy", mu.ratio_fmt)
    line("보존된 사용자 수", "users_retained", fmt_int)
    line("게임 기록 전부 누락 사용자", "users_all_records_missing", fmt_int)
    line(f"보유 게임 {iu.MIN_OWNED}개 이상 사용자", "users_owned_ge5", fmt_int)
    line(f"플레이 게임 {iu.MIN_PLAYED}개 이상 사용자", "users_played_ge3", fmt_int)
    line(f"총 플레이 {iu.MIN_HOURS}시간 이상 사용자", "users_hours_ge10", fmt_int)
    line("세 조건 모두 충족 사용자", "users_all_three", fmt_int)
    rep.add("  시나리오 정의:")
    for r in ctx.scenario_rows:
        rep.add(f"    {r['scenario']}: {r['description']} [{r['result_nature']}]")
    rep.sub("이중 집계 검증")
    for line_ in ctx.scenario_checks:
        rep.add("  " + line_)


# --------------------------------------------------------------------------- #
# 12. 남은 수동 매핑
# --------------------------------------------------------------------------- #
def remaining_info(t, ctx):
    r, hm, st = ctx.res[t], ctx.hmatch[t], ctx.hstat.get(t)
    games = ctx.games
    cands = ctx.prior_cands.get(t, [])
    db_c = mu.cand_text(cands[:3], games) if cands else ""
    if r.status in ("ambiguous", "ambiguous_extended"):
        kind = "기존 복수 AppID(미선정)"
        h_c = "|".join(map(str, hm.ext_ids))
        db_c = mu.id_list_text(r.ids[:5], games)
        cause = "추정: 같은 제목 키를 공유하는 복수 AppID 를 근거 부족으로 선택하지 못함"
        ext = "부분(후보 선택용 확인 필요)"
    elif r.status == "review_hold":
        kind = "기존 검토 보류(승인 권장 아님)"
        h_c = "|".join(map(str, hm.ext_ids))
        db_c = mu.id_list_text(r.ids, games)
        cause = "추정: " + (ctx.holds[t].reasons if t in ctx.holds else r.hold_reason)
        ext = "아니오(내부 검토 가능)" if ctx.holds[t].verdict == "추가 검토" else "아니오(제외 판단)"
    else:
        kind = {"A": "과거 후보(DB 존재)", "B": "과거 후보(DB 없음)", "C": "과거 복수 AppID", "D": "과거-현재 후보 충돌", "E": "후보 없음"}[st.status]
        h_c = "|".join(map(str, hm.ids))
        flags = iu.keyword_flags(t)
        if st.status == "E":
            cause = mu.estimate_cause(cands, flags, r.ext_key) if cands else "추정: 기존 DB/과거 데이터 모두 후보 없음(명칭 변경·비게임·DB 누락 가능, 원인 미확정)"
            ext = "예(내부 데이터로 후보 없음)" if not cands else "부분(약한 후보만 존재)"
        else:
            cause = "추정: " + st.note
            ext = "부분(후보 확인 필요)"
    return SimpleNamespace(kind=kind, hist_cands=h_c, db_cands=db_c, cause=cause, external=ext)


def section_remaining(rep, ctx):
    ts, tot = ctx.title_stats, ctx.totals
    rep.section("12. 남은 수동 매핑 대상 (과거 데이터 활용 이후에도 시나리오 D 에 포함되지 않는 제목)")
    rem = ctx.remaining
    hrs = sum((ts[t].hours for t in rem), Decimal(0))
    rep.add(f"대상 {fmt_int(len(rem))}개 / 플레이 시간 {fnum(float(hrs))}h ({pct(float(hrs), float(tot.hours))}) / 조합 {fmt_int(sum(ts[t].users for t in rem))}")
    rep.add("[확인된 사실] 수치/후보 목록. [추정] 원인, 외부 조사 필요 여부, 우선순위는 휴리스틱이며 외부 AppID 조사는 이 스크립트에서 수행하지 않는다(인터넷 미사용).")

    def block(title, key_fn):
        rep.sub(title)
        for i, t in enumerate(sorted(rem, key=key_fn)[:TOP_REMAIN], 1):
            info, st = ctx.rem_info[t], ts[t]
            rep.add(f"  {i:>2}. {t!r} | 사용자 {fmt_int(st.users)} / 플레이어 {fmt_int(st.played)} / {fnum(float(st.hours))}h | 우선순위 {ctx.prio[t]} | {info.kind}")
            rep.add(f"       기존 DB 후보: {info.db_cands or '없음'}")
            rep.add(f"       과거 데이터 후보 AppID: {info.hist_cands or '없음'}")
            rep.add(f"       {info.cause} | 외부 AppID 조사 필요: {info.external}")

    block(f"플레이 시간 상위 {TOP_REMAIN}", lambda t: (-ts[t].hours, -ts[t].users, t))
    block(f"사용자 수 상위 {TOP_REMAIN}", lambda t: (-ts[t].users, -ts[t].hours, t))
    rep.sub("추가 해결 시 이론적 개선 상한 (상위 N개가 모두 정확히 매칭된다고 가정, 플레이 시간 순)")
    d = ctx.ev["D"]
    base = float(d.hours / tot.hours)
    rep.add(f"  현재(시나리오 D, 잠재 포함) 플레이 시간 보존율 {mu.ratio_fmt(base)}, 확정(A) {mu.ratio_fmt(float(ctx.ev['A'].hours / tot.hours))}")
    order = sorted(rem, key=lambda t: (-ts[t].hours, -ts[t].users, t))
    for n in UPPER_NS:
        sel = order[:n]
        h_ = sum((ts[t].hours for t in sel), Decimal(0))
        new = float((d.hours + h_) / tot.hours)
        rep.add(f"    상위 {n:>2}개: +{fnum(float(h_))}h -> {mu.ratio_fmt(new)} (+{(new - base) * 100:.2f}%p), 조합 보존율 {mu.ratio_fmt((d.combos + sum(ts[t].users for t in sel)) / tot.combos)}")
    kinds = Counter(ctx.rem_info[t].kind for t in rem)
    rep.sub("남은 제목 유형 분포")
    for k, n in kinds.most_common():
        rep.add(f"  {k}: {fmt_int(n)}")
    need = Counter(ctx.rem_info[t].external.split("(")[0] for t in rem)
    rep.add("  외부 AppID 조사 필요 여부(추정): " + ", ".join(f"{k}={fmt_int(v)}" for k, v in need.most_common()))


# --------------------------------------------------------------------------- #
# 보고서 본문 섹션
# --------------------------------------------------------------------------- #
def section_intro(rep, ctx, args):
    rep.add("SteamMate 과거 게임 데이터 활용 추가 매칭 분석 보고서 (후보 제시용, 데이터 변경 없음)")
    rep.section("1. 입력 및 기준선 재현")
    rep.add(f"실행 시각: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    if ctx.hist_path_note:
        rep.add(f"[주의] {ctx.hist_path_note}")
    rep.add(f"사용자 {fmt_int(len(ctx.base_eval.cov))}명 / 고유 제목 {fmt_int(len(ctx.title_stats))}개 / 사용자-게임 조합 {fmt_int(len(ctx.combos))}개")
    c = Counter(r.status for r in ctx.res.values())
    rep.add("기준선(match_users 규칙 재계산): " + ", ".join(f"{k}={fmt_int(v)}" for k, v in sorted(c.items())))
    conf = sum(c[k] for k in ("exact", "normalized", "extended"))
    rep.add(f"  확정 {fmt_int(conf)} ({pct(conf, len(ctx.res))}), 검토 보류 {fmt_int(c['review_hold'])}, 복수 후보 {fmt_int(c['ambiguous'] + c['ambiguous_extended'])}, 미매칭 {fmt_int(c['unmatched'])}")
    a = ctx.ev["A"]
    rep.add(f"  사용자-게임 관계 보존율 {mu.ratio_fmt(a.combos / ctx.totals.combos)}, 플레이 시간 보존율 {mu.ratio_fmt(float(a.hours / ctx.totals.hours))}, 세 조건 충족 사용자 {fmt_int(a.cond['all'])}")
    if ctx.prior_v2 is None:
        rep.add("  game_title_mapping_v2.csv 없음 -> 대조 생략")
    else:
        diffs = [t for t, r in ctx.res.items() if ctx.prior_v2.get(t, ("<없음>", ""))[0] != r.status or str(ctx.prior_v2.get(t, ("", ""))[1]) != (str(r.gid) if r.gid is not None else "")]
        rep.add(f"  game_title_mapping_v2.csv 대조: 상태/AppID 불일치 {len(diffs)}건" + (" -> 기준선 일치" if not diffs else " ! 입력 파일이 달라졌는지 확인"))
        for t in diffs[:5]:
            rep.add(f"    {t!r}: v2 {ctx.prior_v2.get(t)} / 재계산 {ctx.res[t].status}, {ctx.res[t].gid}")
    rep.add("기존 매칭 결과는 덮어쓰지 않았다. 이 보고서의 모든 신규 결과는 별도 후보 목록이다.")
    rep.add(f"과거 데이터: {ctx.h.path} (유효 {fmt_int(len(ctx.h.valid))}행, AppID {fmt_int(len(ctx.h.by_appid))}개). 자체 검증은 historical_dataset_profile.txt 참조.")


def section_hist_match(rep, ctx):
    rep.section("5. 과거 게임 제목 기반 추가 매칭 (기존 미매칭 제목 대상)")
    targets = [t for t, r in ctx.res.items() if r.status == "unmatched"]
    c = Counter(ctx.hstat[t].status for t in targets)
    n = len(targets)
    rep.add("매칭 순서: 완전 일치 -> 기본 정규화 -> 확장 정규화 (match_users.extended_key 규칙 그대로). 유사 문자열/부분 포함은 사용하지 않음.")
    rep.add("분류는 '후보 분류'이며 확정 매칭이 아니다. 과거 제목 일치만으로는 동일 게임 증명이 되지 않는다.")
    rep.add(f"대상 미매칭 제목 {fmt_int(n)}개")
    ts, tot = ctx.title_stats, ctx.totals
    rep.add(f"  {'상태':<32}{'제목':>8}{'비율':>9}{'레코드':>10}{'조합':>10}{'플레이 시간(h)':>16}{'시간 비율':>10}")
    for s in "ABCDE":
        ts_ = [t for t in targets if ctx.hstat[t].status == s]
        rows = sum(ts[t].rows for t in ts_)
        comb = sum(ts[t].users for t in ts_)
        hrs = sum((ts[t].hours for t in ts_), Decimal(0))
        rep.add(f"  {s}. {STATUS_NAMES[s]:<28}{fmt_int(len(ts_)):>8}{pct(len(ts_), n):>9}{fmt_int(rows):>10}{fmt_int(comb):>10}{fnum(float(hrs)):>16}{pct(float(hrs), float(tot.hours)):>10}")
    stages = Counter(ctx.hmatch[t].stage or "없음" for t in targets)
    rep.add("  과거 매칭 단계 분포: " + ", ".join(f"{k}={fmt_int(v)}" for k, v in stages.most_common()))
    a = [t for t in targets if ctx.hstat[t].status == "A"]
    g = Counter(ctx.hstat[t].ev.grade for t in a)
    rep.sub("A. historical_existing_appid 근거 등급 (추정, 출시일 허용 오차 %d일)" % ctx.args.release_tolerance_days)
    for k, v in g.most_common():
        rep.add(f"  {k}: {fmt_int(v)}")
    rel = Counter(ctx.hstat[t].ev.relation for t in a)
    rep.add("  과거-현재 제목 관계: " + ", ".join(f"{k}={fmt_int(v)}" for k, v in rel.most_common()))
    for t in sorted(a, key=lambda t: -ts[t].hours)[:15]:
        st = ctx.hstat[t]
        rep.add(f"   - {t!r} -> AppID {st.H} (현재 DB {ctx.games.meta[st.H][0]!r}) [{st.ev.grade}] 사용자 {fmt_int(ts[t].users)}, {fnum(float(ts[t].hours))}h")
    for s, title in (("B", "B. historical_missing_appid 상위"), ("C", "C. historical_ambiguous 상위"), ("D", "D. historical_conflict 상위")):
        lst = sorted((t for t in targets if ctx.hstat[t].status == s), key=lambda t: -ts[t].hours)
        rep.sub(title + f" (총 {fmt_int(len(lst))}개)")
        for t in lst[:10]:
            st = ctx.hstat[t]
            rep.add(f"   - {t!r}: {st.note} | 사용자 {fmt_int(ts[t].users)}, {fnum(float(ts[t].hours))}h")
    rep.add("  C/D 는 자동 연결하지 않으며 검토 대상으로 유지한다.")


def section_holds(rep, ctx):
    rep.section("6. 기존 검토 보류 분석")
    holds = ctx.holds
    rep.add(f"대상 {fmt_int(len(holds))}개. 앱 유형(게임/DLC/데모/사운드트랙) 필드가 어느 데이터에도 없으므로 유형은 모두 '추정'이며 자동 확정하지 않는다.")
    rep.add("분류 정의: 승인 권장=양쪽 제목이 같은 에디션 표기를 갖고 키 일치·단일 AppID·비게임 신호 없음 / 추가 검토=DLC·모호 키워드·번들·불일치 등 / 제외 권장=사운드트랙·데모·SDK 등 비게임 부가물로 추정(매칭 자체는 제목상 일치).")
    rep.add("에디션이라는 단어만으로 제외하지 않는다.")
    c = Counter(v.verdict for v in holds.values())
    ts = ctx.title_stats
    for v, n in c.most_common():
        hrs = sum((ts[t].hours for t, x in holds.items() if x.verdict == v), Decimal(0))
        rep.add(f"  {v}: {fmt_int(n)}개 / 플레이 시간 {fnum(float(hrs))}h")
    same = sum(1 for x in holds.values() if x.same_edition)
    hist = sum(1 for x in holds.values() if x.hist_name)
    hist_same = sum(1 for x in holds.values() if x.hist_same_name)
    rep.add(f"  양쪽 제목 에디션 표기 동일: {fmt_int(same)} / 과거 데이터에 같은 AppID 존재: {fmt_int(hist)} (과거 제목 키까지 동일 {fmt_int(hist_same)})")
    for v in ("승인 권장", "추가 검토", "제외 권장"):
        lst = sorted((t for t, x in holds.items() if x.verdict == v), key=lambda t: -ts[t].hours)
        rep.sub(f"{v} 상위 10")
        for t in lst[:10]:
            x = holds[t]
            rep.add(f"   - {t!r} -> AppID {x.gid} {x.db_name!r} | {fnum(float(ts[t].hours))}h | {x.reasons}")


def section_ambiguous(rep, ctx):
    rep.section("7. 기존 복수 AppID 후보 분석")
    amb = ctx.amb
    rep.add(f"대상 {fmt_int(len(amb))}개 제목 / 후보 AppID 총 {fmt_int(sum(len(a.rows) for a in amb.values()))}개")
    rep.add("점수는 선택 확정이 아니라 검토 보조용이다. AppID 크기·출시일 빠름은 점수에 쓰지 않았고, 과거 데이터에 후보가 하나만 있다는 사실만으로 확정하지 않는다.")
    rep.add("점수: 과거 동일 AppID+동일 제목 키 +2, 과거/현재 출시일 일치 +1, 장르 일관 +1, 원본 문자열 정확 일치(유일) +1, 소프트웨어 장르 -2. 유력=최고 3점 이상&2점 차, 약한 우세=2점 이상&2점 차.")
    c = Counter(a.verdict for a in amb.values())
    ts = ctx.title_stats
    for v, n in c.most_common():
        hrs = sum((ts[t].hours for t, a in amb.items() if a.verdict == v), Decimal(0))
        rep.add(f"  {v}: {fmt_int(n)}개 / 플레이 시간 {fnum(float(hrs))}h")
    in_hist = Counter(sum(1 for x in a.rows if x.hrec) for a in amb.values())
    rep.add("  과거 데이터에 존재하는 후보 수 분포: " + ", ".join(f"{k}개={fmt_int(v)}제목" for k, v in sorted(in_hist.items())))
    rep.sub("유력/약한 우세 후보 (플레이 시간 상위 20)")
    shown = sorted((t for t, a in amb.items() if a.top), key=lambda t: -ts[t].hours)[:20]
    for t in shown:
        a = amb[t]
        rep.add(f"   - {t!r} [{a.verdict}] -> AppID {a.top.gid} {a.top.name!r} (점수 {a.top.score}) | {fnum(float(ts[t].hours))}h")
        rep.add(f"       근거: {'; '.join(a.top.why)}")
        others = [f"{x.gid}({x.score})" for x in a.rows[1:4]]
        rep.add(f"       다른 후보: {', '.join(others)}")
    rep.sub("판단 불가 (플레이 시간 상위 10)")
    for t in sorted((t for t, a in amb.items() if not a.top), key=lambda t: -ts[t].hours)[:10]:
        a = amb[t]
        rep.add(f"   - {t!r}: 후보 " + ", ".join(f"{x.gid}({x.score})" for x in a.rows[:5]) + f" | {fnum(float(ts[t].hours))}h")


def section_conflicts(rep, ctx):
    rep.section("9. 기존 확정 매칭 충돌 검사 (기존 매칭은 수정하지 않음)")
    rows = ctx.conflicts
    conf_n = sum(1 for r in ctx.res.values() if r.gid is not None)
    rep.add(f"기존 확정 {fmt_int(conf_n)}개 중 충돌 후보 {fmt_int(len(rows))}개 (historical_match_conflicts.csv)")
    kinds = Counter(k.split(" ")[0] for r in rows for k in r["conflict_types"].split(" | "))
    rep.add("유형: " + ", ".join(f"{k}={fmt_int(v)}" for k, v in sorted(kinds.items())))
    rep.add("  T1 동일 제목이 과거에는 다른 AppID / T2 과거에도 복수 AppID / T3 같은 AppID 의 과거 제목이 실질적으로 다름 / T4 원작-리메이크 혼동 가능성(추정)")
    sev = Counter(r["severity_estimated"].split("(")[0] for r in rows)
    rep.add("추정 심각도: " + ", ".join(f"{k}={fmt_int(v)}" for k, v in sev.most_common()))
    for r in [x for x in rows if x["severity_estimated"].startswith(("높음", "중간"))][:20]:
        rep.add(f"   - {r['raw_title']!r}: 현재 {r['baseline_game_id']} {r['current_db_name']!r} / 과거 {r['historical_names_same_title'] or '-'} [{r['conflict_types']}] {fnum(r['total_play_hours'])}h")


def section_final(rep, ctx):
    rep.section("14. 종합 요약")
    ev, tot, ts = ctx.ev, ctx.totals, ctx.title_stats
    nt = len(ts)
    t_all = [t for t, r in ctx.res.items() if r.status == "unmatched"]
    c = Counter(ctx.hstat[t].status for t in t_all)
    a_titles = [t for t in t_all if ctx.hstat[t].status == "A"]
    b_titles = [t for t in t_all if ctx.hstat[t].status == "B"]
    miss = ctx.missing_rows
    rep.add(f"- 과거 데이터셋의 도움: 기존 미매칭 {fmt_int(len(t_all))}개 중 과거 제목에서 고유 후보를 찾은 것 A={fmt_int(c['A'])}(기존 DB 존재), B={fmt_int(c['B'])}(DB 없음), 복수 C={fmt_int(c['C'])}, 충돌 D={fmt_int(c['D'])}, 후보 없음 E={fmt_int(c['E'])}.")
    rep.add(f"- 기존 DB 에 누락된 게임: 과거 데이터에만 있는 AppID {fmt_int(len(ctx.cmp.hist_only))}개 중 사용자 제목과 연결된 것 {fmt_int(len(miss))}개 (실제 추가하지 않음).")
    for s, label in (("A", "A(확정)"), ("B", "B"), ("C", "C"), ("D", "D")):
        e = ev[s]
        rep.add(f"- 시나리오 {label}: 제목 {pct(e.titles, nt)}, 레코드 {mu.ratio_fmt(e.rows / tot.rows)}, 조합 {mu.ratio_fmt(e.combos / tot.combos)}, 플레이 시간 {mu.ratio_fmt(float(e.hours / tot.hours))}, 세 조건 충족 {fmt_int(e.cond['all'])}명.")
    gain = (float(ev["D"].hours / tot.hours) - float(ev["A"].hours / tot.hours)) * 100
    rep.add(f"- 개선 가능 폭(잠재, 검토 후에만 확정 가능): 플레이 시간 보존율 최대 +{gain:.2f}%p (A -> D), 세 조건 충족 사용자 +{fmt_int(ev['D'].cond['all'] - ev['A'].cond['all'])}명.")
    rem = ctx.remaining
    hrs = sum((ts[t].hours for t in rem), Decimal(0))
    rep.add(f"- 남은 수동 작업: 시나리오 D 이후에도 {fmt_int(len(rem))}개 제목(플레이 시간 {pct(float(hrs), float(tot.hours))}). 검토 대기 후보: A {fmt_int(len(a_titles))}, B {fmt_int(len(b_titles))}, 보류 {fmt_int(len(ctx.holds))}, 복수 {fmt_int(len(ctx.amb))}.")
    rep.add("- 주의: 모든 신규 후보는 확정이 아니며, 가격 통화·평균 플레이 시간 단위·데이터 출처/라이선스는 미확인이다. 사용자 ID 는 steam_id 로 확정되지 않았다.")


# --------------------------------------------------------------------------- #
# 메인
# --------------------------------------------------------------------------- #
def parse_args():
    ap = argparse.ArgumentParser(description="과거 Steam 게임 데이터를 활용한 추가 제목 매칭 분석 (읽기 전용)")
    ap.add_argument("--historical", type=Path, default=None, help="과거 steam.csv (기본: data/raw/historical/steam.csv, 없으면 data/historical/steam.csv)")
    ap.add_argument("--raw", type=Path, default=iu.DEFAULT_RAW)
    ap.add_argument("--game", type=Path, default=iu.DEFAULT_GAME)
    ap.add_argument("--schema", type=Path, default=iu.DEFAULT_SCHEMA)
    ap.add_argument("--reports-dir", type=Path, default=iu.DEFAULT_REPORTS)
    ap.add_argument("--release-tolerance-days", type=int, default=3, help="과거/현재 출시일 일치로 보는 허용 일수 (기본 3)")
    ap.add_argument("--manual-top", type=int, default=500)
    ap.add_argument("--include-db-only", action="store_true", help="AppID 비교 CSV 에 기존 DB 전용 AppID 도 포함")
    return ap.parse_args()


def main():
    t0 = time.time()
    args = parse_args()
    hist_path, note = args.historical, ""
    if hist_path is None:
        if DEFAULT_HIST.is_file():
            hist_path = DEFAULT_HIST
        elif FALLBACK_HIST.is_file():
            hist_path = FALLBACK_HIST
            note = f"요청 경로 {DEFAULT_HIST} 에 파일이 없어 {FALLBACK_HIST} 를 사용했다. 과거 데이터가 data/raw/ 밖에 있다."
        else:
            hist_path = DEFAULT_HIST
    for p in (hist_path, args.raw, args.game, args.schema):
        if not p.is_file():
            print(f"입력 파일을 찾을 수 없습니다: {p}", file=sys.stderr)
            return 2
    out_dir = args.reports_dir.resolve()
    if out_dir in (iu.RAW_DIR.resolve(), PROCESSED.resolve()):
        print("리포트 폴더는 data/raw 또는 data/processed 일 수 없습니다 (원본 보호).", file=sys.stderr)
        return 2
    if set(RESULT_FILES) & (set(iu.REPORT_FILES) | set(mu.RESULT_FILES)):
        print("결과 파일명이 기존 보고서와 겹칩니다.", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    iu.log("데이터 로딩")
    schema = iu.parse_schema(args.schema)
    games = iu.load_games(args.game)
    h = load_historical(hist_path)
    scan = iu.scan_raw(args.raw)
    if not scan.records:
        print("분석 가능한 레코드가 없습니다.", file=sys.stderr)
        return 2
    _, combos = iu.build_aggregates(scan.records)
    title_stats = mu.build_title_stats(combos)
    titles = sorted(title_stats)

    iu.log("기준선 재계산")
    exact_index, norm_index = iu.build_indexes(games)
    base = iu.match_titles(titles, exact_index, norm_index)
    ext_index = mu.build_ext_index(games)
    res = mu.apply_extended(titles, base, games, ext_index)

    ctx = SimpleNamespace(args=args, h=h, games=games, schema=schema, combos=combos, title_stats=title_stats,
                          base=base, res=res, ext_index=ext_index, limits=schema_limits(schema),
                          hist_path_note=note, hist_dir_files=sorted(p.name for p in hist_path.parent.iterdir()))
    ctx.totals = SimpleNamespace(rows=sum(s.rows for s in title_stats.values()), combos=len(combos),
                                 hours=sum((s.hours for s in title_stats.values()), Decimal(0)))
    ctx.hist_exact, ctx.hist_basic, ctx.hist_ext = hist_indexes(h)
    ctx.prior_v2 = mu.load_prior_status(out_dir / "game_title_mapping_v2.csv")
    ctx.prior_cands = mu.load_prior_candidates(out_dir / "unmatched_game_titles.csv")

    iu.log("분류 테이블/장르 로딩")
    ctx.db_genre_names = set(load_names(PROCESSED / "genre.csv", "genre_id", "genre_name").values())
    ctx.db_tag_names = set(load_names(PROCESSED / "tag.csv", "tag_id", "tag_name").values())
    ctx.db_category_names = set(load_names(PROCESSED / "category.csv", "category_id", "category_name").values())
    genre_names = load_names(PROCESSED / "genre.csv", "genre_id", "genre_name")
    wanted = set(h.by_appid)
    for r in res.values():
        wanted.update(r.ids)
    for lst in ctx.prior_cands.values():
        wanted.update(c.gid for c in lst)
    ctx.db_genres = load_links(PROCESSED / "game_genre.csv", "genre_id", genre_names, wanted)
    ctx.db_numeric = load_db_numeric(args.game)

    iu.log("AppID 비교")
    ctx.cmp = compare_datasets(ctx)

    iu.log("과거 제목 매칭")
    ctx.hmatch = {t: hist_lookup(t, ctx) for t in titles}
    ctx.hstat = {t: classify_unmatched(t, res[t], ctx.hmatch[t], ctx) for t in titles if res[t].status == "unmatched"}
    ctx.holds = {t: classify_hold(t, r, ctx) for t, r in res.items() if r.status == "review_hold"}
    ctx.amb = {t: review_ambiguous(t, r, ctx) for t, r in res.items() if r.status in ("ambiguous", "ambiguous_extended")}
    ctx.conflicts = conflict_rows(ctx)
    ctx.missing_rows = missing_game_rows(ctx)

    # v3 상태(정보용)
    v3 = {}
    for t, r in res.items():
        if r.gid is not None:
            v3[t] = "baseline_confirmed"
        elif r.status == "review_hold":
            v3[t] = f"baseline_review_hold:{ctx.holds[t].verdict}"
        elif t in ctx.amb:
            v3[t] = f"baseline_ambiguous:{ctx.amb[t].verdict}"
        else:
            v3[t] = STATUS_NAMES[ctx.hstat[t].status]
    ctx.v3_status = v3

    iu.log("시나리오 계산")
    A = {t: r.gid for t, r in res.items() if r.gid is not None}
    inc_B = {t: s.H for t, s in ctx.hstat.items() if s.status == "A"}
    inc_C = {t: s.H for t, s in ctx.hstat.items() if s.status == "B"}
    inc_D = {t: x.gid for t, x in ctx.holds.items() if x.verdict == "승인 권장"}
    inc_D.update({t: a.top.gid for t, a in ctx.amb.items() if a.top and a.verdict == "유력(추정)"})
    inc_U = {t: x.gid for t, x in ctx.holds.items() if x.verdict != "제외 권장"}
    maps = {"A": dict(A)}
    maps["B"] = {**maps["A"], **inc_B}
    maps["C"] = {**maps["B"], **inc_C}
    maps["D"] = {**maps["C"], **inc_D}
    cat = {t: "unmatched" for t in titles}
    ctx.ev = {k: mu.evaluate(title_stats, combos, m, cat) for k, m in maps.items()}
    checks = []
    incs = [("B", inc_B), ("C", inc_C), ("D", inc_D)]
    disjoint = all(not (set(a) & set(b)) for i, (_, a) in enumerate(incs) for _, b in incs[i + 1:]) and \
        all(not (set(A) & set(inc)) for _, inc in incs)
    checks.append(f"증분 제목 집합이 시나리오 A 및 서로 간에 겹치지 않음: {'통과' if disjoint else '실패'}")
    sizes = all(len(maps[k]) == len(maps[p]) + len(inc) for k, p, inc in (("B", "A", inc_B), ("C", "B", inc_C), ("D", "C", inc_D)))
    checks.append(f"시나리오별 매핑 제목 수 = 이전 시나리오 + 증분: {'통과' if sizes else '실패'}")
    sum_ok = all(sum((title_stats[t].hours for t in m), Decimal(0)) == ctx.ev[k].hours and
                 sum(u.hours_after for u in ctx.ev[k].cov.values()) == ctx.ev[k].hours for k, m in maps.items())
    checks.append(f"플레이 시간 합 = 매핑된 제목 시간의 합 = 사용자별 합 (이중 집계 없음): {'통과' if sum_ok else '실패'}")
    mono = all(ctx.ev[b].hours >= ctx.ev[a].hours and ctx.ev[b].rows >= ctx.ev[a].rows for a, b in (("A", "B"), ("B", "C"), ("C", "D")))
    checks.append(f"시나리오가 진행될수록 시간/레코드가 단조 증가: {'통과' if mono else '실패'}")
    checks.append(f"총 플레이 시간 초과 없음: {'통과' if ctx.ev['D'].hours <= ctx.totals.hours else '실패'}")
    ev_u = mu.evaluate(title_stats, combos, {**maps["C"], **inc_U}, cat)
    checks.append(f"(참고 상한) 시나리오 C 에 검토 보류 중 '제외 권장'이 아닌 전부를 더하면 플레이 시간 보존율 {mu.ratio_fmt(float(ev_u.hours / ctx.totals.hours))} (승인 여부는 수동 검토 필요)")
    ctx.scenario_checks = checks
    desc = {
        "A": ("현재 확정 매칭만 사용", "확정 성과(기준선)"),
        "B": ("A + 과거 제목 일치 후보 중 기존 DB 에 AppID 가 존재하는 제목(historical_existing_appid)", "검토용 잠재 개선"),
        "C": ("B + 과거 데이터에서 발견된 기존 DB 누락 게임 후보(historical_missing_appid)", "검토용 잠재 개선"),
        "D": ("C + 검토 보류 '승인 권장' + 복수 AppID '유력(추정)' 후보", "검토용 잠재 개선"),
    }
    ctx.scenario_rows, prev = [], 0
    for k in "ABCD":
        ctx.scenario_rows.append(scenario_row(k, desc[k][0], desc[k][1], ctx.ev[k], ctx, ctx.ev["A"], len(maps[k]) - prev))
        prev = len(maps[k])
    ctx.base_eval = ctx.ev["A"]

    iu.log("남은 수동 매핑 대상 계산")
    ctx.remaining = [t for t in titles if t not in maps["D"]]
    ctx.rem_info = {t: remaining_info(t, ctx) for t in ctx.remaining}
    th, tc = float(ctx.totals.hours) or 1.0, ctx.totals.combos or 1
    ctx.impact = {t: 0.5 * float(title_stats[t].hours) / th + 0.5 * title_stats[t].users / tc for t in ctx.remaining}
    order = sorted(ctx.remaining, key=lambda t: (-ctx.impact[t], t))
    ctx.prio = {t: i for i, t in enumerate(order, 1)}
    ctx.prio_order = order

    iu.log("보고서 작성")
    rep = iu.Report()
    section_intro(rep, ctx, args)
    rep.section("2. 과거 데이터셋 자체 검증 요약 (상세: historical_dataset_profile.txt)")
    h_valid_dates = sorted(r.release for r in h.records if r.release)
    rep.add(f"유효 {fmt_int(len(h.valid))}행 / 고유 AppID {fmt_int(len(h.by_appid))} / AppID 중복 {len(h.dup_appids)} / 형식 오류 유형 {len(h.problems)}종 / 출시일 {h_valid_dates[0] if h_valid_dates else 'n/a'} ~ {h_valid_dates[-1] if h_valid_dates else 'n/a'}")
    rep.add("출처·수집 시점·라이선스는 파일에서 확인되지 않음(사용자 제공: 2019년 데이터). 가격 통화/평균 플레이 시간 단위 미확인.")
    rep.section("3. 비교 개요")
    rep.add("기존 game.csv 를 덮어쓰지 않고 AppID 기준으로 비교만 수행한다. (4번 섹션 참조)")
    section_compare(rep, ctx)
    section_hist_match(rep, ctx)
    section_holds(rep, ctx)
    section_ambiguous(rep, ctx)
    section_special(rep, ctx)
    section_conflicts(rep, ctx)
    section_missing(rep, ctx, ctx.missing_rows)
    section_scenarios(rep, ctx)
    section_remaining(rep, ctx)
    rep.section("13. 결과 파일")
    for name in RESULT_FILES:
        rep.add(f"  {out_dir / name}")
    rep.add("  (CSV 는 UTF-8 BOM. 수동 우선순위 = 0.5*플레이 시간 점유율 + 0.5*조합 점유율 내림차순)")
    section_final(rep, ctx)
    prof = profile_lines(h, ctx, args)

    iu.log("CSV 저장")
    write_outputs(out_dir, ctx, maps)
    (out_dir / "historical_matching_report.txt").write_text(rep.text(), encoding="utf-8")
    (out_dir / "historical_dataset_profile.txt").write_text(prof.text(), encoding="utf-8")
    print(rep.text())
    iu.log(f"완료 ({time.time() - t0:.1f}초)")
    return 0


def write_outputs(out_dir, ctx, maps):
    h, games, res, ts, hstat = ctx.h, ctx.games, ctx.res, ctx.title_stats, ctx.hstat
    tot_h = float(ctx.totals.hours) or 1.0
    tot_c = ctx.totals.combos or 1

    def usage(t):
        s = ts[t]
        return {"n_records": s.rows, "n_users": s.users, "n_played_users": s.played, "total_play_hours": iu.hours_out(s.hours)}

    write_dict_csv(out_dir / "historical_appid_comparison.csv",
                   ["record_type", "appid", "in_current_db", "in_historical", "current_name", "historical_name",
                    "name_relation", "substantive_rename_candidate", "edition_keyword_changed", "current_release_date",
                    "historical_release_date", "release_diff_days", "current_genres", "historical_genres",
                    "genre_relation", "current_price", "historical_price(currency_unverified)", "current_avg_playtime",
                    "historical_average_playtime(unit_unverified)"], ctx.cmp.rows)

    in_B, in_C, in_D = (set(maps[k]) - set(maps[p]) for k, p in (("B", "A"), ("C", "B"), ("D", "C")))
    v3_rows = []
    conflict_titles = {r["raw_title"]: r for r in ctx.conflicts}
    for t in sorted(res, key=lambda t: (-float(ts[t].hours), t)):
        r, hm = res[t], ctx.hmatch[t]
        st = hstat.get(t)
        review = ""
        if t in ctx.holds:
            review = f"hold:{ctx.holds[t].verdict}"
        elif t in ctx.amb:
            review = f"ambiguous:{ctx.amb[t].verdict}"
        cand = ""
        if st and st.H:
            cand = st.H
        elif t in ctx.holds:
            cand = ctx.holds[t].gid
        elif t in ctx.amb and ctx.amb[t].top:
            cand = ctx.amb[t].top.gid
        v3_rows.append({
            "raw_title": t, "baseline_status": r.status, "baseline_game_id": r.gid if r.gid is not None else "",
            "baseline_db_name": games.meta[r.gid][0] if r.gid is not None else "", "extended_key": r.ext_key,
            "historical_match_stage": hm.stage, "historical_candidate_appids": "|".join(map(str, hm.ids)),
            "historical_candidate_names": " ; ".join(f"{a}:{h.by_appid[a].name}" for a in hm.ids[:5]),
            "v3_status": ctx.v3_status[t], "historical_status_code": st.status if st else "",
            "candidate_appid_for_review": cand,
            "candidate_in_current_db": int(cand in games.meta) if cand != "" else "",
            "evidence_grade": st.ev.grade if st and st.ev else "", "evidence_notes": st.note if st else "",
            "review_classification": review, "baseline_conflict_flag": int(t in conflict_titles),
            "in_scenario_B": int(t in in_B), "in_scenario_C": int(t in in_C), "in_scenario_D": int(t in in_D),
            **usage(t),
        })
    write_dict_csv(out_dir / "game_title_mapping_v3_candidates.csv",
                   ["raw_title", "baseline_status", "baseline_game_id", "baseline_db_name", "extended_key",
                    "historical_match_stage", "historical_candidate_appids", "historical_candidate_names", "v3_status",
                    "historical_status_code", "candidate_appid_for_review", "candidate_in_current_db", "evidence_grade",
                    "evidence_notes", "review_classification", "baseline_conflict_flag", "in_scenario_B",
                    "in_scenario_C", "in_scenario_D", "n_records", "n_users", "n_played_users", "total_play_hours"],
                   v3_rows)

    ex_rows = []
    for t, s in sorted(hstat.items(), key=lambda kv: (-float(ts[kv[0]].hours), kv[0])):
        if s.status != "A":
            continue
        H = s.H
        r = h.by_appid[H]
        db_name, db_rel, _ = games.meta[H]
        ex_rows.append({
            "raw_title": t, "historical_match_stage": ctx.hmatch[t].stage, "appid": H, "historical_name": r.name,
            "current_db_name": db_name, "name_relation": s.ev.relation, "historical_release_date": r.release_raw,
            "current_release_date": db_rel, "release_diff_days": s.ev.diff if s.ev.diff is not None else "",
            "historical_genres": ";".join(r.genres), "current_genres": ";".join(sorted(ctx.db_genres.get(H, set()))),
            "evidence_grade": s.ev.grade, "evidence_notes": s.ev.notes,
            "raw_title_keywords": mu.flags_text(s.ev.raw_flags), "other_appid_candidates_in_current_db": "|".join(map(str, sorted(s.strong_db - {H}))),
            "in_scenario_B": 1, "reviewer_decision": "", **usage(t),
        })
    write_dict_csv(out_dir / "historical_existing_matches.csv",
                   ["raw_title", "historical_match_stage", "appid", "historical_name", "current_db_name", "name_relation",
                    "historical_release_date", "current_release_date", "release_diff_days", "historical_genres",
                    "current_genres", "evidence_grade", "evidence_notes", "raw_title_keywords",
                    "other_appid_candidates_in_current_db", "in_scenario_B", "reviewer_decision", "n_records", "n_users",
                    "n_played_users", "total_play_hours"], ex_rows)

    write_dict_csv(out_dir / "historical_missing_games.csv", MISSING_FIELDS, ctx.missing_rows)

    ed_rows = []
    for t, x in sorted(ctx.holds.items(), key=lambda kv: -float(ts[kv[0]].hours)):
        r = res[t]
        ed_rows.append({
            "raw_title": t, "db_game_id": x.gid, "db_game_name": x.db_name, "extended_key": r.ext_key,
            "raw_strict_keywords": mu.flags_text(r.raw_flags), "db_strict_keywords": mu.flags_text(r.db_flags),
            "same_edition_on_both_sides": int(x.same_edition), "historical_name_of_appid": x.hist_name,
            "historical_title_key_equal": int(x.hist_same_name), "release_diff_days_hist_vs_db": x.diff if x.diff is not None else "",
            "base_title_siblings_in_db(reference_only)": " ; ".join(f"{g}:{n}" for g, n in x.siblings),
            "baseline_hold_reason": r.hold_reason, "review_verdict": x.verdict, "verdict_basis": x.reasons,
            "facts": x.facts, "app_type": "미확인(추정만 가능)", "in_scenario_D": int(t in in_D),
            "reviewer_decision": "", **usage(t),
        })
    write_dict_csv(out_dir / "historical_edition_review.csv",
                   ["raw_title", "db_game_id", "db_game_name", "extended_key", "raw_strict_keywords", "db_strict_keywords",
                    "same_edition_on_both_sides", "historical_name_of_appid", "historical_title_key_equal",
                    "release_diff_days_hist_vs_db", "base_title_siblings_in_db(reference_only)", "baseline_hold_reason",
                    "review_verdict", "verdict_basis", "facts", "app_type", "in_scenario_D", "reviewer_decision",
                    "n_records", "n_users", "n_played_users", "total_play_hours"], ed_rows)

    am_rows = []
    for t, a in sorted(ctx.amb.items(), key=lambda kv: -float(ts[kv[0]].hours)):
        r = res[t]
        for x in a.rows:
            am_rows.append({
                "raw_title": t, "ambiguity_origin": "baseline" if r.status == "ambiguous" else "extended",
                "candidate_count": len(a.rows), "candidate_game_id": x.gid, "current_db_name": x.name,
                "current_release_date": x.release, "current_genres": ";".join(sorted(x.db_genres)),
                "in_historical": int(x.hrec is not None), "historical_name": x.hrec.name if x.hrec else "",
                "historical_release_date": x.hrec.release_raw if x.hrec else "", "historical_genres": ";".join(sorted(x.hist_genres)),
                "genre_relation": x.grel, "release_diff_days": x.diff if x.diff is not None else "",
                "title_raw_exact_equal": int(x.exact_eq), "title_basic_normalized_equal": int(x.basic_eq),
                "title_extended_equal": 1, "name_keywords": mu.flags_text(x.flags), "evidence_score": x.score,
                "evidence_rank": x.rank, "evidence_basis": "; ".join(x.why),
                "title_verdict": a.verdict, "is_top_candidate": int(a.top is not None and a.top.gid == x.gid),
                "app_type": "미확인(추정만 가능)", "in_scenario_D": int(t in in_D and a.top is not None and a.top.gid == x.gid),
                "reviewer_decision": "", **usage(t),
            })
    write_dict_csv(out_dir / "historical_ambiguous_review.csv",
                   ["raw_title", "ambiguity_origin", "candidate_count", "candidate_game_id", "current_db_name",
                    "current_release_date", "current_genres", "in_historical", "historical_name", "historical_release_date",
                    "historical_genres", "genre_relation", "release_diff_days", "title_raw_exact_equal",
                    "title_basic_normalized_equal", "title_extended_equal", "name_keywords", "evidence_score",
                    "evidence_rank", "evidence_basis", "title_verdict", "is_top_candidate", "app_type", "in_scenario_D",
                    "reviewer_decision", "n_records", "n_users", "n_played_users", "total_play_hours"], am_rows)

    write_dict_csv(out_dir / "historical_match_conflicts.csv", CONFLICT_FIELDS, ctx.conflicts)

    rem_rows = []
    for t in sorted(ctx.remaining, key=lambda t: (-float(ts[t].hours), t)):
        i = ctx.rem_info[t]
        st = ts[t]
        rem_rows.append({
            "raw_title": t, "extended_key": res[t].ext_key, "baseline_status": res[t].status, "v3_status": ctx.v3_status[t],
            "remaining_kind": i.kind, "historical_candidate_appids": i.hist_cands, "current_db_candidates": i.db_cands,
            "estimated_cause": i.cause, "external_appid_research_needed_estimated": i.external,
            "share_of_total_play_hours_pct": round(float(st.hours) / tot_h * 100, 4),
            "share_of_combos_pct": round(st.users / tot_c * 100, 4), "manual_priority_rank": ctx.prio[t], **usage(t),
        })
    write_dict_csv(out_dir / "historical_remaining_unmatched.csv",
                   ["raw_title", "extended_key", "baseline_status", "v3_status", "remaining_kind",
                    "historical_candidate_appids", "current_db_candidates", "estimated_cause",
                    "external_appid_research_needed_estimated", "n_records", "n_users", "n_played_users",
                    "total_play_hours", "share_of_total_play_hours_pct", "share_of_combos_pct", "manual_priority_rank"],
                   rem_rows)

    pr_rows = []
    for t in ctx.prio_order[:ctx.args.manual_top]:
        i, st = ctx.rem_info[t], ts[t]
        rank = ctx.prio[t]
        pr_rows.append({
            "priority_rank": rank, "priority_tier": "P1" if rank <= 10 else "P2" if rank <= 30 else "P3" if rank <= 50 else "P4",
            "raw_title": t, "remaining_kind": i.kind, "impact_score(0.5*hours_share+0.5*combo_share)": round(ctx.impact[t], 6),
            "share_of_total_play_hours_pct": round(float(st.hours) / tot_h * 100, 4),
            "share_of_combos_pct": round(st.users / tot_c * 100, 4), "historical_candidate_appids": i.hist_cands,
            "current_db_candidates": i.db_cands, "estimated_cause": i.cause,
            "external_appid_research_needed_estimated": i.external, "reviewer_decision_game_id": "", "reviewer_notes": "",
            **usage(t),
        })
    write_dict_csv(out_dir / "historical_manual_mapping_priority.csv",
                   ["priority_rank", "priority_tier", "raw_title", "remaining_kind", "n_users", "n_played_users",
                    "total_play_hours", "share_of_total_play_hours_pct", "share_of_combos_pct",
                    "impact_score(0.5*hours_share+0.5*combo_share)", "historical_candidate_appids",
                    "current_db_candidates", "estimated_cause", "external_appid_research_needed_estimated",
                    "reviewer_decision_game_id", "reviewer_notes"], pr_rows)

    write_dict_csv(out_dir / "historical_scenario_comparison.csv", SCENARIO_FIELDS, ctx.scenario_rows)


if __name__ == "__main__":
    sys.exit(main())
