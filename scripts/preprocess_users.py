"""SteamMate 사용자 데이터 전처리 + 통합 검증 스크립트 (MySQL 접속/적재 없음).

입력
  data/raw/steam-200k.csv                    사용자 행동 원본 (헤더 없음, user,title,behavior,value,extra)
  data/reports/game_title_mapping_v4.csv     최종 매핑 (approval_state 가 approved* 이고 game_id 가 있는 제목만 사용)
  data/processed/game.csv                    최종 game 테이블 CSV (FK 검증용)
  sql/schema_01.sql                          user / user_game 컬럼 정의(텍스트 파싱)
  inspect_users.py 의 scan_raw / build_aggregates 를 수정 없이 재사용한다(원본 파싱과 (사용자,제목) 집계를 기존 검증과 동일하게 유지).

출력
  data/processed/user.csv         (user_id, nickname, steam_id, country)
  data/processed/user_game.csv    (user_id, game_id, playtime_minutes)
  data/reports/user_preprocessing_report.txt
  CSV 규칙은 기존 게임 전처리 파일과 동일: UTF-8(BOM 없음), 줄바꿈 "\\n", 헤더는 MySQL 컬럼명, NULL = 빈 필드.

처리 정책
  user       : 원본 사용자 전원 유지. nickname = User_{user_id}, steam_id/country = NULL.
               원본 사용자 ID 는 실제 Steam ID 로 간주하지 않는다. 매칭된 게임이 없는 사용자도 삭제하지 않는다.
  user_game  : v4 승인 매핑 제목의 기록만 사용(미매칭/보류/예외 제목 제외). 구매+플레이를 하나의 (user_id, game_id) 관계로 통합.
               - 구매만 있는 관계는 0분. 구매 value(=1)는 플레이 시간으로 쓰지 않는다.
               - 같은 (사용자, 제목)의 중복 play 는 최댓값, 같은 AppID 로 연결된 서로 다른 제목들도 (사용자, AppID) 단위 최댓값.
               - 시간 -> 분은 Decimal 로 정확히 곱하고(값*60), 정수가 아니면 ROUND_HALF_UP 으로 한 번만 반올림한다. float 를 쓰지 않는다.
                 반올림 건수/오차/0분이 되는 양수 값은 보고서에 기록한다.
               - 추천 대상 조건(보유 5개/플레이 3개/600분)은 통계로만 계산하며 사용자를 제외하지 않는다.
  검증 : 기록한 CSV 를 다시 읽어 PK/FK/타입/길이/닉네임/NULL 규칙을 검사하고, Fraction 으로 독립 재계산한 값과 전 행을 비교한다.
         실행 전후 게임 관련 CSV 7개, v4 매핑, 원본의 SHA-256 이 같아야 한다.
         FAIL 이 하나라도 있으면 최종 CSV 를 확정(교체)하지 않는다. 예상 수치와 다르면 수치를 맞추지 않고 원인을 보고한다.

사용 예:
    python scripts/preprocess_users.py

종료 코드: 0 = PASS 또는 WARN (CSV 확정), 1 = FAIL (CSV 미확정), 2 = 실행 불가(입력 없음 등)
"""

import argparse
import csv
import hashlib
import os
import re
import sys
import time
from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inspect_users as iu  # noqa: E402

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass

PROJECT_ROOT = iu.PROJECT_ROOT
PROCESSED = iu.PROCESSED_DIR
REPORTS = iu.DEFAULT_REPORTS
DEFAULT_MAPPING = REPORTS / "game_title_mapping_v4.csv"
DEFAULT_REPORT = REPORTS / "user_preprocessing_report.txt"
GAME_TABLE_FILES = ("game", "genre", "tag", "category", "game_genre", "game_tag", "game_category")

USER_COLS = ("user_id", "nickname", "steam_id", "country")
UG_COLS = ("user_id", "game_id", "playtime_minutes")
UINT_MAX = 4_294_967_295
UINT_RE = re.compile(r"(0|[1-9][0-9]*)", re.ASCII)
SIXTY = Decimal(60)
NICK_FMT = "User_{}"
MIN_OWNED, MIN_PLAYED, MIN_MINUTES = 5, 3, 600  # 검토/통계용 (사용자 제외에 쓰지 않음)

# 사용자가 제시한 예상 수치 (계산 입력이 아니라 비교용)
EXPECTED = {
    "records": 200_000, "users": 12_393, "titles": 5_155, "approved_titles": 3_439, "approved_appids": 3_437,
    "user_rows": 12_393, "user_game_rows": 94_179, "preserved_users": 11_754, "no_game_users": 639,
    "game_rows": 150_676, "total_minutes": 190_874_298,
}
EXPECTED_PCT = {"playtime_retention": 92.33, "relation_retention": 73.12}
EXPECTED_COND_ALL = 2_484
TOTAL_HOURS_EXPECTED = "3181238.30"

fmt_int, fnum, pct = iu.fmt_int, iu.fnum, iu.pct


