"""누락 게임 증분 전처리 스크립트 (기존 전처리 파일은 수정하지 않는다).

승인된 누락 게임(과거 steam.csv 203개 + 외부 조사 수동 메타데이터 8개)을 기존 preprocess.py 와 같은 CSV 규칙으로 변환해
  - data/processed/supplemental/ : 추가분 CSV 7개
  - data/processed/merged/       : 기존 + 추가분 전체 CSV 7개
를 만든다. 기존 data/processed/*.csv 는 읽기만 하며 실행 전후 해시로 변경 여부를 검증한다.
MySQL 접속/적재/스키마 변경, 인터넷 접근, 추가 매칭 조사는 하지 않는다.

CSV 규칙 (preprocess.py 와 동일)
  UTF-8(BOM 없음), 줄바꿈 "\\n", 구분자 ",", 헤더는 MySQL 컬럼명, NULL = 빈 필드,
  날짜 YYYY-MM-DD, 가격 소수점 둘째 자리 고정. 분류 ID 는 기존 ID 를 절대 재할당하지 않고 max+1 부터 부여한다.
  병합 파일은 기존 파일의 바이트를 그대로 복사한 뒤 추가 행만 덧붙인다(기존 행 순서/내용 불변).

메타데이터 정책
  - 가격(통화 미확인), 평균 플레이 시간(단위 미확인), header_image(원천 없음)는 NULL.
  - release_date 는 YYYY-MM-DD 로 확인되는 값만 사용한다.
  - 장르/태그/카테고리 이름은 MySQL 기본 collation 에 가까운 키(악센트/대소문자 무시)로 기존 항목을 재사용한다.
  - 기존에 없는 카테고리 이름은 '기존 항목과 의미가 동일한지'를 데이터로 비교한다: 과거 데이터와 현재 DB 에 모두 있는 게임에서
    해당 이름을 가진 게임 집합과 기존 카테고리 집합의 자카드 유사도가 임계값(기본 0.95) 이상이고 표본이 충분하면 재사용하고,
    아니면 신규 카테고리로 추가한다. 신규 태그(예: Star Wars)는 필요 시 추가한다.
  - 외부 조사 8개(data/manual/external_games.csv)는 AppID/게임명/출시일/장르만 사용하며, 태그/카테고리는 만들지 않는다.
    장르는 확인된 정보와 게임 특성을 기반으로 한 수동 분류값이다.

사용 예:
    python scripts/preprocess_supplemental_games.py
    python scripts/preprocess_supplemental_games.py --semantic-threshold 0.95

종료 코드: 0 = 검증 통과(경고 가능), 1 = 검증 실패 (이 경우 병합 파일을 만들지 않거나 보고서에 FAIL 표기), 2 = 실행 불가(입력 없음 등)
"""

import argparse
import csv
import hashlib
import os
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inspect_users as iu  # noqa: E402  (사용자 데이터 집계 재사용)
import match_users as mu  # noqa: E402
import match_historical_games as mh  # noqa: E402  (비게임 키워드 사전 재사용)

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROCESSED = PROJECT_ROOT / "data" / "processed"
SUPP_DIR = PROCESSED / "supplemental"
MERGED_DIR = PROCESSED / "merged"
MANUAL_DIR = PROJECT_ROOT / "data" / "manual"
MANUAL_FILE = MANUAL_DIR / "external_games.csv"
REPORTS = PROJECT_ROOT / "data" / "reports"
SCHEMA_SQL = PROJECT_ROOT / "sql" / "schema_01.sql"
REPORT_FILE = REPORTS / "supplemental_preprocessing_report.txt"

TABLE_COLUMNS = {
    "game": ("game_id", "game_name", "release_date", "price", "header_image", "avg_playtime"),
    "genre": ("genre_id", "genre_name"),
    "tag": ("tag_id", "tag_name"),
    "category": ("category_id", "category_name"),
    "game_genre": ("game_id", "genre_id"),
    "game_tag": ("game_id", "tag_id"),
    "game_category": ("game_id", "category_id"),
}
FILES = {t: f"{t}.csv" for t in TABLE_COLUMNS}
CATALOGS = (  # (원본 필드, 분류 테이블, 이름 컬럼, 연결 테이블, ID 컬럼, 라벨)
    ("genres", "genre", "genre_name", "game_genre", "genre_id", "장르"),
    ("steamspy_tags", "tag", "tag_name", "game_tag", "tag_id", "태그"),
    ("categories", "category", "category_name", "game_category", "category_id", "카테고리"),
)
UINT_MAX = 4_294_967_295
UINT_RE = re.compile(r"(0|[1-9][0-9]*)", re.ASCII)
ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
PRICE_RE = re.compile(r"[0-9]+\.[0-9]{2}", re.ASCII)
MIN_DATE_YEAR = 1000
PRICE_MAX = Decimal("99999999.99")

# 사용자 기대치 (계산 입력이 아니라 점검용)
EXPECTED_HIST, EXPECTED_EXTERNAL, EXPECTED_ADDED, EXPECTED_FINAL = 203, 8, 211, 150_676
HIST_BASENAME = "steam.csv"
STEAMDB_URL = "https://steamdb.info/app/{}/"
GENRE_BASIS = "수동 분류: 확인된 정보와 게임 특성을 기반으로 한 값(steamdb 에 장르 필드 없음, 출처는 AppID/게임명)"

# 외부 조사 수동 메타데이터 (data/manual/external_games.csv 가 없을 때만 이 값으로 생성한다)
EXTERNAL_DEFAULT = (
    (10540, "Football Manager 2009", "2008-11-13", "Simulation;Sports"),
    (34000, "Football Manager 2010", "2009-10-30", "Simulation;Sports"),
    (34220, "Football Manager 2011", "", "Simulation;Sports"),
    (71270, "Football Manager 2012", "2011-10-21", "Simulation;Sports"),
    (207890, "Football Manager 2013", "2012-11-02", "Simulation;Sports"),
    (231670, "Football Manager 2014", "2013-10-31", "Simulation;Sports"),
    (295270, "Football Manager 2015", "", "Simulation;Sports"),
    (42690, "Call of Duty®: Modern Warfare® 3 (2011) - Multiplayer", "", "Action"),
)
MANUAL_FIELDS = ("game_id", "game_name", "release_date", "genres", "source_url", "genre_basis", "release_date_note")