# --------------------------------------------------------------------------- #
# 유틸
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
    column_re = re.compile(r"^\s*`(\w+)`\s+([A-Za-z]+)(?:\((\d+)(?:,\d+)?\))?(.*)$", re.M)
    out = {}
    for t, body in table_re.findall(text):
        out[t] = {n: (ty.upper(), int(ln) if ln else None, rest) for n, ty, ln, rest in column_re.findall(body)}
    return out


class Verdicts:
    def __init__(self):
        self.items = []

    def check(self, ok, text, level="FAIL"):
        self.items.append(("PASS" if ok else level, text))
        return ok

    def add(self, status, text):
        self.items.append((status, text))

    def count(self, status):
        return sum(1 for s, _ in self.items if s == status)

    def fails(self):
        return [t for s, t in self.items if s == "FAIL"]


def write_csv(path, header, rows):
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def read_csv(path):
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        return header, reader_list(reader)


def reader_list(reader):
    return list(reader)


# --------------------------------------------------------------------------- #
# 입력 로딩
# --------------------------------------------------------------------------- #
def load_mapping(path):
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig", newline="")))
    approved, other = {}, []
    for r in rows:
        if r["approval_state"].startswith("approved") and r["game_id"].strip():
            if not UINT_RE.fullmatch(r["game_id"].strip()):
                raise ValueError(f"v4 game_id 형식 오류: {r['raw_title']!r} -> {r['game_id']!r}")
            approved[r["raw_title"]] = int(r["game_id"])
        else:
            other.append(r)
    return rows, approved, other


def load_game_ids(path):
    header, rows = read_csv(path)
    if header[0] != "game_id":
        raise ValueError(f"{path.name} 첫 컬럼이 game_id 가 아님: {header}")
    return {int(r[0]) for r in rows}, len(rows)


# --------------------------------------------------------------------------- #
# 사용자-게임 관계 생성
# --------------------------------------------------------------------------- #
def build_pairs(combos, title_gid):
    """(사용자, AppID) 관계로 통합한다. 값은 정확한 Decimal 시간의 최댓값."""
    pairs = {}
    excl = SimpleNs(titles=set(), combos=0, rows=0, hours=Decimal(0), users=set(), by_title=defaultdict(lambda: [0, 0, Decimal(0)]))
    kept = SimpleNs(combos=0, rows=0, hours_sum=Decimal(0))
    for (uid, title), c in combos.items():
        gid = title_gid.get(title)
        if gid is None:
            excl.titles.add(title)
            excl.combos += 1
            excl.rows += c.rows
            excl.hours += c.hours
            excl.users.add(uid)
            e = excl.by_title[title]
            e[0] += c.rows
            e[1] += 1
            e[2] += c.hours
            continue
        kept.combos += 1
        kept.rows += c.rows
        kept.hours_sum += c.hours
        p = pairs.get((uid, gid))
        if p is None:
            p = pairs[(uid, gid)] = SimpleNs(has_purchase=False, has_play=False, hours=Decimal(0), titles=set(), played=False)
        p.has_purchase = p.has_purchase or c.p > 0
        p.has_play = p.has_play or c.l > 0
        p.played = p.played or c.played
        p.titles.add(title)
        if c.hours > p.hours:
            p.hours = c.hours
    return pairs, kept, excl


class SimpleNs:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def to_minutes(hours):
    """정확한 Decimal 곱셈 후 한 번만 ROUND_HALF_UP. 반환 (분, 반올림 필요 여부, 오차(분))."""
    exact = hours * SIXTY
    q = exact.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(q), exact != exact.to_integral_value(), abs(q - exact)


def independent_expected(records, title_gid):
    """검증용 독립 재계산: 원본 레코드에서 Fraction(정확한 유리수)으로 (사용자, AppID) 최댓값을 구해 분으로 변환."""
    state = {}
    for uid, title, beh, val in records:
        gid = title_gid.get(title)
        if gid is None:
            continue
        e = state.setdefault((uid, gid), [False, Fraction(0)])
        if beh == "play":
            e[0] = True
            v = Fraction(val)
            if v > e[1]:
                e[1] = v
    out = {}
    for k, (has_play, mx) in state.items():
        minutes = int((mx * 60 + Fraction(1, 2)) // 1) if has_play else 0
        out[k] = (has_play, minutes)
    return out


# --------------------------------------------------------------------------- #
# 출력 검증 (기록한 CSV 를 다시 읽음)
# --------------------------------------------------------------------------- #
def verify_outputs(v, user_path, ug_path, schema, game_ids, users_expected, indep, approved_gids):
    stats = SimpleNs()
    ucols = schema["user"]
    ugcols = schema["user_game"]
    v.check(tuple(ucols) == USER_COLS, f"스키마 user 컬럼 순서 = {USER_COLS}")
    v.check(tuple(ugcols) == UG_COLS, f"스키마 user_game 컬럼 순서 = {UG_COLS}")
    nick_len = ucols["nickname"][1]
    steam_len = ucols["steam_id"][1]
    country_len = ucols["country"][1]
    v.check(ucols["user_id"][0] == "INT" and ucols["nickname"][0] == "VARCHAR" and ucols["steam_id"][0] == "VARCHAR"
            and ucols["country"][0] == "CHAR", "스키마 user 컬럼 타입(INT/VARCHAR/VARCHAR/CHAR)")
    v.check("NOT NULL" in ucols["nickname"][2].upper() and "NULL" in ucols["steam_id"][2].upper()
            and "NOT NULL" not in ucols["steam_id"][2].upper() and "NOT NULL" not in ucols["country"][2].upper(),
            "스키마: nickname NOT NULL, steam_id/country NULL 허용")
    v.check(ugcols["playtime_minutes"][0] == "INT" and "NOT NULL" in ugcols["playtime_minutes"][2].upper(),
            "스키마: user_game.playtime_minutes INT UNSIGNED NOT NULL")

    # user.csv
    header, rows = read_csv(user_path)
    v.check(tuple(header) == USER_COLS, "user.csv 헤더가 스키마 컬럼과 일치")
    seen, probs, user_ids = set(), Counter(), set()
    for r in rows:
        if len(r) != 4:
            probs["컬럼 수"] += 1
            continue
        uid_s, nick, steam, country = r
        if not UINT_RE.fullmatch(uid_s) or int(uid_s) > UINT_MAX:
            probs["user_id 형식/범위"] += 1
            continue
        uid = int(uid_s)
        if uid in seen:
            probs["user_id 중복(PK)"] += 1
        seen.add(uid)
        if nick != NICK_FMT.format(uid):
            probs["닉네임 규칙(User_{user_id})"] += 1
        if nick == "" or len(nick) > nick_len:
            probs["닉네임 NOT NULL/길이"] += 1
        if steam != "":
            probs["steam_id 가 NULL 이 아님"] += 1
        if country != "":
            probs["country 가 NULL 이 아님"] += 1
        if steam_len is not None and len(steam) > steam_len or country_len is not None and len(country) > country_len:
            probs["steam_id/country 길이"] += 1
    user_ids = seen
    stats.user_rows = len(rows)
    v.check(not probs, "user.csv: PK 중복/NULL/타입/길이/닉네임 규칙/steam_id·country NULL 위반 없음" + (f" -> {dict(probs)}" if probs else ""))
    v.check(user_ids == users_expected, f"user.csv 의 사용자 집합 = 원본 사용자 집합 ({fmt_int(len(users_expected))}명 모두 유지)")

    # user_game.csv
    header, rows = read_csv(ug_path)
    v.check(tuple(header) == UG_COLS, "user_game.csv 헤더가 스키마 컬럼과 일치")
    probs, seen_pairs = Counter(), set()
    fk_user = fk_game = 0
    mismatch, purchase_only_bad, extra_pairs, minutes_sum = [], 0, 0, 0
    purchase_only_count = 0
    dec_or_neg = 0
    ug_rows = []
    for r in rows:
        if len(r) != 3:
            probs["컬럼 수"] += 1
            continue
        a, b, c = r
        if not (UINT_RE.fullmatch(a) and UINT_RE.fullmatch(b)):
            probs["user_id/game_id 형식"] += 1
            continue
        if c == "" or not UINT_RE.fullmatch(c) or int(c) > UINT_MAX:
            probs["playtime_minutes 형식(음수/소수/NULL/범위)"] += 1
            if c.startswith("-") or "." in c:
                dec_or_neg += 1
            continue
        uid, gid, minutes = int(a), int(b), int(c)
        key = (uid, gid)
        if key in seen_pairs:
            probs["PK(user_id, game_id) 중복"] += 1
        seen_pairs.add(key)
        if uid not in user_ids:
            fk_user += 1
        if gid not in game_ids:
            fk_game += 1
        minutes_sum += minutes
        exp = indep.get(key)
        if exp is None:
            extra_pairs += 1
        else:
            has_play, exp_minutes = exp
            if minutes != exp_minutes:
                mismatch.append((key, minutes, exp_minutes))
            if not has_play:
                purchase_only_count += 1
                if minutes != 0:
                    purchase_only_bad += 1
        ug_rows.append((uid, gid, minutes))
    stats.ug_rows, stats.minutes_sum, stats.ug_list = len(rows), minutes_sum, ug_rows
    v.check(not probs, "user_game.csv: PK 중복/NULL/타입/음수·소수 위반 없음" + (f" -> {dict(probs)}" if probs else ""))
    v.check(dec_or_neg == 0, "playtime_minutes 에 음수/소수 값이 없음 (모두 0 이상의 정수 문자열)")
    v.check(fk_user == 0, f"FK: user_game.user_id 가 모두 user.csv 에 존재 (위반 {fk_user})")
    v.check(fk_game == 0, f"FK: user_game.game_id 가 모두 game.csv 에 존재 (위반 {fk_game})")
    v.check(seen_pairs == set(indep) and extra_pairs == 0,
            f"user_game 관계 집합 = 독립 재계산(Fraction) 집합 ({fmt_int(len(seen_pairs))} = {fmt_int(len(indep))})")
    v.check(not mismatch, f"모든 관계의 playtime_minutes 가 독립 재계산(Fraction, 반올림 1회)과 일치 (불일치 {len(mismatch)})"
            + (f" 예: {mismatch[:3]}" if mismatch else ""))
    v.check(purchase_only_bad == 0, f"구매 전용 관계 {fmt_int(purchase_only_count)}개의 플레이 시간이 모두 0분")
    gids_in_ug = {g for _, g, _ in ug_rows}
    v.check(gids_in_ug <= approved_gids, "user_game 의 game_id 가 모두 v4 승인 매핑의 AppID 에서 유래(미매칭/보류 제목 미포함)")
    stats.purchase_only_count = purchase_only_count
    return stats


# --------------------------------------------------------------------------- #
# 메인
# --------------------------------------------------------------------------- #
def parse_args():
    ap = argparse.ArgumentParser(description="사용자 데이터 전처리 + 통합 검증 (MySQL 미접속)")
    ap.add_argument("--raw", type=Path, default=iu.DEFAULT_RAW)
    ap.add_argument("--mapping", type=Path, default=DEFAULT_MAPPING)
    ap.add_argument("--game", type=Path, default=PROCESSED / "game.csv")
    ap.add_argument("--schema", type=Path, default=iu.DEFAULT_SCHEMA)
    ap.add_argument("--out-dir", type=Path, default=PROCESSED)
    ap.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    return ap.parse_args()


def main():
    t0 = time.time()
    args = parse_args()
    need = [args.raw, args.mapping, args.game, args.schema]
    missing = [str(p) for p in need if not p.is_file()]
    if missing:
        print("입력 파일을 찾을 수 없습니다:\n  " + "\n  ".join(missing), file=sys.stderr)
        return 2
    out_dir = args.out_dir.resolve()
    if out_dir in (iu.RAW_DIR.resolve(),):
        print("출력 폴더는 data/raw 일 수 없습니다.", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)
    user_final, ug_final = out_dir / "user.csv", out_dir / "user_game.csv"
    user_tmp, ug_tmp = out_dir / "user.csv.tmp", out_dir / "user_game.csv.tmp"
    v = Verdicts()
    rep = iu.Report()

    # 보호 대상 해시 (실행 전)
    protected = {PROCESSED / f"{t}.csv": None for t in GAME_TABLE_FILES}
    protected[args.mapping] = None
    protected[args.raw] = None
    protected[args.game] = None
    for p in list(protected):
        if not p.is_file():
            v.check(False, f"보호 대상 파일 없음: {p.name}")
            protected.pop(p)
    log("보호 대상 파일 해시 계산")
    before = {p: sha256(p) for p in protected}

    log("스키마/매핑/게임 ID 로딩")
    schema = load_schema(args.schema)
    for t in ("user", "user_game"):
        if t not in schema:
            print(f"스키마에 `{t}` 테이블이 없습니다.", file=sys.stderr)
            return 2
    map_rows, approved, non_approved = load_mapping(args.mapping)
    game_ids, game_rows = load_game_ids(args.game)

    log("원본 사용자 데이터 파싱 (inspect_users.scan_raw)")
    scan = iu.scan_raw(args.raw)
    key_values, combos = iu.build_aggregates(scan.records)
    users = {r[0] for r in scan.records}
    titles = {r[1] for r in scan.records}
    tot_rows = sum(c.rows for c in combos.values())
    tot_hours = sum((c.hours for c in combos.values()), Decimal(0))

    # 매핑 사전 점검
    approved_in_raw = {t: g for t, g in approved.items() if t in titles}
    v.check(set(r["raw_title"] for r in map_rows) == titles, "v4 매핑의 제목 집합 = 원본 사용자 데이터의 제목 집합")
    v.check(len(approved_in_raw) == len(approved), f"v4 승인 제목이 모두 원본에 존재 ({len(approved_in_raw)}/{len(approved)})")
    approved_gids = set(approved_in_raw.values())
    missing_games = sorted(approved_gids - game_ids)
    v.check(not missing_games, f"v4 승인 AppID {fmt_int(len(approved_gids))}개가 모두 game.csv({fmt_int(game_rows)}행)에 존재"
            + (f" (누락 {len(missing_games)}개, 예: {missing_games[:5]})" if missing_games else ""))

    log("(사용자, AppID) 관계 생성")
    pairs, kept, excl = build_pairs(combos, approved_in_raw)
    ug_rows, rounding, zero_loss, max_err = [], 0, 0, Decimal(0)
    for (uid, gid), p in sorted(pairs.items()):
        minutes, needs_round, err = to_minutes(p.hours)
        if needs_round:
            rounding += 1
            max_err = max(max_err, err)
            if minutes == 0 and p.hours > 0:
                zero_loss += 1
        ug_rows.append((uid, gid, minutes))
    user_rows = [(u, NICK_FMT.format(u), "", "") for u in sorted(users)]
    total_minutes = sum(m for _, _, m in ug_rows)
    exact_pair_hours = sum((p.hours for p in pairs.values()), Decimal(0))

    log("임시 CSV 기록 및 재검증")
    write_csv(user_tmp, USER_COLS, user_rows)
    write_csv(ug_tmp, UG_COLS, [(a, b, c) for a, b, c in ug_rows])
    indep = independent_expected(scan.records, approved_in_raw)
    vstats = verify_outputs(v, user_tmp, ug_tmp, schema, game_ids, users, indep, approved_gids)

    # 통계
    owned, played, minutes_by_user = Counter(), Counter(), Counter()
    for uid, gid, m in ug_rows:
        owned[uid] += 1
        minutes_by_user[uid] += m
        if m > 0:
            played[uid] += 1
    preserved = set(owned)
    no_game_users = users - preserved
    cond = {
        "owned": sum(1 for u in users if owned[u] >= MIN_OWNED),
        "played": sum(1 for u in users if played[u] >= MIN_PLAYED),
        "minutes": sum(1 for u in users if minutes_by_user[u] >= MIN_MINUTES),
        "all": sum(1 for u in users if owned[u] >= MIN_OWNED and played[u] >= MIN_PLAYED and minutes_by_user[u] >= MIN_MINUTES),
    }
    # 대안 정의(기존 보고서 방식: 제목 단위 합산 시간) - 예상치와 다를 때 원인 설명용
    alt_hours = defaultdict(Decimal)
    for (uid, title), c in combos.items():
        if title in approved_in_raw:
            alt_hours[uid] += c.hours
    cond_alt = sum(1 for u in users if owned[u] >= MIN_OWNED and played[u] >= MIN_PLAYED and alt_hours[u] * SIXTY >= MIN_MINUTES)

    pair_both = sum(1 for p in pairs.values() if p.has_purchase and p.has_play)
    pair_purchase_only = sum(1 for p in pairs.values() if p.has_purchase and not p.has_play)
    pair_play_only = sum(1 for p in pairs.values() if p.has_play and not p.has_purchase)
    pair_zero_min = sum(1 for _, _, m in ug_rows if m == 0)
    merged_pairs = [(k, p) for k, p in pairs.items() if len(p.titles) > 1]
    merged_extra = sum(len(p.titles) - 1 for _, p in merged_pairs)
    merged_diff_hours = sum((sum(((combos[(k[0], t)].hours) for t in p.titles), Decimal(0)) - p.hours for k, p in merged_pairs), Decimal(0))
    dup_play_groups = dup_play_mismatch = 0
    for (uid, title, beh), vals in key_values.items():
        if beh == "play" and title in approved_in_raw and len(vals) > 1:
            dup_play_groups += 1
            if len(set(vals)) > 1:
                dup_play_mismatch += 1

    # 예상 수치 비교
    actual = {
        "records": scan.record_count, "users": len(users), "titles": len(titles),
        "approved_titles": len(approved), "approved_appids": len(approved_gids), "user_rows": vstats.user_rows,
        "user_game_rows": vstats.ug_rows, "preserved_users": len(preserved), "no_game_users": len(no_game_users),
        "game_rows": game_rows, "total_minutes": total_minutes,
    }
    labels = {"records": "원본 행동 레코드", "users": "전체 사용자", "titles": "원본 게임 제목", "approved_titles": "승인 매핑 제목",
              "approved_appids": "승인 매핑 고유 AppID", "user_rows": "user.csv 행 수", "user_game_rows": "user_game.csv 행 수",
              "preserved_users": "게임 기록이 보존된 사용자", "no_game_users": "매칭된 게임 기록이 없는 사용자",
              "game_rows": "game.csv 행 수", "total_minutes": "중복 통합 후 총 플레이 시간(분)"}
    exp_table = []
    for k, label in labels.items():
        exp, act = EXPECTED[k], actual[k]
        if act == exp:
            v.add("PASS", f"예상 수치 일치: {label} {fmt_int(act)}")
        elif k == "total_minutes" and int((exact_pair_hours * SIXTY).to_integral_value()) == exp:
            v.add("WARN", f"{label}: 예상 {fmt_int(exp)} / 실제 {fmt_int(act)} (정확한 시간 합 x60 은 예상과 같으며 차이는 분 단위 반올림 누적 {fmt_int(act - exp)}분)")
        else:
            v.add("FAIL", f"예상 수치 불일치: {label} 예상 {fmt_int(exp)} / 실제 {fmt_int(act)}")
        exp_table.append((label, exp, act))

    play_ret = float(total_minutes / 60 / float(tot_hours) * 100) if tot_hours else 0.0
    play_ret_exact = float(exact_pair_hours / tot_hours * 100) if tot_hours else 0.0
    rel_ret = kept.combos / len(combos) * 100
    for key, val, label in (("playtime_retention", play_ret_exact, "플레이 시간 보존율"), ("relation_retention", rel_ret, "사용자-게임 관계 보존율")):
        exp = EXPECTED_PCT[key]
        v.add("PASS" if round(val, 2) == exp else "WARN",
              f"{label}: 예상 약 {exp:.2f}% / 실제 {val:.4f}%" + ("" if round(val, 2) == exp else " (소수 둘째 자리 불일치)"))
    v.add("PASS" if str(exact_pair_hours.quantize(Decimal('0.01'))) == TOTAL_HOURS_EXPECTED else "WARN",
          f"중복 통합 후 총 플레이 시간: 예상 {TOTAL_HOURS_EXPECTED}시간 / 실제(정확한 시간 합) {exact_pair_hours:,}시간 = {fmt_int(total_minutes)}분")
    if cond["all"] == EXPECTED_COND_ALL:
        v.add("PASS", f"세 조건 충족 사용자 예상 {EXPECTED_COND_ALL:,}명과 일치")
    else:
        v.add("WARN", f"세 조건 충족 사용자: 예상 {EXPECTED_COND_ALL:,}명 / 실제 {cond['all']:,}명 "
                      f"(기존 보고서 방식인 제목 단위 합산 시간으로 계산하면 {cond_alt:,}명; 정의 차이(AppID 통합 최댓값 vs 제목 합산, 분 반올림) 가능성)")
    v.check(scan.invalid_rows == 0, f"원본 형식 오류 행 없음 (실제 {scan.invalid_rows})", "WARN")
    v.check(len(pairs) == len(ug_rows), "(사용자, AppID) 관계 키가 유일")
    v.check(zero_loss == 0, f"반올림으로 0분이 된 양수 플레이 값 {zero_loss}건", "WARN")
    v.check(len(no_game_users) + len(preserved) == len(users), "사용자 = 게임 기록 보존 사용자 + 매칭 기록 없는 사용자")
    v.check(len(user_rows) == len(users), "매칭된 게임이 없는 사용자도 user.csv 에서 삭제하지 않음")

    # 보호 파일 해시 (실행 후)
    after = {p: sha256(p) for p in before}
    changed = [p.name for p in before if before[p] != after[p]]
    v.check(not changed, f"기존 게임 관련 CSV 7개, v4 매핑, 원본, game.csv 의 실행 전후 SHA-256 동일 (변경: {changed or '없음'})")

    # ----- 보고서
    rep.add("SteamMate 사용자 데이터 전처리 보고서 (MySQL 미접속, 게임 데이터/매핑 미수정)")
    rep.section("1. 원본 데이터 통계")
    rep.add(f"파일: {args.raw} / 인코딩 {scan.encoding} / 컬럼 {scan.expected_cols}개 / 헤더 {'있음' if scan.header else '없음'}")
    rep.add(f"행동 레코드 {fmt_int(scan.record_count)} (형식 오류 {fmt_int(scan.invalid_rows)}), 사용자 {fmt_int(len(users))}, 게임 제목 {fmt_int(len(titles))}, 고유 (사용자,제목) 조합 {fmt_int(len(combos))}")
    beh = Counter(r[2] for r in scan.records)
    rep.add("행동 분포: " + ", ".join(f"{k}={fmt_int(c)} ({pct(c, len(scan.records))})" for k, c in beh.most_common()))
    rep.add(f"총 플레이 시간(제목 단위 최댓값 합): {tot_hours:,}시간")
    rep.add("5번째 컬럼은 의미가 확인되지 않아 사용하지 않았다.")

    rep.section("2. 전처리 결과")
    rep.add(f"v4 매핑: 전체 {fmt_int(len(map_rows))}제목 / 승인 {fmt_int(len(approved))}제목 / 승인 고유 AppID {fmt_int(len(approved_gids))}개 (사용된 AppID 는 모두 game.csv {fmt_int(game_rows)}행에 존재: {'예' if not missing_games else '아니오'})")
    st = Counter(r["final_status"] for r in map_rows if r["approval_state"].startswith("approved"))
    rep.add("  승인 상태 분포: " + ", ".join(f"{k}={fmt_int(c)}" for k, c in st.most_common()))
    rep.add(f"user.csv: {fmt_int(vstats.user_rows)}행 (원본 사용자 전원). nickname=User_{{user_id}}, steam_id/country=NULL(빈 필드)")
    rep.add(f"user_game.csv: {fmt_int(vstats.ug_rows)}행, 총 {fmt_int(total_minutes)}분 ({total_minutes / 60:,.2f}시간)")
    rep.add(f"  관계 유형: 구매+플레이 {fmt_int(pair_both)}, 구매만 {fmt_int(pair_purchase_only)}(0분), 플레이만(구매 기록 없음) {fmt_int(pair_play_only)}")
    rep.add(f"  플레이 시간 0분인 관계 {fmt_int(pair_zero_min)}개 (구매만 {fmt_int(pair_purchase_only)} + play 값이 0 이거나 반올림으로 0분)")
    rep.add(f"  구매 value=1 은 플레이 시간으로 사용하지 않음. 구매 전용 관계 {fmt_int(vstats.purchase_only_count)}개 모두 0분(검증 완료)")
    rep.add(f"  중복 play 기록(승인 제목 한정): (사용자,제목) 중복 그룹 {fmt_int(dup_play_groups)}개, 값 불일치 그룹 {fmt_int(dup_play_mismatch)}개 -> 최댓값 사용")
    rep.add(f"  같은 AppID 로 합쳐진 서로 다른 제목: (사용자,AppID) {fmt_int(len(merged_pairs))}쌍, 초과 제목 {fmt_int(merged_extra)}개 -> 최댓값 사용 (제목 합산 대비 {fnum(float(merged_diff_hours))}시간 감소)")
    rep.add(f"  분 변환: Decimal 정확 계산 후 ROUND_HALF_UP 1회. 반올림 필요 {fmt_int(rounding)}개 관계(최대 오차 {max_err} 분), 반올림 후 0분이 된 양수 값 {fmt_int(zero_loss)}개")
    rep.add(f"  정확한 시간 합(관계 단위) {exact_pair_hours:,}시간 = {exact_pair_hours * SIXTY:,}분 / 반올림 후 합 {fmt_int(total_minutes)}분")

    rep.section("3. 제외 데이터 통계 (v4 미승인: 미매칭/보류/예외 제목)")
    rep.add(f"제외 제목 {fmt_int(len(excl.titles))}개 / 레코드 {fmt_int(excl.rows)} ({pct(excl.rows, tot_rows)}) / (사용자,제목) 조합 {fmt_int(excl.combos)} ({pct(excl.combos, len(combos))}) / 플레이 시간 {fnum(float(excl.hours))}h ({pct(float(excl.hours), float(tot_hours))})")
    ex_status = Counter(r["final_status"] for r in non_approved)
    rep.add("  v4 상태별 제목 수: " + ", ".join(f"{k}={fmt_int(c)}" for k, c in ex_status.most_common()))
    rep.add(f"  제외 기록이 있는 사용자 {fmt_int(len(excl.users))}명")
    rep.add("  제외 상위 10 (플레이 시간 순):")
    for t, (rows_, combos_, hrs) in sorted(excl.by_title.items(), key=lambda kv: -kv[1][2])[:10]:
        rep.add(f"    {t!r}: 사용자 {fmt_int(combos_)}명, 레코드 {fmt_int(rows_)}, {fnum(float(hrs))}h")
    rep.add("  [참고] 제외 제목은 이 단계에서 추가 매핑/조사하지 않았다.")

    rep.section("4. 보존율")
    rep.add(f"  제목 매칭률          : {fmt_int(len(approved))} / {fmt_int(len(titles))} ({pct(len(approved), len(titles))})")
    rep.add(f"  행동 레코드 보존율   : {fmt_int(kept.rows)} / {fmt_int(tot_rows)} ({pct(kept.rows, tot_rows)})")
    rep.add(f"  사용자-게임 관계 보존율(제목 단위 조합): {fmt_int(kept.combos)} / {fmt_int(len(combos))} ({rel_ret:.4f}%)")
    rep.add(f"  AppID 통합 후 관계 수: {fmt_int(len(pairs))} (조합 대비 {pct(len(pairs), len(combos))})")
    rep.add(f"  플레이 시간 보존율   : {exact_pair_hours:,} / {tot_hours:,} h ({play_ret_exact:.4f}%) [분 반올림 반영 {play_ret:.4f}%]")
    rep.add(f"  사용자 보존          : 게임 기록 보존 {fmt_int(len(preserved))}명 ({pct(len(preserved), len(users))}) / 매칭 기록 없음 {fmt_int(len(no_game_users))}명 ({pct(len(no_game_users), len(users))}, 삭제하지 않고 user.csv 에 유지)")
    rep.sub("예상 수치와 실제 결과")
    rep.add(f"  {'항목':<30}{'예상':>16}{'실제':>16}  결과")
    for label, exp, act in exp_table:
        rep.add(f"  {label:<30}{fmt_int(exp):>16}{fmt_int(act):>16}  {'일치' if exp == act else '불일치'}")

    rep.section("5. 사용자 분포 (user_game.csv 기준)")
    all_users = sorted(users)
    rep.stat("사용자별 보유 게임 수 (게임 기록 없는 사용자는 0)", [owned[u] for u in all_users])
    rep.stat("사용자별 플레이 게임 수 (playtime_minutes>0)", [played[u] for u in all_users])
    rep.stat("사용자별 총 플레이 시간(분)", [minutes_by_user[u] for u in all_users])
    rep.stat("관계별 플레이 시간(분, 0 포함)", [m for _, _, m in ug_rows])
    rep.stat("관계별 플레이 시간(분, 0 제외)", [m for _, _, m in ug_rows if m > 0])
    rep.sub("보유 게임 수 구간 (게임 기록 있는 사용자)")
    for name, lo, hi in iu.OWNED_BUCKETS:
        k = sum(1 for u in preserved if owned[u] >= lo and (hi is None or owned[u] <= hi))
        rep.add(f"  {name:<10}: {fmt_int(k):>8} ({pct(k, len(preserved))})")
    rep.sub("추천 분석 대상 조건 (통계 전용, 사용자를 CSV 에서 제외하지 않음)")
    rep.add(f"  보유 게임 {MIN_OWNED}개 이상: {fmt_int(cond['owned'])} ({pct(cond['owned'], len(users))})")
    rep.add(f"  플레이 게임 {MIN_PLAYED}개 이상: {fmt_int(cond['played'])} ({pct(cond['played'], len(users))})")
    rep.add(f"  총 플레이 {MIN_MINUTES}분 이상: {fmt_int(cond['minutes'])} ({pct(cond['minutes'], len(users))})")
    rep.add(f"  세 조건 모두 충족: {fmt_int(cond['all'])} ({pct(cond['all'], len(users))}) (예상 {EXPECTED_COND_ALL:,})")

    rep.section("6. 검증 결과 (PASS / WARN / FAIL)")
    rep.add(f"  PASS {v.count('PASS')} / WARN {v.count('WARN')} / FAIL {v.count('FAIL')}")
    for s, t in v.items:
        rep.add(f"  [{s}] {t}")

    rep.section("7. 데이터 한계점")
    for line in (
        "원본 사용자 ID 는 실제 Steam 계정 ID 로 검증되지 않았다. steam_id 는 NULL 이며 닉네임은 User_{user_id} 로 생성한 가명이다. country 는 원천이 없어 NULL 이다.",
        "play 값의 단위(시간)는 데이터셋 설명에 의존한 가정이며 파일 내 근거가 없다. 분 변환은 값*60 이다.",
        "수집 시점과 구매/플레이의 발생 시점을 알 수 없다. 구매 기록 없이 플레이만 있는 관계도 보유로 취급한다.",
        "구매 value(=1)와 5번째 컬럼은 의미가 불명확해 사용하지 않았다. 구매만 한 게임은 0분으로 기록되어 '플레이하지 않음'과 '플레이 시간 0 기록'을 구분하지 못한다.",
        "v4 미승인 제목의 기록은 제외되어 일부 사용자의 보유 목록이 불완전하다(플레이 시간 약 %.2f%% 제외). 매칭 불확실성은 v4 보고서의 한계를 따른다." % (100 - play_ret_exact),
        "서로 다른 제목이 같은 AppID 로 연결된 경우 합산하지 않고 최댓값을 썼다(이중 집계 방지). 중복 play 값이 다를 때 최댓값이 맞는지는 확인되지 않았다.",
        "분 단위 반올림(ROUND_HALF_UP)으로 최대 0.5분의 오차가 있을 수 있다.",
    ):
        rep.add(f"  - {line}")

    rep.section("8. 최종 CSV 확정 여부")
    final_ok = not v.fails()
    header = [
        f"실행 시각: {time.strftime('%Y-%m-%d %H:%M:%S')} / 소요 {time.time() - t0:.1f}초",
        f"종합: {'FAIL' if not final_ok else 'PASS' if v.count('WARN') == 0 else 'WARN'} (PASS {v.count('PASS')}, WARN {v.count('WARN')}, FAIL {v.count('FAIL')})",
        f"최종 CSV 확정: {'예' if final_ok else '아니오 (FAIL 항목이 있어 data/processed/ 에 반영하지 않음)'}",
    ]
    if final_ok:
        replaced = [p.name for p in (user_final, ug_final) if p.exists()]
        os.replace(user_tmp, user_final)
        os.replace(ug_tmp, ug_final)
        rep.add(f"확정: {user_final} ({fmt_int(vstats.user_rows)}행), {ug_final} ({fmt_int(vstats.ug_rows)}행)" + (f" / 기존 파일 교체: {replaced}" if replaced else " / 신규 생성"))
        rep.add(f"SHA-256: user.csv={sha256(user_final)[:16]}, user_game.csv={sha256(ug_final)[:16]}")
        rep.add("MySQL 에는 접속/적재하지 않았다. 적재는 별도 단계에서 진행한다.")
    else:
        for p in (user_tmp, ug_tmp):
            if p.exists():
                p.unlink()
        rep.add("검증 실패로 임시 파일을 삭제했고 기존 user.csv/user_game.csv(있다면)는 변경하지 않았다. 위 FAIL 원인을 확인하세요.")
        for t in v.fails():
            rep.add(f"  FAIL: {t}")

    text = "\n".join(header) + "\n" + rep.text()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(text, encoding="utf-8")
    print(text)
    log(f"완료 ({time.time() - t0:.1f}초)")
    return 0 if final_ok else 1


if __name__ == "__main__":
    sys.exit(main())