fmt_int, fnum, pct = iu.fmt_int, iu.fnum, iu.pct


class FatalError(Exception):
    pass


# --------------------------------------------------------------------------- #
# 유틸 / 스키마
# --------------------------------------------------------------------------- #
def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_schema(path):
    text = path.read_text(encoding="utf-8")
    table_re = re.compile(r"CREATE TABLE IF NOT EXISTS `steammate`\.`(\w+)`\s*\((.*?)\)\s*ENGINE", re.S)
    column_re = re.compile(r"^\s*`(\w+)`\s+([A-Za-z]+)(?:\((\d+)(?:,\d+)?\))?", re.M)
    return {t: {n: (ty.upper(), int(ln) if ln else None) for n, ty, ln in column_re.findall(body)}
            for t, body in table_re.findall(text)}


def limit_of(schema, table, column):
    ty, ln = schema[table][column]
    if ty != "VARCHAR" or not ln:
        raise FatalError(f"`{table}`.`{column}` 이(가) VARCHAR 가 아닙니다")
    return ln


def collation_key(name):
    """MySQL utf8mb4 기본 collation(대소문자/악센트 비구분, 후행 공백 무시)에 대한 보수적 근사 (preprocess.py 와 동일)."""
    stripped = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    return stripped.casefold().rstrip(" ")


def read_table(path):
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        return header, list(reader)


def write_rows(path, header, rows):
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def append_rows(orig, dest, rows):
    """원본 바이트를 그대로 복사한 뒤 추가 행만 덧붙인다. 원본 끝이 개행이 아니면 실패."""
    data = orig.read_bytes()
    if data and not data.endswith(b"\n"):
        raise FatalError(f"{orig.name} 이(가) 개행으로 끝나지 않아 안전하게 덧붙일 수 없습니다")
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
    with tmp.open("a", newline="", encoding="utf-8") as fh:
        csv.writer(fh, lineterminator="\n").writerows(rows)
    os.replace(tmp, dest)


def parse_release(value):
    """'YYYY-MM-DD' 로 확인되는 값만 허용한다. 반환 (값 또는 None, 사유)."""
    v = (value or "").strip()
    if not v:
        return None, "값 없음"
    if not ISO_DATE_RE.fullmatch(v):
        return None, f"YYYY-MM-DD 형식 아님({v!r})"
    try:
        d = datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        return None, f"존재하지 않는 날짜({v})"
    if d.year < MIN_DATE_YEAR:
        return None, f"MySQL DATE 하한 미만({v})"
    return v, ""


def split_names(value):
    """';' 구분 이름 목록 (앞뒤 공백 제거, 빈 항목 제거, 이름 기준 중복 제거). 태그/장르/카테고리 공통."""
    out, seen = [], set()
    for item in (value or "").split(";"):
        name = item.strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


# --------------------------------------------------------------------------- #
# 분류 사전 (기존 ID 보존)
# --------------------------------------------------------------------------- #
class Dim:
    def __init__(self, table, rows, id_col, name_col):
        self.table, self.id_col, self.name_col = table, id_col, name_col
        self.by_name = {}
        self.by_key = {}
        for r in rows:
            i, name = int(r[0]), r[1]
            self.by_name[name] = i
            self.by_key.setdefault(collation_key(name), i)
        self.old_max = max(self.by_name.values(), default=0)
        self.old_ids = set(self.by_name.values())
        self.next_id = self.old_max + 1
        self.new = []             # (id, name)
        self.collation_reuse = [] # (요청 이름, 기존 이름, id)
        self.forced = {}          # 의미 비교로 재사용하기로 한 이름 -> 기존 id
        self.names_by_id = {int(r[0]): r[1] for r in rows}

    def exact_or_key(self, name):
        if name in self.by_name:
            return self.by_name[name], False
        k = collation_key(name)
        if k in self.by_key:
            return self.by_key[k], True
        return None, False

    def resolve(self, name):
        i, via_key = self.exact_or_key(name)
        if i is None and name in self.forced:
            i, via_key = self.forced[name], True
        if i is not None:
            if via_key and name not in self.by_name:
                self.collation_reuse.append((name, self.names_by_id.get(i, "?"), i))
                self.by_name[name] = i
            return i
        i = self.next_id
        self.next_id += 1
        self.by_name[name] = i
        self.by_key[collation_key(name)] = i
        self.names_by_id[i] = name
        self.new.append((i, name))
        return i


# --------------------------------------------------------------------------- #
# 입력 로딩
# --------------------------------------------------------------------------- #
def load_historical(path):
    out, dups = {}, 0
    with path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for col in ("appid", "name", "release_date", "categories", "genres", "steamspy_tags"):
            if col not in (reader.fieldnames or []):
                raise FatalError(f"steam.csv 에 `{col}` 컬럼이 없습니다")
        for row in reader:
            if not UINT_RE.fullmatch((row["appid"] or "").strip()):
                continue
            aid = int(row["appid"])
            if aid in out:
                dups += 1
                continue
            out[aid] = row
    return out, dups


def read_manual():
    """data/manual/external_games.csv 를 읽는다. 없으면 기본값으로 생성하고, 있으면 기본값과의 차이를 기록한다."""
    created = False
    if not MANUAL_FILE.is_file():
        MANUAL_DIR.mkdir(parents=True, exist_ok=True)
        with MANUAL_FILE.open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(MANUAL_FIELDS)
            for gid, name, rel, genres in EXTERNAL_DEFAULT:
                w.writerow([gid, name, rel, genres, STEAMDB_URL.format(gid), GENRE_BASIS,
                            "" if rel else "출시일 미확인 -> NULL"])
        created = True
    rows = []
    with MANUAL_FILE.open(encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            rows.append(r)
    default = {gid: (name, rel, genres) for gid, name, rel, genres in EXTERNAL_DEFAULT}
    diffs = []
    for r in rows:
        gid = int(r["game_id"])
        if gid not in default:
            diffs.append(f"기본값에 없는 AppID {gid}")
        elif (r["game_name"], r["release_date"], r["genres"]) != default[gid]:
            diffs.append(f"AppID {gid} 값이 기본값과 다름(파일 값 사용)")
    for gid in default:
        if gid not in {int(r["game_id"]) for r in rows}:
            diffs.append(f"AppID {gid} 가 수동 파일에 없음")
    return rows, created, diffs


# --------------------------------------------------------------------------- #
# 의미 비교 (신규 카테고리 후보)
# --------------------------------------------------------------------------- #
def compare_category_semantics(names, hist, existing_game_cats, threshold, min_samples=30):
    """과거/현재에 모두 존재하는 게임에서 '과거 카테고리 이름 N 을 가진 게임'과 각 기존 카테고리의 자카드 유사도."""
    overlap = [a for a in hist if a in existing_game_cats]
    db_counts = Counter()
    for a in overlap:
        db_counts.update(existing_game_cats[a])
    result = {}
    for name in names:
        hs = [a for a in overlap if name in split_names(hist[a]["categories"])]
        inter = Counter()
        for a in hs:
            inter.update(existing_game_cats[a])
        top = []
        for cat, n in inter.items():
            top.append((cat, n, db_counts[cat], n / (len(hs) + db_counts[cat] - n)))
        top.sort(key=lambda x: -x[3])
        best = top[0] if top else None
        reuse = bool(best and len(hs) >= min_samples and best[3] >= threshold)
        result[name] = SimpleNamespace(n_hist=len(hs), top=top[:3], reuse=reuse, best=best if reuse else None,
                                       overlap=len(overlap))
    return result


# --------------------------------------------------------------------------- #
# 계획 수립 + 파일 생성
# --------------------------------------------------------------------------- #
def build_plan(args, schema, existing, hist, supp_ids, ext_required_ids, supp_candidates, manual_rows):
    plan = SimpleNamespace(problems=[], notes=[], games=[], links={t: [] for t in ("game_genre", "game_tag", "game_category")})
    name_limit = limit_of(schema, "game", "game_name")
    limits = {"genre_name": limit_of(schema, "genre", "genre_name"), "tag_name": limit_of(schema, "tag", "tag_name"),
              "category_name": limit_of(schema, "category", "category_name")}
    manual = {int(r["game_id"]): r for r in manual_rows}
    plan.manual_ids = set(manual)
    plan.hist_ids = set(supp_ids)
    plan.ext_ids = set(manual)

    # 1) 의미 비교 대상 카테고리 이름 사전 계산
    cat_dim = existing.dims["category"]
    unknown_cat = []
    for gid in sorted(supp_ids):
        for n in (split_names(hist[gid]["categories"]) if gid in hist else []):
            if cat_dim.exact_or_key(n)[0] is None and n not in unknown_cat:
                unknown_cat.append(n)
    plan.semantic = compare_category_semantics(unknown_cat, hist, existing.game_cats, args.semantic_threshold)
    for n, s in plan.semantic.items():
        if s.reuse:
            cat_dim.forced[n] = cat_dim.exact_or_key(s.best[0])[0]

    # 2) 게임 구성 (game_id 오름차순)
    all_ids = sorted(plan.hist_ids | plan.ext_ids)
    seen = set()
    for gid in all_ids:
        if gid in seen:
            plan.problems.append(f"추가 대상 내부 AppID 중복: {gid}")
            continue
        seen.add(gid)
        if gid in existing.game_ids:
            plan.problems.append(f"기존 game.csv 와 AppID 중복: {gid}")
            continue
        if gid in manual:
            m = manual[gid]
            source, name, rel_raw = "manual(external_games.csv)", m["game_name"], m["release_date"]
            genres, tags, cats = split_names(m["genres"]), [], []
        else:
            if gid not in hist:
                plan.problems.append(f"steam.csv 에 AppID {gid} 가 없음")
                continue
            h = hist[gid]
            source, name, rel_raw = "historical(steam.csv)", h["name"], h["release_date"]
            genres, tags, cats = (split_names(h["genres"]), split_names(h["steamspy_tags"]),
                                  split_names(h["categories"]))
        if not isinstance(name, str) or name.strip() == "":
            plan.problems.append(f"AppID {gid}: 게임명 비어 있음")
            continue
        if len(name) > name_limit:
            plan.problems.append(f"AppID {gid}: 게임명 길이 {len(name)} > {name_limit}")
            continue
        release, why = parse_release(rel_raw)
        if release is None and rel_raw.strip():
            plan.notes.append(f"AppID {gid} release_date NULL 처리: {why}")
        plan.games.append(SimpleNamespace(gid=gid, name=name, release=release, source=source, genres=genres, tags=tags,
                                          cats=cats))
        # 분류 연결
        for field, items, dim_name in (("genres", genres, "genre"), ("tags", tags, "tag"), ("categories", cats, "category")):
            dim = existing.dims[dim_name]
            lim = limits[f"{dim_name}_name"]
            ids = []
            for n in items:
                if len(n) > lim:
                    plan.problems.append(f"AppID {gid}: {dim_name} 이름 길이 {len(n)} > {lim}: {n[:40]!r}")
                    continue
                i = dim.resolve(n)
                if i not in ids:
                    ids.append(i)
            table = {"genre": "game_genre", "tag": "game_tag", "category": "game_category"}[dim_name]
            for i in ids:
                plan.links[table].append((gid, i))
    return plan


def write_outputs(existing, plan):
    SUPP_DIR.mkdir(parents=True, exist_ok=True)
    MERGED_DIR.mkdir(parents=True, exist_ok=True)
    game_rows = [(str(g.gid), g.name, g.release or "", "", "", "") for g in plan.games]  # NULL = 빈 필드
    new_rows = {
        "game": game_rows,
        "genre": [(str(i), n) for i, n in existing.dims["genre"].new],
        "tag": [(str(i), n) for i, n in existing.dims["tag"].new],
        "category": [(str(i), n) for i, n in existing.dims["category"].new],
        "game_genre": [(str(a), str(b)) for a, b in plan.links["game_genre"]],
        "game_tag": [(str(a), str(b)) for a, b in plan.links["game_tag"]],
        "game_category": [(str(a), str(b)) for a, b in plan.links["game_category"]],
    }
    for t, cols in TABLE_COLUMNS.items():
        write_rows(SUPP_DIR / FILES[t], cols, new_rows[t])
        append_rows(PROCESSED / FILES[t], MERGED_DIR / FILES[t], new_rows[t])
    return new_rows


# --------------------------------------------------------------------------- #
# 기존 데이터 로딩
# --------------------------------------------------------------------------- #
def load_existing(schema):
    ex = SimpleNamespace(dims={}, game_ids=set(), rows={}, game_cats=defaultdict(set))
    for t in TABLE_COLUMNS:
        header, rows = read_table(PROCESSED / FILES[t])
        if tuple(header) != TABLE_COLUMNS[t]:
            raise FatalError(f"{FILES[t]} 헤더 불일치: {header}")
        ex.rows[t] = len(rows)
        if t == "game":
            ex.game_ids = {int(r[0]) for r in rows}
        elif t in ("genre", "tag", "category"):
            ex.dims[t] = Dim(t, rows, TABLE_COLUMNS[t][0], TABLE_COLUMNS[t][1])
        elif t == "game_category":
            ex._cat_links = rows
    names = ex.dims["category"].names_by_id
    for r in ex._cat_links:
        ex.game_cats[int(r[0])].add(names[int(r[1])])
    del ex._cat_links
    ex.max_ids = {t: ex.dims[t].old_max for t in ex.dims}
    return ex


# --------------------------------------------------------------------------- #
# 검증
# --------------------------------------------------------------------------- #
class Verdicts:
    def __init__(self):
        self.items = []

    def check(self, ok, text, level="FAIL"):
        self.items.append(("PASS" if ok else level, text))
        return ok

    def fails(self):
        return [t for s, t in self.items if s == "FAIL"]

    def warns(self):
        return [t for s, t in self.items if s == "WARN"]


def iter_rows(path):
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        yield header
        for row in reader:
            yield row


def prefix_mismatch(orig, merged):
    """병합 파일의 앞부분이 원본과 행 단위로 동일한지. 반환: (원본 행 수, 첫 불일치 행 번호 또는 None)."""
    it_o, it_m = iter_rows(orig), iter_rows(merged)
    n = 0
    for ro in it_o:
        rm = next(it_m, None)
        if rm != ro:
            return n, n
        n += 1
    return n, None


def validate(args, schema, existing, plan, new_rows, v, before_hash):
    stats = SimpleNamespace()
    limits = {c: limit_of(schema, t, c) for t, c in (("game", "game_name"), ("game", "header_image"), ("genre", "genre_name"),
                                                     ("tag", "tag_name"), ("category", "category_name"))}
    # 해시: 기존 파일 불변
    after = {t: sha256(PROCESSED / FILES[t]) for t in TABLE_COLUMNS}
    v.check(after == before_hash, "기존 data/processed/*.csv 7개가 실행 전후 해시 동일(수정 없음)")

    # 파일 / 헤더 / 행 수
    merged_ids = {}
    stats.counts = {}
    for t, cols in TABLE_COLUMNS.items():
        for label, d in (("supplemental", SUPP_DIR), ("merged", MERGED_DIR)):
            it = iter_rows(d / FILES[t])
            header = next(it)
            v.check(tuple(header) == cols, f"{label}/{FILES[t]} 헤더가 스키마 컬럼과 일치")
        n_o, bad = prefix_mismatch(PROCESSED / FILES[t], MERGED_DIR / FILES[t])
        v.check(bad is None, f"merged/{FILES[t]} 앞 {fmt_int(n_o)}행이 기존 파일과 동일(기존 행 변경/삭제 없음)")
        n_m = sum(1 for _ in iter_rows(MERGED_DIR / FILES[t])) - 1
        n_s = sum(1 for _ in iter_rows(SUPP_DIR / FILES[t])) - 1
        stats.counts[t] = (existing.rows[t], n_s, n_m)
        v.check(n_m == existing.rows[t] + len(new_rows[t]) and n_s == len(new_rows[t]),
                f"{FILES[t]}: 기존 {fmt_int(existing.rows[t])} + 추가 {fmt_int(n_s)} = 병합 {fmt_int(n_m)}")

    # game
    ids, seen, bad_fields = set(), 0, Counter()
    it = iter_rows(MERGED_DIR / FILES["game"])
    next(it)
    new_ids = {g.gid for g in plan.games}
    stats.new_game_rows = {}
    for row in it:
        if len(row) != 6:
            bad_fields["컬럼 수"] += 1
            continue
        gid_s, name, rel, price, img, avg = row
        if not UINT_RE.fullmatch(gid_s) or int(gid_s) > UINT_MAX:
            bad_fields["game_id 형식"] += 1
            continue
        gid = int(gid_s)
        if gid in ids:
            bad_fields["game_id 중복(PK)"] += 1
        ids.add(gid)
        if name == "":
            bad_fields["game_name 비어 있음(NOT NULL)"] += 1
        if len(name) > limits["game_name"]:
            bad_fields["game_name 길이"] += 1
        if rel and not (ISO_DATE_RE.fullmatch(rel) and _valid_date(rel)):
            bad_fields["release_date 형식"] += 1
        if price and not PRICE_RE.fullmatch(price):
            bad_fields["price 형식"] += 1
        if img and len(img) > limits["header_image"]:
            bad_fields["header_image 길이"] += 1
        if avg and not (UINT_RE.fullmatch(avg) and int(avg) <= UINT_MAX):
            bad_fields["avg_playtime 형식"] += 1
        if gid in new_ids:
            stats.new_game_rows[gid] = row
    merged_ids = ids
    stats.merged_ids = ids
    v.check(not bad_fields, "game.csv 병합본: PK 중복/필수값/타입/길이 위반 없음" + (f" -> {dict(bad_fields)}" if bad_fields else ""))
    stats.added = len(new_ids)
    v.check(len(ids) == len(existing.game_ids) + len(new_ids) and not (existing.game_ids & new_ids),
            f"추가 AppID {fmt_int(len(new_ids))}개가 기존 {fmt_int(len(existing.game_ids))}개와 겹치지 않음")
    v.check(len(plan.hist_ids) == EXPECTED_HIST, f"과거 데이터 추가 게임 수 = {EXPECTED_HIST} (실제 {len(plan.hist_ids)})", "WARN")
    v.check(len(plan.ext_ids) == EXPECTED_EXTERNAL, f"외부 조사 게임 수 = {EXPECTED_EXTERNAL} (실제 {len(plan.ext_ids)})", "WARN")
    v.check(len(new_ids) == EXPECTED_ADDED, f"추가 게임 수 = {EXPECTED_ADDED} (실제 {len(new_ids)})", "WARN")
    v.check(len(ids) == EXPECTED_FINAL, f"최종 game 행 수 = {fmt_int(EXPECTED_FINAL)} (실제 {fmt_int(len(ids))})", "WARN")
    null_cols = Counter()
    for gid, row in stats.new_game_rows.items():
        for col, val in zip(TABLE_COLUMNS["game"], row):
            if val == "":
                null_cols[col] += 1
    stats.null_cols = null_cols

    # 분류
    dim_ids = {}
    for t, id_col, name_col in (("genre", "genre_id", "genre_name"), ("tag", "tag_id", "tag_name"), ("category", "category_id", "category_name")):
        dim = existing.dims[t]
        rows_ = list(iter_rows(MERGED_DIR / FILES[t]))[1:]
        id_set, keys, probs = set(), {}, Counter()
        for r in rows_:
            if len(r) != 2 or not UINT_RE.fullmatch(r[0]) or r[1] == "":
                probs["형식/필수값"] += 1
                continue
            i = int(r[0])
            if i in id_set:
                probs["ID(PK) 중복"] += 1
            id_set.add(i)
            if len(r[1]) > limits[name_col]:
                probs["이름 길이"] += 1
            k = collation_key(r[1])
            if k in keys:
                probs[f"UNIQUE 충돌({keys[k]!r}/{r[1]!r})"] += 1
            keys[k] = r[1]
        dim_ids[t] = id_set
        v.check(not probs, f"{FILES[t]} 병합본: PK/UNIQUE/필수값/길이 위반 없음" + (f" -> {dict(probs)}" if probs else ""))
        old_rows = {int(r[0]): r[1] for r in read_table(PROCESSED / FILES[t])[1]}
        v.check(all(i in id_set for i in old_rows), f"{t}: 기존 ID {fmt_int(len(old_rows))}개 보존")
        new_list = [(i, n) for i, n in dim.new]
        v.check(all(i > dim.old_max for i, _ in new_list) and [i for i, _ in new_list] == list(range(dim.old_max + 1, dim.old_max + 1 + len(new_list))),
                f"{t}: 신규 ID {len(new_list)}개가 기존 최대({dim.old_max}) 다음부터 연속 부여(재할당 없음)")

    # 연결 테이블
    stats.link_games = {}
    stats.link_rows_added = {}
    for t, id_col, dim_t in (("game_genre", "genre_id", "genre"), ("game_tag", "tag_id", "tag"), ("game_category", "category_id", "category")):
        it = iter_rows(MERGED_DIR / FILES[t])
        next(it)
        n_old = existing.rows[t]
        seen_pairs, probs, games_added = set(), Counter(), set()
        for idx, r in enumerate(it):
            if len(r) != 2 or not all(UINT_RE.fullmatch(x) for x in r):
                probs["형식/필수값"] += 1
                continue
            g, d = int(r[0]), int(r[1])
            key = (g << 32) | d
            if key in seen_pairs:
                probs["복합 PK 중복"] += 1
            seen_pairs.add(key)
            if g not in merged_ids:
                probs["FK(game_id) 위반"] += 1
            if d not in dim_ids[dim_t]:
                probs[f"FK({id_col}) 위반"] += 1
            if idx >= n_old:
                games_added.add(g)
        stats.link_games[t] = games_added
        v.check(not probs, f"{FILES[t]} 병합본: PK 중복/FK 무결성/필수값 위반 없음" + (f" -> {dict(probs)}" if probs else ""))
        v.check(games_added <= new_ids, f"{FILES[t]}: 추가된 연결이 모두 신규 게임에만 해당")
    no_genre = sorted(new_ids - stats.link_games["game_genre"])
    stats.no_genre = no_genre
    v.check(not no_genre, f"추가 게임 {len(new_ids)}개 모두 장르 연결 있음" + (f" (없음: {no_genre[:10]})" if no_genre else ""))
    stats.no_tag = len(new_ids - stats.link_games["game_tag"])
    stats.no_cat = len(new_ids - stats.link_games["game_category"])
    ext_with_tc = [g for g in plan.ext_ids if g in stats.link_games["game_tag"] or g in stats.link_games["game_category"]]
    v.check(not ext_with_tc, "외부 조사 게임에는 태그/카테고리를 만들지 않음")
    return stats


def _valid_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").year >= MIN_DATE_YEAR
    except ValueError:
        return False


# --------------------------------------------------------------------------- #
# 매핑 검증 / 보존율 / 비게임 집계
# --------------------------------------------------------------------------- #
def mapping_checks(args, v, stats, existing):
    rows = list(csv.DictReader((REPORTS / "game_title_mapping_v4.csv").open(encoding="utf-8-sig", newline="")))
    approved = [r for r in rows if r["approval_state"].startswith("approved") and r["game_id"]]
    ids = {int(r["game_id"]) for r in approved}
    missing = sorted(ids - stats.merged_ids)
    v.check(not missing, f"v4 승인 매핑의 AppID {fmt_int(len(ids))}개가 모두 병합 game.csv 에 존재" + (f" (누락 {missing[:10]})" if missing else ""))
    pre_missing = sorted(ids - existing.game_ids)
    stats.map_rows, stats.approved, stats.ids = rows, approved, ids
    stats.pre_missing = pre_missing
    state = Counter(r["metadata_state"] for r in approved)
    stats.state = state
    return stats


def retention(args, v, stats, existing):
    scan = iu.scan_raw(args.raw)
    _, combos = iu.build_aggregates(scan.records)
    ts = mu.build_title_stats(combos)
    v4_titles = {r["raw_title"] for r in stats.map_rows}
    v.check(v4_titles == set(ts), "v4 매핑 제목 집합 = 원본 사용자 데이터 제목 집합", "WARN")
    tot = SimpleNamespace(rows=sum(s.rows for s in ts.values()), combos=len(combos), hours=sum((s.hours for s in ts.values()), Decimal(0)))
    full = {r["raw_title"]: int(r["game_id"]) for r in stats.approved if r["raw_title"] in ts}
    merged_map = {t: g for t, g in full.items() if g in stats.merged_ids}
    before_map = {t: g for t, g in full.items() if g in existing.game_ids}
    cat = {t: "unmatched" for t in ts}
    stats.ev = {"before": mu.evaluate(ts, combos, before_map, cat), "after": mu.evaluate(ts, combos, merged_map, cat)}
    stats.tot, stats.nt, stats.ts, stats.merged_map = tot, len(ts), ts, merged_map
    return stats


def nongame_survey(stats, plan):
    """승인된 매핑 중 비게임 콘텐츠로 '추정'되는 제목 집계 (매핑은 변경하지 않는다)."""
    names = {}
    genres_by_id = {}
    genre_names = {int(r[0]): r[1] for r in read_table(MERGED_DIR / "genre.csv")[1]}
    wanted = set(stats.ids)
    gg = defaultdict(set)
    for r in read_table(MERGED_DIR / "game_genre.csv")[1]:
        g = int(r[0])
        if g in wanted:
            gg[g].add(genre_names[int(r[1])])
    for r in read_table(MERGED_DIR / "game.csv")[1]:
        g = int(r[0])
        if g in wanted:
            names[g] = r[1]
    out = []
    for r in stats.approved:
        t, gid = r["raw_title"], int(r["game_id"])
        key_t, key_n = mu.extended_key(t), mu.extended_key(names.get(gid, ""))
        words = {w for ws in mu.strict_flags(key_t).values() for w in ws} | {w for ws in mu.strict_flags(key_n).values() for w in ws}
        strong = sorted(words & mh.NONGAME_STRONG)
        soft = sorted(g for g in gg.get(gid, ()) if g.casefold() in mh.SOFTWARE_GENRES)
        dlc = sorted(words & {"dlc", "expansion", "expansion pack", "add on", "addon", "season pass", "map pack", "content pack",
                              "character pack", "skin pack", "booster pack", "starter pack"})
        if strong or soft or dlc:
            st = stats.ts.get(t)
            out.append(SimpleNamespace(title=t, gid=gid, name=names.get(gid, ""), strong=strong, soft=soft, dlc=dlc,
                                       status=r["final_status"], users=st.users if st else 0,
                                       hours=st.hours if st else Decimal(0)))
    return out


# --------------------------------------------------------------------------- #
# 보고서
# --------------------------------------------------------------------------- #
def build_report(args, schema, existing, hist_path, hist_dups, manual_rows, created, manual_diffs, plan, stats, v,
                 supp_info, before_hash, nongame, elapsed):
    L = []
    add = L.append
    add("SteamMate 누락 게임 증분 전처리 보고서 (기존 전처리 파일 미수정, MySQL 미접속)")
    add("=" * 78)
    add(f"실행 시각: {time.strftime('%Y-%m-%d %H:%M:%S')} / 소요 {elapsed:.1f}초")
    add(f"과거 데이터: {hist_path} (AppID 중복 행 무시 {hist_dups}건)")
    add(f"출력: {SUPP_DIR} (추가분 7개), {MERGED_DIR} (병합 7개)")
    fails, warns = v.fails(), v.warns()
    add(f"종합: {'FAIL' if fails else 'PASS'} (FAIL {len(fails)}, WARN {len(warns)}, PASS {sum(1 for s, _ in v.items if s == 'PASS')})")

    add("\n1. 추가 대상")
    add(f"  과거 데이터에서 메타데이터를 확보한 게임: {len(plan.hist_ids)}개 (supplemental_game_candidates.csv 기준)")
    add(f"  외부 조사 게임: {len(plan.ext_ids)}개 (external_metadata_required.csv / data/manual/external_games.csv)")
    add(f"  추가 게임 합계: {len(plan.games)}개 (예상 {EXPECTED_ADDED}) / 기존 game {fmt_int(len(existing.game_ids))}행 -> 최종 {fmt_int(len(existing.game_ids) + len(plan.games))}행 (예상 {fmt_int(EXPECTED_FINAL)})")
    for p in plan.problems:
        add(f"  ! 계획 오류: {p}")
    for line in supp_info:
        add(f"  {line}")
    for n in plan.notes[:20]:
        add(f"  참고: {n}")

    add("\n2. 수동 메타데이터 (data/manual/external_games.csv)")
    add(f"  파일: {MANUAL_FILE} ({'이번 실행에서 생성' if created else '기존 파일 사용'})")
    add("  출처: AppID/게임명은 steamdb(https://steamdb.info/app/{AppID}/, 사용자 제공, 오프라인 미검증). 출시일 NULL 은 미확인.")
    add("  장르는 확인된 정보와 게임 특성을 기반으로 한 수동 분류값이다(공식 장르 필드 아님).")
    for d in manual_diffs:
        add(f"  ! 수동 파일 차이: {d}")
    for r in manual_rows:
        add(f"    {r['game_id']:>7} | {r['game_name']} | {r['release_date'] or 'NULL'} | {r['genres']}")

    add("\n3. 과거 데이터 처리 정책")
    add("  기존 game_id/메타데이터 미변경. price(통화 미확인), avg_playtime(단위 미확인), header_image(원천 없음)는 NULL.")
    add("  release_date 는 YYYY-MM-DD 로 확인되는 값만 사용. 태그/카테고리는 기존 이름(MySQL collation 근사)으로 재사용.")
    nn = stats.null_cols
    add(f"  추가 {len(plan.games)}개 게임의 NULL 컬럼 수: " + ", ".join(f"{c}={fmt_int(nn.get(c, 0))}" for c in TABLE_COLUMNS["game"][2:]))

    add("\n4. 분류(dimension) ID 처리 (기존 ID 재할당 없음)")
    for _, t, _, _, _, label in CATALOGS:
        dim = existing.dims[t]
        add(f"  [{label}] 기존 {fmt_int(len(dim.old_ids))}개(최대 ID {dim.old_max}) -> 신규 {len(dim.new)}개")
        for i, n in dim.new:
            add(f"      신규 ID {i}: {n!r}")
        if dim.collation_reuse:
            uniq = sorted({(a, b, i) for a, b, i in dim.collation_reuse})
            add(f"      collation 기준으로 기존 항목 재사용(이름 표기만 다름): " + ", ".join(f"{a!r}->{b!r}(ID {i})" for a, b, i in uniq[:10]))
    add("  [카테고리 의미 비교] 기존에 없는 과거 카테고리 이름 vs 기존 카테고리 (과거·현재 DB 모두 존재하는 게임 기준, 자카드 유사도)")
    add(f"      재사용 기준: 자카드 >= {args.semantic_threshold} 이고 표본 30개 이상. 아니면 별도 추가.")
    for n, s in plan.semantic.items():
        add(f"      {n!r}: 과거 보유 게임 {s.n_hist}개 (비교 대상 겹치는 게임 {s.overlap}개) -> {'기존 항목 재사용' if s.reuse else '신규 카테고리로 추가'}")
        for cat, inter, dbn, j in s.top:
            add(f"          가장 가까운 기존 항목 {cat!r}: 교집합 {inter}, 기존 보유 {dbn}, 자카드 {j:.3f}")
    if not plan.semantic:
        add("      (해당 이름 없음)")
    add("  * 의미가 매우 비슷해 보여도(약 0.8) 동일하다는 근거가 데이터로 확인되지 않으면 별도 항목으로 추가한다(사용자가 이름 병합을 원하면 임계값을 낮춰 재실행).")

    add("\n5. 생성 파일 행 수 (기존 / 추가 / 병합)")
    for t in TABLE_COLUMNS:
        o, s_, m_ = stats.counts[t]
        add(f"  {FILES[t]:<20}{fmt_int(o):>12}{fmt_int(s_):>10}{fmt_int(m_):>12}")
    add(f"  추가 게임 장르 연결: {len(plan.games) - len(stats.no_genre)}/{len(plan.games)}개 게임, 태그 연결 없는 게임 {stats.no_tag}개, 카테고리 연결 없는 게임 {stats.no_cat}개")
    add("  (외부 조사 게임은 태그/카테고리를 만들지 않으므로 연결이 없다.)")

    add("\n6. 검증 결과")
    for s, t in v.items:
        add(f"  [{s}] {t}")
    add("  기존 파일 SHA-256(앞 12자, 실행 전후 동일): " + ", ".join(f"{FILES[t]}={h[:12]}" for t, h in before_hash.items()))

    add("\n7. 최종 매핑(v4) 기준 존재 확인과 보존율 재계산")
    still_missing = [x for x in stats.ids if x not in stats.merged_ids]
    add(f"  v4 승인 매핑: {fmt_int(len(stats.approved))}개 제목 / 고유 AppID {fmt_int(len(stats.ids))}개 / 병합 game.csv 에 없는 AppID {len(still_missing)}개")
    add(f"  기존 game.csv 에 없던 승인 AppID {len(stats.pre_missing)}개 -> 이번 병합으로 해소: " + ("전부" if all(x in stats.merged_ids for x in stats.pre_missing) else "일부만"))
    add("  메타데이터 상태: " + ", ".join(f"{k or '-'}={fmt_int(c)}" for k, c in stats.state.most_common()))
    tot, nt = stats.tot, stats.nt
    add(f"  {'지표':<34}{'병합 전(기존 game.csv)':>24}{'병합 후':>14}")
    b, a = stats.ev["before"], stats.ev["after"]
    rows_ = (
        ("제목 매칭률", mu.ratio_fmt(b.titles / nt), mu.ratio_fmt(a.titles / nt)),
        ("행동 레코드 보존율", mu.ratio_fmt(b.rows / tot.rows), mu.ratio_fmt(a.rows / tot.rows)),
        ("사용자-게임 관계 보존율", mu.ratio_fmt(b.combos / tot.combos), mu.ratio_fmt(a.combos / tot.combos)),
        ("AppID 통합 후 관계 수", fmt_int(b.pairs), fmt_int(a.pairs)),
        ("플레이 시간 보존율(합산)", mu.ratio_fmt(float(b.hours / tot.hours)), mu.ratio_fmt(float(a.hours / tot.hours))),
        ("플레이 시간 보존율(AppID 통합 최댓값)", mu.ratio_fmt(float(b.hours_max_policy / tot.hours)), mu.ratio_fmt(float(a.hours_max_policy / tot.hours))),
        ("보존된 사용자 수", fmt_int(b.users_after), fmt_int(a.users_after)),
        ("기록이 전부 누락된 사용자", fmt_int(b.lost_users), fmt_int(a.lost_users)),
        (f"보유 게임 {iu.MIN_OWNED}개 이상", fmt_int(b.cond["owned"]), fmt_int(a.cond["owned"])),
        (f"플레이 게임 {iu.MIN_PLAYED}개 이상", fmt_int(b.cond["played"]), fmt_int(a.cond["played"])),
        (f"총 플레이 {iu.MIN_HOURS}시간 이상", fmt_int(b.cond["hours"]), fmt_int(a.cond["hours"])),
        ("세 조건 모두 충족", fmt_int(b.cond["all"]), fmt_int(a.cond["all"])),
    )
    for label, x, y in rows_:
        add(f"  {label:<34}{x:>24}{y:>14}")
    add("  * 병합 전은 승인 매핑 중 기존 game.csv 에 존재하는 AppID 만, 병합 후는 병합 game.csv 기준. 중복 play 는 (사용자,제목) 최댓값 정책(기존과 동일).")
    add(f"  * 병합 후 값이 이전 최종 보고서의 '외부 메타데이터 확보 가정(F3)' 수치와 같아야 한다. 외부 조사 8개는 steamdb 기반 수동 메타데이터로 보충되었으나 이름/출시일/장르는 오프라인 미검증이다.")
    add(f"  * 총 사용자 {fmt_int(len(b.cov))}명, 조합 {fmt_int(tot.combos)}, 플레이 시간 {fnum(float(tot.hours))}h")

    add("\n8. 기존 확정/승인 매핑에 남아 있는 비게임 콘텐츠 (추정, 매핑은 변경하지 않음)")
    strong = [x for x in nongame if x.strong or x.soft]
    dlc = [x for x in nongame if x.dlc and not (x.strong or x.soft)]
    h_strong = sum((x.hours for x in strong), Decimal(0))
    h_dlc = sum((x.hours for x in dlc), Decimal(0))
    add(f"  강한 비게임 신호(사운드트랙/데모/SDK 등 키워드 또는 소프트웨어 장르): {len(strong)}개 제목 / {fnum(float(h_strong))}h ({pct(float(h_strong), float(tot.hours))})")
    add(f"  DLC/확장팩 키워드만 있는 제목: {len(dlc)}개 / {fnum(float(h_dlc))}h ({pct(float(h_dlc), float(tot.hours))})")
    by_status = Counter(x.status for x in nongame)
    add("  매핑 상태별: " + ", ".join(f"{k}={v_}" for k, v_ in by_status.most_common()))
    for label, lst in (("강한 비게임 신호 상위 15", strong), ("DLC/확장팩 상위 10", dlc)):
        add(f"  [{label}] (플레이 시간 순)")
        for x in sorted(lst, key=lambda x: -x.hours)[: (15 if lst is strong else 10)]:
            sig = x.strong or x.soft or x.dlc
            add(f"    {x.title!r} -> {x.gid} {x.name!r} [{x.status}] {fmt_int(x.users)}명/{fnum(float(x.hours))}h 신호 {sig}")
    add("  * 키워드/장르 기반 추정이므로 오탐 가능(예: 이름에 'Editor'/'Demo' 단어가 있는 정상 게임). 이 스크립트는 어떤 매핑도 수정하지 않았다.")

    add("\n9. 요약")
    add(f"  추가 게임 {len(plan.games)}개(과거 {len(plan.hist_ids)} + 외부 {len(plan.ext_ids)}), 최종 game {fmt_int(len(stats.merged_ids))}행, 신규 태그 {len(existing.dims['tag'].new)}개, 신규 카테고리 {len(existing.dims['category'].new)}개, 신규 장르 {len(existing.dims['genre'].new)}개.")
    add(f"  플레이 시간 보존율 {mu.ratio_fmt(float(b.hours / tot.hours))} -> {mu.ratio_fmt(float(a.hours / tot.hours))}, 세 조건 충족 사용자 {fmt_int(b.cond['all'])} -> {fmt_int(a.cond['all'])}.")
    add("  기존 data/processed/*.csv 는 수정하지 않았다. 병합본(data/processed/merged/)의 채택/적재는 별도 단계에서 결정한다.")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- #
# 메인
# --------------------------------------------------------------------------- #
def parse_args():
    ap = argparse.ArgumentParser(description="누락 게임 증분 전처리 (기존 파일 미수정)")
    ap.add_argument("--historical", type=Path, default=None)
    ap.add_argument("--raw", type=Path, default=iu.DEFAULT_RAW)
    ap.add_argument("--semantic-threshold", type=float, default=0.95, help="신규 카테고리 이름을 기존 항목으로 재사용할 자카드 임계값")
    return ap.parse_args()


def main():
    t0 = time.time()
    args = parse_args()
    hist_path = args.historical or next((p for p in (mh.DEFAULT_HIST, mh.FALLBACK_HIST) if p.is_file()), mh.DEFAULT_HIST)
    needed = [SCHEMA_SQL, hist_path, args.raw, *(PROCESSED / f for f in FILES.values()),
              REPORTS / "game_title_mapping_v4.csv", REPORTS / "supplemental_game_candidates.csv",
              REPORTS / "external_metadata_required.csv"]
    missing = [str(p) for p in needed if not p.is_file()]
    if missing:
        print("입력 파일을 찾을 수 없습니다:\n  " + "\n  ".join(missing), file=sys.stderr)
        return 2
    REPORTS.mkdir(parents=True, exist_ok=True)
    try:
        schema = load_schema(SCHEMA_SQL)
        for t, cols in TABLE_COLUMNS.items():
            if t not in schema or tuple(schema[t]) != cols:
                raise FatalError(f"스키마 `{t}` 컬럼이 스크립트와 다릅니다: {tuple(schema.get(t, {}))}")
        log("기존 파일 해시/로딩")
        before_hash = {t: sha256(PROCESSED / FILES[t]) for t in TABLE_COLUMNS}
        existing = load_existing(schema)
        hist, hist_dups = load_historical(hist_path)
        cands = list(csv.DictReader((REPORTS / "supplemental_game_candidates.csv").open(encoding="utf-8-sig", newline="")))
        ext_req = list(csv.DictReader((REPORTS / "external_metadata_required.csv").open(encoding="utf-8-sig", newline="")))
        supp_ids = {int(r["game_id"]) for r in cands}
        ext_ids = {int(r["game_id"]) for r in ext_req}
        manual_rows, created, manual_diffs = read_manual()
        supp_info = []
        manual_ids = {int(r["game_id"]) for r in manual_rows}
        v = Verdicts()
        v.check(manual_ids == ext_ids, f"수동 메타데이터 AppID {len(manual_ids)}개 = external_metadata_required.csv AppID {len(ext_ids)}개")
        v.check(not (supp_ids & ext_ids), "과거 보충 목록과 외부 조사 목록이 겹치지 않음")
        # 후보 파일과 steam.csv 대조(이름/출시일)
        mism = []
        for r in cands:
            gid = int(r["game_id"])
            h = hist.get(gid)
            if h is None:
                mism.append(f"{gid}: steam.csv 에 없음")
            elif h["name"] != r["game_name"] or (parse_release(h["release_date"])[0] or "") != (r["release_date"] or ""):
                mism.append(f"{gid}: 후보 파일과 steam.csv 의 이름/출시일 불일치")
        v.check(not mism, "supplemental_game_candidates.csv 와 steam.csv 의 이름/출시일 일치" + (f" -> {mism[:5]}" if mism else ""))
        supp_info.append(f"후보 파일 대조: {len(cands)}개 행, 불일치 {len(mism)}건")

        log("계획 수립")
        plan = build_plan(args, schema, existing, hist, supp_ids, ext_ids, cands, manual_rows)
        v.check(not plan.problems, "추가 대상 계획 오류 없음(AppID 중복/이름/길이)" + (f" -> {plan.problems[:5]}" if plan.problems else ""))
        if plan.problems or not v.check(len(plan.games) == len(supp_ids | ext_ids), "추가 대상이 모두 게임으로 구성됨"):
            body = build_failed_report(plan, v)
            REPORT_FILE.write_text(body, encoding="utf-8")
            print(body)
            return 1
        log("CSV 생성")
        new_rows = write_outputs(existing, plan)
        log("검증")
        stats = validate(args, schema, existing, plan, new_rows, v, before_hash)
        mapping_checks(args, v, stats, existing)
        log("보존율 재계산")
        retention(args, v, stats, existing)
        nongame = nongame_survey(stats, plan)
        report = build_report(args, schema, existing, hist_path, hist_dups, manual_rows, created, manual_diffs, plan, stats, v,
                              supp_info, before_hash, nongame, time.time() - t0)
    except FatalError as exc:
        print(f"치명적 오류: {exc}", file=sys.stderr)
        return 2
    REPORT_FILE.write_text(report, encoding="utf-8")
    print(report)
    log(f"완료 ({time.time() - t0:.1f}초)")
    return 1 if v.fails() else 0


def build_failed_report(plan, v):
    lines = ["SteamMate 누락 게임 증분 전처리 보고서 - 계획 단계 실패 (CSV 미생성)", "=" * 78]
    lines += [f"[{s}] {t}" for s, t in v.items]
    lines += [f"! {p}" for p in plan.problems]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
