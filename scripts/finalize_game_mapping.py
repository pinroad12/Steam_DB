"""SteamMate 게임 제목 매핑 최종 확정 스크립트 (읽기 전용, 보고서/후보 파일만 생성).

추가 데이터 확보나 새로운 정규화/퍼지 매칭은 하지 않는다. 이미 생성된 보고서의 후보를 정책에 따라 승인/예외 분리하고,
사용자 지정 수정/수동 매핑을 적용해 최종 매핑(v4)과 보존율을 계산한다.

정책
  1) 최신 game.csv 정보를 우선 사용한다. 기존 데이터는 덮어쓰지 않는다. 과거(steam.csv)는 명칭 매핑과 누락 게임 보충 후보에만 쓴다.
  2) game_title_mapping_v3_candidates.csv 의 상태별 처리
       baseline_confirmed            : 원칙적으로 유지 (아래 3) 의 수정 대상만 예외)
       historical_existing_appid     : 기존 DB AppID 로 승인
       historical_missing_appid      : 누락 게임 보충 후보로 승인
       baseline_review_hold:승인 권장 : 승인
       baseline_ambiguous:유력(추정)  : 유력 후보 승인
       그 외                         : 근거가 없으면 미매칭 유지
     예외(승인하지 않고 분리): 명백한 비게임 콘텐츠(사운드트랙/데모/SDK 등 강한 키워드, 소프트웨어 장르),
     다른 시리즈 작품(숫자 불일치 + 출시일 큰 차이), 다른 DB 후보와의 충돌, DB 에 후보 AppID 없음, 근거 부족.
  3) 기존 확정 매칭 충돌 수정
       - 사용자 지정 5건(Dead Space, Call of Duty, Lords Of The Fallen, Prototype, Overlord)은 지정 AppID 로 수정한다.
       - 나머지는 '명백히 다른 작품'일 때만 수정한다: 동일 제목의 과거 AppID 가 하나뿐이고, 기존 매칭 AppID 가 과거 데이터에 없으며,
         연도 차이가 5년 이상이고, 사용자 데이터의 관측 기간(확정 매칭 게임의 출시 연도 분포에서 파일 기반으로 도출한 절단 연도) 이후에
         출시된 AppID 일 때. 출시일 차이만으로는 수정하지 않는다. 동일 AppID 의 명칭 변경(T3)은 최신 DB 정보를 유지한다.
         --explicit-overrides-only 로 사용자 지정 5건만 수정할 수 있다.
  4) 외부 조사(steamdb, 사용자 제공) 수동 매핑 11건: 원본 제목과 DB/과거 데이터의 이름을 대조하고 AppID 를 조회한다.
       DB 존재 -> DB 정보 사용 / 없으면 steam.csv 조회 / 둘 다 없으면 external_metadata_required.csv.
       멀티플레이 제목은 DB 이름에 Multiplayer 표기가 없어도 '짝이 되는 싱글 AppID 가 다른 AppID 로 매핑되고 현재 DB 이름이 같은'
       경우에만 승인한다. 싱글/멀티 AppID 를 통합하지 않는다.
  5) 누락 게임은 DB 에 없는 승인 AppID 만 대상으로 steam.csv 의 확인 가능한 값만 스키마에 맞춰 구성한다.
       release_date 는 YYYY-MM-DD 로 파싱된 값만, price/avg_playtime/header_image 는 NULL(통화/단위/원천 미확인).
       장르/태그/카테고리는 기존 테이블 이름과 대소문자 무시로 일치하면 기존 ID 를 재사용하고, 없는 이름은 신규 이름으로만 출력한다.

사용 예:
    python scripts/finalize_game_mapping.py
    python scripts/finalize_game_mapping.py --explicit-overrides-only

생성 파일 (data/reports/, CSV 는 UTF-8 BOM)
  game_title_mapping_v4.csv, supplemental_game_candidates.csv, external_metadata_required.csv,
  remaining_priority_games.csv, final_mapping_report.txt

하지 않는 것: 원본/전처리/기존 보고서·매핑 파일 수정, MySQL 접속·적재, 인터넷 접근, 불확실한 매칭의 강제 확정(90% 목표 포함).
"""

import argparse
import csv
import re
import sys
import time
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inspect_users as iu  # noqa: E402
import match_users as mu  # noqa: E402
import match_historical_games as mh  # noqa: E402

fmt_int, fnum, pct = iu.fmt_int, iu.fnum, iu.pct
OUT_FILES = (
    "game_title_mapping_v4.csv",
    "supplemental_game_candidates.csv",
    "external_metadata_required.csv",
    "remaining_priority_games.csv",
    "final_mapping_report.txt",
)
NEEDED_INPUTS = (
    "game_title_mapping_v3_candidates.csv", "historical_match_conflicts.csv", "historical_existing_matches.csv",
    "historical_manual_mapping_priority.csv",
)
ST_CONFIRMED = "baseline_confirmed"
ST_EXISTING = "historical_existing_appid"
ST_MISSING = "historical_missing_appid"
ST_HOLD_OK = "baseline_review_hold:승인 권장"
ST_AMB_OK = "baseline_ambiguous:유력(추정)"
STEAMDB_URL = "https://steamdb.info/app/{}/"
TARGET_RETENTION = 0.90

# 사용자가 지정한 입력 (계산 결과가 아니라 정책 입력이므로 상수로 둔다)
EXPLICIT_OVERRIDES = (
    ("Dead Space", 1693980, 17470),
    ("Call of Duty", 1938090, 2620),
    ("Lords Of The Fallen", 1501750, 265300),
    ("Prototype", 1940180, 10150),
    ("Overlord", 3183850, 11450),
)
EXTERNAL_MAPPINGS = (
    ("Call of Duty Modern Warfare 2 - Multiplayer", 10190),
    ("Football Manager 2013", 207890),
    ("Football Manager 2012", 71270),
    ("Football Manager 2014", 231670),
    ("Football Manager 2015", 295270),
    ("Call of Duty Modern Warfare 3 - Multiplayer", 42690),
    ("Call of Duty Black Ops - Multiplayer", 42710),
    ("Call of Duty Black Ops II - Multiplayer", 202990),
    ("Football Manager 2010", 34000),
    ("Football Manager 2011", 34220),
    ("Football Manager 2009", 10540),
)
RULE_MIN_YEAR_GAP = 5
EXCLUDE_FROM_PRIORITY = {"DLC/확장팩", "데모/베타", "사운드트랙/부가자료", "소프트웨어/도구"}
FAR_RELEASE_DAYS = 365


# --------------------------------------------------------------------------- #
# 유틸
# --------------------------------------------------------------------------- #
def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def to_int(s):
    s = (s or "").strip()
    return int(s) if re.fullmatch(r"\d+", s) else None


def year_of(s):
    m = re.search(r"(\d{4})-\d{2}-\d{2}", s or "")
    return int(m.group(1)) if m else None


def load_name_ids(path, id_col, name_col):
    out = {}
    for row in read_csv(path):
        out.setdefault(row[name_col].casefold(), int(row[id_col]))
    return out


def nongame_words(key):
    flags = mu.strict_flags(key)
    return sorted({w for ws in flags.values() for w in ws} & mh.NONGAME_STRONG)


def period_evidence(v3_rows, games, conflict_titles):
    """확정 매칭 게임(출시 연도별 제목 수)으로 사용자 데이터의 관측 기간 절단 연도를 도출한다. (통계적 근거)"""
    counts = Counter()
    for r in v3_rows:
        if r["v3_status"] != ST_CONFIRMED or r["raw_title"] in conflict_titles:
            continue
        gid = to_int(r["baseline_game_id"])
        y = year_of(games.meta[gid][1]) if gid in games.meta else None
        if y and y >= 2000:
            counts[y] += 1
    if not counts:
        return counts, None, 0
    peak_year, peak = max(counts.items(), key=lambda kv: (kv[1], -kv[0]))
    cutoff = peak_year
    while counts.get(cutoff + 1, 0) >= 0.25 * peak:
        cutoff += 1
    return counts, cutoff, peak


# --------------------------------------------------------------------------- #
# 결정 로직
# --------------------------------------------------------------------------- #
def decide_all(ctx):
    games, h = ctx.games, ctx.h
    v3 = ctx.v3
    dec = {}
    for t, r in v3.items():
        dec[t] = SimpleNamespace(status="unmatched_retained", approval="not_approved", gid=None, method="none",
                                 source="", basis="", exception="", changed_from=None, kind="")

    def gname(gid):
        if gid in games.meta:
            return games.meta[gid][0]
        return h.by_appid[gid].name if gid in h.by_appid else ""

    def genres_of(gid):
        g = set(ctx.db_genres.get(gid, set()))
        if gid in h.by_appid:
            g |= set(h.by_appid[gid].genres)
        return g

    def check_exception(t, gid, kind, extra=None):
        key = mu.extended_key(t)
        nw = nongame_words(key)
        if nw:
            return f"명백한 비게임 콘텐츠 키워드 {nw}"
        if nw := nongame_words(mu.extended_key(gname(gid))):
            return f"후보 AppID 제목에 비게임 키워드 {nw}"
        soft = sorted(g for g in genres_of(gid) if g.casefold() in mh.SOFTWARE_GENRES)
        if soft:
            return f"소프트웨어 계열 장르 {soft}"
        if gid not in games.meta and gid not in h.by_appid:
            return "후보 AppID 가 DB/과거 데이터 모두에 없음"
        if kind in ("A", "hold", "amb") and gid not in games.meta:
            return "후보 AppID 가 현재 DB 에 없음"
        if extra:
            return extra
        return ""

    # (1) 기존 확정
    for t, r in v3.items():
        if r["v3_status"] == ST_CONFIRMED:
            gid = to_int(r["baseline_game_id"])
            dec[t].status, dec[t].approval, dec[t].gid = "retained_baseline", "approved", gid
            dec[t].method = "baseline_" + r["baseline_status"]
            dec[t].source = "game.csv"
            dec[t].basis = "기존 확정 매칭 유지(정규화 키 일치, 단일 AppID)"

    # (2) 기존 확정 충돌 수정
    conflicts = {c["raw_title"]: c for c in ctx.conflicts}
    explicit = {t: (old, new) for t, old, new in EXPLICIT_OVERRIDES}
    ctx.override_log = []
    for t, (old, new) in explicit.items():
        d = dec.get(t)
        if d is None or d.status != "retained_baseline":
            ctx.override_log.append(SimpleNamespace(title=t, old=old, new=new, applied=False, kind="사용자 지정",
                                                    reason="기존 확정 매칭 상태가 아니어서 적용하지 않음"))
            continue
        if d.gid != old:
            ctx.override_log.append(SimpleNamespace(title=t, old=old, new=new, applied=False, kind="사용자 지정",
                                                    reason=f"현재 기준선 AppID({d.gid})가 지정한 이전 AppID({old})와 달라 적용하지 않음"))
            continue
        if new not in games.meta and new not in h.by_appid:
            ctx.override_log.append(SimpleNamespace(title=t, old=old, new=new, applied=False, kind="사용자 지정",
                                                    reason="새 AppID 가 DB/과거 데이터에 없음"))
            continue
        c = conflicts.get(t, {})
        d.status, d.approval, d.changed_from, d.gid = "changed_baseline", "approved_changed", old, new
        d.method, d.source = "conflict_override_user_directive", "game.csv" if new in games.meta else "steam.csv"
        d.basis = (f"사용자 지정 원작 혼동 수정. 동일 제목의 과거 데이터 AppID {c.get('historical_ids_same_title', '')} "
                   f"({c.get('historical_release_dates_same_title', '')}), 기존 매칭 AppID {old} 출시 {c.get('current_release_date', '')}")
        ctx.override_log.append(SimpleNamespace(title=t, old=old, new=new, applied=True, kind="사용자 지정", reason=d.basis))

    ctx.rule_candidates = []
    if not ctx.args.explicit_overrides_only and ctx.cutoff is not None:
        for t, c in conflicts.items():
            if t in explicit or not c["conflict_types"].startswith("T1") or "T2" in c["conflict_types"]:
                continue
            d = dec[t]
            if d.status != "retained_baseline":
                continue
            ids = [to_int(x) for x in c["historical_ids_same_title"].split("|") if x]
            hy = year_of(c["historical_release_dates_same_title"])
            gy = year_of(c["current_release_date"])
            gap = to_int(c["release_year_gap"])
            in_hist = c["baseline_gid_in_historical"] != "0"
            conds = [
                (len(ids) == 1, f"동일 제목 과거 AppID {len(ids)}개"),
                (bool(ids) and ids[0] != d.gid, "과거 AppID 가 기존 AppID 와 다름"),
                (not in_hist, "기존 AppID 가 과거 데이터에 없음"),
                (gap is not None and gap >= RULE_MIN_YEAR_GAP, f"연도 차 {gap}년(기준 {RULE_MIN_YEAR_GAP}년 이상)"),
                (hy is not None and hy <= ctx.cutoff + 1, f"과거 AppID 출시 {hy}년(절단 연도 {ctx.cutoff}+1 이하)"),
                (gy is not None and gy >= ctx.cutoff + 2, f"기존 AppID 출시 {gy}년(절단 연도 {ctx.cutoff}+2 이상)"),
            ]
            ok = all(x for x, _ in conds)
            why = ("전 조건 충족: " if ok else "미충족 조건 있음 -> 수정하지 않음: ") + "; ".join(
                f"{'O' if x else 'X'} {text}" for x, text in conds) + f" (과거 AppID {ids}, 기존 AppID {d.gid})"
            ctx.rule_candidates.append((t, ok, why, ids[0] if ids else None))
            if not ok:
                continue
            new = ids[0]
            if new not in games.meta and new not in h.by_appid:
                continue
            old = d.gid
            d.status, d.approval, d.changed_from, d.gid = "changed_baseline", "approved_changed", old, new
            d.method, d.source = "conflict_override_rule_period_evidence", "game.csv" if new in games.meta else "steam.csv"
            d.basis = "명백한 다른 작품(시기 불일치) 규칙 수정: " + why
            ctx.override_log.append(SimpleNamespace(title=t, old=old, new=new, applied=True, kind="규칙(시기 근거)", reason=d.basis))

    # (3) 후보 승인 / 예외
    ctx.exceptions = []
    for t, r in v3.items():
        st = r["v3_status"]
        d = dec[t]
        if d.status != "unmatched_retained":
            continue
        cand = to_int(r["candidate_appid_for_review"])
        if st == ST_EXISTING:
            ex = check_exception(t, cand, "A")
            e = ctx.exist.get(t, {})
            if not ex and mu.numeric_signature(t) != mu.numeric_signature(gname(cand)):
                gap = to_int(e.get("release_diff_days"))
                if gap is not None and gap > FAR_RELEASE_DAYS:
                    ex = f"숫자 불일치 + 과거/현재 출시일 차 {gap}일(다른 시리즈 작품 가능성)"
            if not ex and e.get("other_appid_candidates_in_current_db"):
                ex = f"기존 DB 의 다른 표기차이 후보와 충돌 {e['other_appid_candidates_in_current_db']}"
            kind, method, src = "A", "historical_existing_appid", "game.csv(+steam.csv 명칭 근거)"
            basis = f"과거 제목 일치 + 기존 DB AppID {cand} 존재. {r['evidence_notes']}"
        elif st == ST_MISSING:
            ex = check_exception(t, cand, "B")
            kind, method, src = "B", "historical_missing_appid", "steam.csv"
            basis = f"과거 제목 일치(근거 제한). 기존 DB 에 AppID {cand} 없음 -> 누락 게임 보충 후보"
        elif st == ST_HOLD_OK:
            ex = check_exception(t, cand, "hold")
            kind, method, src = "hold", "review_hold_approved", "game.csv"
            basis = "검토 보류 '승인 권장': 양쪽 제목 에디션 표기 동일, 단일 AppID"
        elif st == ST_AMB_OK:
            ex = check_exception(t, cand, "amb")
            kind, method, src = "amb", "ambiguous_top_candidate", "game.csv(+steam.csv 근거)"
            basis = "복수 AppID 중 유력 후보(점수 기반 추정). " + ctx.amb_basis.get((t, cand), "")
        else:
            continue
        if cand is None:
            ex = ex or "후보 AppID 정보 없음"
        if ex:
            d.status, d.exception, d.kind = "exception_held", ex, kind
            ctx.exceptions.append((t, st, cand, ex))
            continue
        d.status, d.approval, d.gid, d.method, d.source, d.basis, d.kind = (
            {"A": "approved_existing_appid", "B": "approved_supplemental", "hold": "approved_review_hold",
             "amb": "approved_ambiguous_top"}[kind], "approved", cand, method, src, basis, kind)

    # (4) 외부 조사 수동 매핑 (싱글/멀티 AppID 는 통합하지 않음)
    final_gid = {t: d.gid for t, d in dec.items() if d.gid is not None}
    key_to_titles = defaultdict(list)
    for t in v3:
        key_to_titles[mu.extended_key(t)].append(t)
    ctx.external_rows = []
    for t, gid in EXTERNAL_MAPPINGS:
        row = SimpleNamespace(title=t, gid=gid, found=t in v3, in_db=gid in games.meta, in_hist=gid in h.by_appid,
                              name_check="", sibling="", approved=False, reason="")
        row.db_name = games.meta[gid][0] if row.in_db else ""
        row.hist_name = h.by_appid[gid].name if row.in_hist else ""
        if not row.found:
            row.reason = "사용자 데이터에 해당 원본 제목 없음"
            ctx.external_rows.append(row)
            continue
        d = dec[t]
        if d.gid is not None and d.gid != gid:
            row.reason = f"이미 다른 AppID({d.gid})로 매핑됨 -> 외부 매핑으로 덮어쓰지 않음"
            ctx.external_rows.append(row)
            continue
        name = row.db_name or row.hist_name
        key = mu.extended_key(t)
        nw = nongame_words(key)
        if nw:
            row.reason = f"비게임 키워드 {nw}"
            ctx.external_rows.append(row)
            continue
        ok = True
        if name:
            code, _ = mh.name_relation(t, name)
            row.name_check = code
            name_ok = code in ("identical", "basic_normalized_equal", "notation_only") or code.startswith("db_title_longer")
            if not name_ok:
                ok = False
                if key.endswith(" multiplayer"):
                    sp_key = key[: -len(" multiplayer")].strip()
                    for st_ in key_to_titles.get(sp_key, []):
                        sg = final_gid.get(st_)
                        sname = games.meta[sg][0] if sg in games.meta else ""
                        if sg is not None and sg != gid and sname and mu.extended_key(sname) == mu.extended_key(name):
                            row.sibling = (f"짝 싱글 제목 {st_!r} -> AppID {sg}, 현재 DB 이름 동일({sname!r}); "
                                           f"싱글({sg})/멀티({gid}) AppID 는 별개로 유지")
                            ok = True
                if not ok:
                    row.reason = f"원본 제목과 {'DB' if row.in_db else '과거'} 이름 불일치({code}) 이고 싱글/멀티 짝 근거 없음"
        else:
            row.name_check = "대조 불가(DB/과거 데이터 모두 없음; steamdb 페이지명은 오프라인 확인 불가)"
        row.approved = ok
        ctx.external_rows.append(row)
        if ok:
            d.status, d.approval, d.gid = "approved_external_manual", "approved", gid
            d.method, d.kind = "external_manual_mapping", "ext"
            d.source = ("game.csv" if row.in_db else "steam.csv" if row.in_hist else "steamdb(사용자 제공, 오프라인 미검증)")
            d.basis = (f"사용자 제공 외부 조사 {STEAMDB_URL.format(gid)}. 이름 대조: {row.name_check}"
                       + (f" / {row.sibling}" if row.sibling else ""))
            final_gid[t] = gid
        else:
            d.status, d.exception, d.kind = "exception_held", row.reason, "ext"
            ctx.exceptions.append((t, "external", gid, row.reason))

    # (5) 싱글/멀티 AppID 통합 방지 점검: 같은 AppID 에 '멀티' 표기 차이가 있는 두 제목이 묶이면 뒤 항목을 보류
    by_gid = defaultdict(list)
    for t, d in dec.items():
        if d.gid is not None:
            by_gid[d.gid].append(t)
    ctx.spmp_collisions = []
    for gid, ts in by_gid.items():
        if len(ts) < 2:
            continue
        keys = {t: mu.extended_key(t) for t in ts}
        mp = [t for t in ts if keys[t].endswith(" multiplayer")]
        sp = [t for t in ts if t not in mp]
        if mp and sp:
            ctx.spmp_collisions.append((gid, mp, sp))
            for t in mp:
                d = dec[t]
                d.status, d.approval, d.exception = "exception_held", "not_approved", f"싱글({sp})과 동일 AppID {gid} 로 묶여 보류"
                d.gid = None
    return dec


# --------------------------------------------------------------------------- #
# 보충 게임 / 외부 메타데이터 필요 목록
# --------------------------------------------------------------------------- #
def metadata_state(d, ctx):
    if d.gid is None:
        return ""
    if d.gid in ctx.games.meta:
        return "db"
    if d.gid in ctx.h.by_appid:
        return "hist_supplement"
    return "external_required"


def build_supplements(ctx, dec):
    h = ctx.h
    users_by_gid = defaultdict(set)
    title_gid = {t: d.gid for t, d in dec.items() if d.gid is not None and metadata_state(d, ctx) == "hist_supplement"}
    for (uid, title), _ in ctx.combos.items():
        g = title_gid.get(title)
        if g is not None:
            users_by_gid[g].add(uid)
    titles_by_gid = defaultdict(list)
    for t, g in title_gid.items():
        titles_by_gid[g].append(t)
    rows = []
    for gid, titles in titles_by_gid.items():
        r = h.by_appid[gid]
        ts = [ctx.title_stats[t] for t in titles]

        def split(names, ids):
            known = [(n, ids[n.casefold()]) for n in names if n.casefold() in ids]
            new = [n for n in names if n.casefold() not in ids]
            return known, new

        kg, ng = split(r.genres, ctx.genre_ids)
        kt, nt = split(r.tags, ctx.tag_ids)
        kc, nc = split(r.categories, ctx.category_ids)
        release = r.release.isoformat() if r.release else ""
        missing = ["price(통화 미확인)", "header_image(원천 없음)", "avg_playtime(단위 미확인)"]
        if not release:
            missing.append("release_date")
        rows.append({
            "game_id": gid, "game_name": r.name, "release_date": release, "price": "", "header_image": "", "avg_playtime": "",
            "price_raw_unverified": r.price_raw, "avg_playtime_raw_unverified": r.avg_raw,
            "genre_ids": "|".join(str(i) for _, i in dict.fromkeys(kg)), "genre_names_matched": "|".join(n for n, _ in kg),
            "genre_names_new(not_in_table)": "|".join(ng), "tag_ids": "|".join(str(i) for _, i in dict.fromkeys(kt)),
            "tag_names_new(not_in_table)": "|".join(nt), "category_ids": "|".join(str(i) for _, i in dict.fromkeys(kc)),
            "category_names_new(not_in_table)": "|".join(nc),
            "data_source": f"{h.path.name} line {r.line}", "metadata_source_note": "과거(2019) 데이터; 최신 game.csv 에 없는 AppID 보충용",
            "mapped_user_titles": " ; ".join(sorted(titles)), "approved_via": "|".join(sorted({dec[t].method for t in titles})),
            "n_users": len(users_by_gid[gid]), "n_user_game_combos": sum(s.users for s in ts),
            "total_play_hours": iu.hours_out(sum((s.hours for s in ts), Decimal(0))),
            "null_or_unverified_fields": ",".join(missing), "name_length_ok": int(len(r.name) <= ctx.limits.name_len),
            "note": "실제 추가/적재하지 않음. 없는 값은 생성하지 않음",
        })
    rows.sort(key=lambda x: (-x["total_play_hours"], x["game_id"]))
    return rows


SUPP_FIELDS = ["game_id", "game_name", "release_date", "price", "header_image", "avg_playtime", "price_raw_unverified",
               "avg_playtime_raw_unverified", "genre_ids", "genre_names_matched", "genre_names_new(not_in_table)",
               "tag_ids", "tag_names_new(not_in_table)", "category_ids", "category_names_new(not_in_table)",
               "data_source", "metadata_source_note", "mapped_user_titles", "approved_via", "n_users",
               "n_user_game_combos", "total_play_hours", "null_or_unverified_fields", "name_length_ok", "note"]


def build_external_required(ctx, dec):
    rows = []
    users_by_gid = defaultdict(set)
    title_gid = {t: d.gid for t, d in dec.items() if d.gid is not None and metadata_state(d, ctx) == "external_required"}
    for (uid, title), _ in ctx.combos.items():
        g = title_gid.get(title)
        if g is not None:
            users_by_gid[g].add(uid)
    for t, g in sorted(title_gid.items(), key=lambda kv: -float(ctx.title_stats[kv[0]].hours)):
        st = ctx.title_stats[t]
        ext = next((x for x in ctx.external_rows if x.title == t), None)
        rows.append({
            "game_id": g, "mapped_user_titles": t, "source_url": STEAMDB_URL.format(g),
            "source_note": "사용자 제공 외부 조사(steamdb); 이 스크립트는 인터넷에 접근하지 않아 미검증",
            "in_current_db": 0, "in_historical": 0, "name_check": ext.name_check if ext else "",
            "required_fields": "game_name(공식명 확인 필요),release_date,price,header_image,avg_playtime,genres,tags,categories",
            "n_users": len(users_by_gid[g]), "n_user_game_combos": st.users, "total_play_hours": iu.hours_out(st.hours),
            "approval_status": "mapping_approved_metadata_pending",
            "note": "메타데이터를 임의로 생성하지 않음. 확보 후에만 game 테이블 보충 가능",
        })
    return rows


EXT_FIELDS = ["game_id", "mapped_user_titles", "source_url", "source_note", "in_current_db", "in_historical", "name_check",
              "required_fields", "n_users", "n_user_game_combos", "total_play_hours", "approval_status", "note"]


# --------------------------------------------------------------------------- #
# 보존율 시나리오 / 검증
# --------------------------------------------------------------------------- #
def scenario_maps(ctx, dec):
    s0 = {t: to_int(r["baseline_game_id"]) for t, r in ctx.v3.items() if r["v3_status"] == ST_CONFIRMED}
    f1, f2, f3 = {}, {}, {}
    for t, d in dec.items():
        if d.gid is None:
            continue
        st = metadata_state(d, ctx)
        if st == "db":
            f1[t] = f2[t] = f3[t] = d.gid
        elif st == "hist_supplement":
            f2[t] = f3[t] = d.gid
        else:
            f3[t] = d.gid
    return {"S0": s0, "F1": f1, "F2": f2, "F3": f3}


SCEN_LABEL = {
    "S0": "기존 기준선(baseline 확정만)",
    "F1": "최종-DB 존재 AppID(메타데이터 보충 불필요)",
    "F2": "F1 + 누락 게임 보충(steam.csv 로 메타데이터 확보 가능분)",
    "F3": "F2 + 외부 조사 AppID(메타데이터 확보 가정, 예상)",
}


def section_scenarios(rep, ctx, maps, evs):
    tot, nt = ctx.totals, len(ctx.title_stats)
    rep.section("6. 검증: 보존율 / 조건 충족 사용자 / 충돌")
    rep.add("S0=기존 기준선, F1=메타데이터 보충이 필요 없는 확정/승인분, F2=보충 완료(steam.csv 에서 확보 가능한 메타데이터 기준), F3=외부 조사 AppID 메타데이터 확보를 '가정'한 예상치.")
    rep.add("중복 play 기록은 기존과 동일하게 (사용자,제목) 최댓값을 사용했다.")
    names = list(maps)
    rep.add(f"  {'지표':<38}" + "".join(f"{n:>14}" for n in names))

    def line(label, fn):
        rep.add(f"  {label:<38}" + "".join(f"{fn(evs[n]):>14}" for n in names))

    line("매핑 제목 수", lambda e: fmt_int(e.titles))
    line("제목 매칭률", lambda e: mu.ratio_fmt(e.titles / nt))
    line("행동 레코드 보존율", lambda e: mu.ratio_fmt(e.rows / tot.rows))
    line("사용자-게임 관계 보존율", lambda e: mu.ratio_fmt(e.combos / tot.combos))
    line("AppID 통합 후 관계 수", lambda e: fmt_int(e.pairs))
    line("플레이 시간 보존율(합산)", lambda e: mu.ratio_fmt(float(e.hours / tot.hours)))
    line("플레이 시간 보존율(AppID 통합 최댓값)", lambda e: mu.ratio_fmt(float(e.hours_max_policy / tot.hours)))
    line("보존된 사용자 수", lambda e: fmt_int(e.users_after))
    line("기록이 전부 누락된 사용자", lambda e: fmt_int(e.lost_users))
    line(f"보유 게임 {iu.MIN_OWNED}개 이상", lambda e: fmt_int(e.cond["owned"]))
    line(f"플레이 게임 {iu.MIN_PLAYED}개 이상", lambda e: fmt_int(e.cond["played"]))
    line(f"총 플레이 {iu.MIN_HOURS}시간 이상", lambda e: fmt_int(e.cond["hours"]))
    line("세 조건 모두 충족", lambda e: fmt_int(e.cond["all"]))
    for n in names:
        rep.add(f"  {n}: {SCEN_LABEL[n]}")
    rep.sub("목표 대비 (90% 이상은 목표일 뿐, 불확실한 매칭을 강제하지 않았다)")
    for n in ("F1", "F2", "F3"):
        r = float(evs[n].hours / tot.hours)
        rep.add(f"  {n} 플레이 시간 보존율 {mu.ratio_fmt(r)} -> 90% 대비 {(r - TARGET_RETENTION) * 100:+.2f}%p")
    rep.sub("AppID 충돌 / 중복 집계 검증")
    for line_ in ctx.checks:
        rep.add("  " + line_)


def run_checks(ctx, dec, maps, evs):
    checks = []
    checks.append(f"모든 제목이 정확히 한 개의 최종 결정을 가짐: {'통과' if len(dec) == len(ctx.v3) else '실패'} ({fmt_int(len(dec))}/{fmt_int(len(ctx.v3))})")
    s0, f1, f2, f3 = (maps[k] for k in ("S0", "F1", "F2", "F3"))
    mono = set(f1) <= set(f2) <= set(f3)
    checks.append(f"F1 ⊆ F2 ⊆ F3 (증분 집합이 서로 겹치지 않음): {'통과' if mono else '실패'}")
    changed = {t for t, d in dec.items() if d.status == "changed_baseline"}
    lost = [t for t in s0 if t not in f1 and t not in changed]
    checks.append(f"기준선 확정 중 최종에서 사라진 제목(예외 보류 제외): {len(lost)}건 {'통과' if not lost else '확인 필요: ' + ', '.join(lost[:5])}")
    held_base = [t for t in s0 if dec[t].status == "exception_held"]
    checks.append(f"기준선 확정이 예외로 보류된 건수: {len(held_base)}")
    sum_ok = all(sum((ctx.title_stats[t].hours for t in m), Decimal(0)) == evs[k].hours for k, m in maps.items())
    sum_ok = sum_ok and all(sum(u.hours_after for u in evs[k].cov.values()) == evs[k].hours for k in maps)
    checks.append(f"플레이 시간 합 = 매핑 제목 시간 합 = 사용자별 합(이중 집계 없음): {'통과' if sum_ok else '실패'}")
    by_gid = defaultdict(list)
    for t, d in dec.items():
        if d.gid is not None:
            by_gid[d.gid].append(t)
    multi = {g: ts for g, ts in by_gid.items() if len(ts) > 1}
    checks.append(f"여러 원본 제목이 같은 AppID 로 묶인 AppID: {fmt_int(len(multi))}개 / 초과 제목 {fmt_int(sum(len(v) - 1 for v in multi.values()))}개 (사용자별 통합 후 관계 수는 위 표의 'AppID 통합 후 관계 수')")
    e = evs["F3"]
    checks.append(f"F3 에서 같은 사용자+AppID 로 합쳐지는 쌍 {fmt_int(e.collision_pairs)}개 / 합산 {fnum(float(e.hours))}h vs 최댓값 {fnum(float(e.hours_max_policy))}h (차이 {fnum(float(e.hours - e.hours_max_policy))}h)")
    checks.append(f"싱글/멀티 AppID 통합 시도 점검: 충돌 {len(ctx.spmp_collisions)}건 {'(통과)' if not ctx.spmp_collisions else '(해당 멀티 매핑은 보류)'}")
    checks.append(f"총 플레이 시간 초과 없음: {'통과' if evs['F3'].hours <= ctx.totals.hours else '실패'}")
    sum_rows = sum(s.rows for s in ctx.title_stats.values())
    checks.append(f"v3 후보 파일의 레코드 합과 원본 집계 일치: {'통과' if sum(int(r['n_records']) for r in ctx.v3.values()) == sum_rows else '확인 필요'}")
    ctx.multi_gid = multi
    return checks


# --------------------------------------------------------------------------- #
# 보고서
# --------------------------------------------------------------------------- #
def report_sections(rep, ctx, dec, maps, evs, supp_rows, ext_rows, remaining):
    ts, tot = ctx.title_stats, ctx.totals
    games = ctx.games
    rep.add("SteamMate 게임 제목 최종 매핑 검토 보고서 (후보 확정용 보고서, 데이터 변경/적재 없음)")
    rep.section("1. 정책 및 입력")
    rep.add(f"실행 시각: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    rep.add("정책: 최신 game.csv 우선, 기존 데이터 덮어쓰기 금지, 과거 데이터는 명칭 매핑/누락 게임 보충용, 스키마 변경 없음, 새 정규화/퍼지 매칭 없음.")
    if ctx.hist_note:
        rep.add(f"[주의] {ctx.hist_note}")
    c = Counter(r["v3_status"] for r in ctx.v3.values())
    rep.add(f"입력 v3 후보 파일 {fmt_int(len(ctx.v3))}개 제목. 상태별: " + ", ".join(f"{k}={fmt_int(v)}" for k, v in sorted(c.items())))
    rep.add(f"사용자 {fmt_int(len(evs['S0'].cov))}명 / 조합 {fmt_int(tot.combos)} / 플레이 시간 {fnum(float(tot.hours))}h")

    rep.section("2. 기존 확정 매칭 충돌 처리 (기존 매핑 변경 건수와 근거)")
    rep.add("[사용자 데이터 관측 기간에 대한 파일 기반 근거] 기존 확정 매칭 게임의 출시 연도별 제목 수(충돌 후보 제외):")
    peak_note = f"절단 연도 = 최대 연도({ctx.peak}건)의 25% 이상인 마지막 연속 연도 = {ctx.cutoff}"
    for y in sorted(ctx.year_counts):
        if y >= 2010:
            rep.add(f"    {y}: {fmt_int(ctx.year_counts[y])}")
    rep.add(f"  {peak_note}. 이는 통계적 추정이며 정확한 수집 시점은 파일로 확인되지 않는다. 출시일 차이만으로는 수정하지 않았다.")
    applied = [o for o in ctx.override_log if o.applied]
    rep.add(f"기존 확정 매핑 변경: {len(applied)}건 (사용자 지정 {sum(1 for o in applied if o.kind == '사용자 지정')}, 규칙(시기 근거) {sum(1 for o in applied if o.kind.startswith('규칙'))})")
    for o in ctx.override_log:
        st = ts[o.title]
        mark = "적용" if o.applied else "미적용"
        newname = games.meta[o.new][0] if o.new in games.meta else (ctx.h.by_appid[o.new].name if o.new in ctx.h.by_appid else "?")
        oldname = games.meta[o.old][0] if o.old in games.meta else "?"
        rep.add(f"  [{mark}/{o.kind}] {o.title!r}: {o.old}({oldname!r}) -> {o.new}({newname!r}) | 사용자 {fmt_int(st.users)}, {fnum(float(st.hours))}h")
        rep.add(f"        근거: {o.reason}")
    kept = [(t, ok, why) for t, ok, why, _ in ctx.rule_candidates if not ok]
    rep.add(f"기타 T1 충돌 후보 중 수정하지 않고 유지한 것: {len(kept)}건 (근거 부족: 과거 AppID 복수 / 기존 AppID 가 과거에도 존재 / 시기 근거 미충족 / 연도 차 부족)")
    for t, ok, why in kept[:15]:
        rep.add(f"    유지 {t!r}: {why}")
    other = Counter(k.split(" ")[0] for c_ in ctx.conflicts for k in c_["conflict_types"].split(" | "))
    rep.add("  T3(동일 AppID 명칭 변경)은 최신 DB 정보를 유지했다. 충돌 유형 합계: " + ", ".join(f"{k}={v}" for k, v in sorted(other.items())))

    rep.section("3. 후보 처리 결과 (승인 / 예외 분리)")
    rows = [("baseline_confirmed(유지)", ST_CONFIRMED), ("historical_existing_appid", ST_EXISTING),
            ("historical_missing_appid", ST_MISSING), ("review_hold 승인 권장", ST_HOLD_OK), ("ambiguous 유력(추정)", ST_AMB_OK)]
    rep.add(f"  {'구분':<28}{'후보':>7}{'승인/유지':>10}{'예외 보류':>10}{'승인 플레이 시간(h)':>20}")
    for label, st in rows:
        titles = [t for t, r in ctx.v3.items() if r["v3_status"] == st]
        ok = [t for t in titles if dec[t].gid is not None]
        ex = [t for t in titles if dec[t].status == "exception_held"]
        hrs = sum((ts[t].hours for t in ok), Decimal(0))
        rep.add(f"  {label:<28}{fmt_int(len(titles)):>7}{fmt_int(len(ok)):>10}{fmt_int(len(ex)):>10}{fnum(float(hrs)):>20}")
    rest = [t for t, r in ctx.v3.items() if r["v3_status"] not in {x[1] for x in rows}]
    rep.add(f"  그 외(미매칭/판단 불가/추가 검토/충돌): {fmt_int(len(rest))}개 -> 근거가 없으면 미매칭 유지(외부 수동 매핑 제외)")
    rep.add("  예외 분류 기준: 비게임 강한 키워드·소프트웨어 장르, 숫자 불일치+출시일 큰 차이(다른 시리즈), 다른 DB 후보와의 충돌, 후보 AppID 가 DB 에 없음.")
    rep.add(f"  예외 보류 {len(ctx.exceptions)}건" + (":" if ctx.exceptions else " (해당 없음)"))
    for t, st, cand, ex in ctx.exceptions[:30]:
        rep.add(f"    {t!r} [{st}] 후보 {cand}: {ex}")
    approvals = Counter(d.method for d in dec.values() if d.approval.startswith("approved"))
    rep.add("  최종 승인 방식 분포: " + ", ".join(f"{k}={fmt_int(v)}" for k, v in approvals.most_common()))
    rep.add("  [참고] GTA IV(12210)처럼 과거/현재 출시일 차가 큰 승인도 있다(같은 AppID 재출시). 출시일 차이만으로 제외하지 않았으며 v4 CSV 의 판단 근거 열에 남겼다.")

    rep.section("4. 외부 조사 기반 수동 매핑 (출처: steamdb, 사용자 제공 / 오프라인 미검증)")
    for x in ctx.external_rows:
        st = ts[x.title] if x.found else None
        where = "game.csv" if x.in_db else "steam.csv" if x.in_hist else "DB/과거 모두 없음"
        rep.add(f"  {x.title!r} -> AppID {x.gid} [{STEAMDB_URL.format(x.gid)}]")
        rep.add(f"      조회: {where}" + (f" / DB 이름 {x.db_name!r}" if x.db_name else "") + (f" / 과거 이름 {x.hist_name!r}" if x.hist_name else ""))
        rep.add(f"      이름 대조: {x.name_check or '-'}" + (f" / {x.sibling}" if x.sibling else ""))
        rep.add(f"      결과: {'승인' if x.approved else '보류(' + x.reason + ')'}" + (f" | 사용자 {fmt_int(st.users)}, {fnum(float(st.hours))}h" if st else ""))
    n_db = sum(1 for x in ctx.external_rows if x.approved and x.in_db)
    n_h = sum(1 for x in ctx.external_rows if x.approved and not x.in_db and x.in_hist)
    n_e = sum(1 for x in ctx.external_rows if x.approved and not x.in_db and not x.in_hist)
    rep.add(f"  승인 {n_db + n_h + n_e}건: DB 존재 {n_db}, 과거에서만 {n_h}, 메타데이터 필요(external_metadata_required.csv) {n_e}")
    rep.add("  싱글/멀티 AppID 는 통합하지 않았다. 멀티 제목의 현재 DB 이름에는 'Multiplayer' 표기가 없으므로(싱글 AppID 와 동일 이름) 그 사실을 근거와 함께 기록했다.")

    rep.section("5. 누락 게임 메타데이터 (DB 에 없는 승인 AppID 만)")
    rep.add(f"과거 steam.csv 로 보충 가능한 AppID {fmt_int(len(supp_rows))}개 / 외부 메타데이터 필요 AppID {fmt_int(len(ext_rows))}개 (실제 추가/적재하지 않음)")
    if supp_rows:
        n = len(supp_rows)
        rep.add(f"  관련 조합 {fmt_int(sum(r['n_user_game_combos'] for r in supp_rows))}, 플레이 시간 {fnum(sum(r['total_play_hours'] for r in supp_rows))}h")
        for label, fn in (("game_id/game_name(필수)", lambda r: True), ("release_date(YYYY-MM-DD 확인)", lambda r: bool(r["release_date"])),
                          ("price(통화 미확인 -> NULL)", lambda r: False), ("header_image(원천 없음 -> NULL)", lambda r: False),
                          ("avg_playtime(단위 미확인 -> NULL)", lambda r: False), ("장르 ID 재사용 1개 이상", lambda r: bool(r["genre_ids"])),
                          ("태그 ID 재사용 1개 이상", lambda r: bool(r["tag_ids"])), ("카테고리 ID 재사용 1개 이상", lambda r: bool(r["category_ids"]))):
            k = sum(1 for r in supp_rows if fn(r))
            rep.add(f"  {label:<34}: {fmt_int(k):>5} / {fmt_int(n)} ({pct(k, n)})")
        for key, lab in (("genre_names_new(not_in_table)", "장르"), ("tag_names_new(not_in_table)", "태그"), ("category_names_new(not_in_table)", "카테고리")):
            cnt = Counter(x for r in supp_rows for x in r[key].split("|") if x)
            rep.add(f"  기존 {lab} 테이블에 없는 신규 이름(생성하지 않음): {fmt_int(len(cnt))}개 " + ", ".join(f"{k}({v})" for k, v in cnt.most_common(8)))
        rep.add("  상위 10 (플레이 시간):")
        for r in supp_rows[:10]:
            rep.add(f"    AppID {r['game_id']} {r['game_name']!r} 출시 {r['release_date'] or '(미확인)'} | {fmt_int(r['n_users'])}명 / {fnum(r['total_play_hours'])}h")
    for x in ext_rows:
        rep.add(f"  외부 필요: AppID {x['game_id']} <- {x['mapped_user_titles']!r} | {fmt_int(x['n_users'])}명 / {fnum(x['total_play_hours'])}h")

    section_scenarios(rep, ctx, maps, evs)

    rep.section("7. 남은 주요 조사 대상 (최종 매핑 이후 미해결)")
    rep.add(f"미해결 제목 {fmt_int(ctx.remaining_total)}개 / 플레이 시간 {fnum(float(ctx.remaining_hours))}h ({pct(float(ctx.remaining_hours), float(tot.hours))}). 추가 정규화/퍼지 매칭은 수행하지 않았다.")
    rep.add(f"DLC/데모/사운드트랙/도구 추정 제목은 조사 우선순위에서 제외: {fmt_int(ctx.excluded_nongame)}개(추정, 키워드 기반)")
    for list_type, label in (("top10_play_hours", "플레이 시간 상위 10"), ("top10_users", "사용자 수 상위 10")):
        rep.sub(label)
        for r in [x for x in remaining if x["list_type"] == list_type]:
            rep.add(f"  {r['rank']:>2}. {r['raw_title']!r} | {fmt_int(r['n_users'])}명 / {fnum(r['total_play_hours'])}h | {r['v3_status']}")
            rep.add(f"       후보(과거 AppID): {r['historical_candidate_appids'] or '없음'} / 현재 DB 후보: {(r['current_db_candidates'] or '없음')[:120]}")
            rep.add(f"       {r['estimated_cause'] or '원인 정보 없음'} | 외부 조사 필요(추정): {r['external_research_needed_estimated'] or '-'}")

    rep.section("8. 종합")
    f1, f2, f3, s0 = (evs[k] for k in ("F1", "F2", "F3", "S0"))
    nt = len(ts)
    for n, e in (("기준선 S0", s0), ("F1", f1), ("F2(보충 완료)", f2), ("F3(보충 완료 가정, 예상)", f3)):
        rep.add(f"- {n}: 제목 {pct(e.titles, nt)}, 레코드 {mu.ratio_fmt(e.rows / tot.rows)}, 관계 {mu.ratio_fmt(e.combos / tot.combos)}, 플레이 시간 {mu.ratio_fmt(float(e.hours / tot.hours))}, 세 조건 충족 {fmt_int(e.cond['all'])}명.")
    rep.add(f"- 기존 매핑 변경 {len(applied)}건(전부 근거 기록), 추가 게임: 보충 후보 {fmt_int(len(supp_rows))}개 + 외부 메타데이터 필요 {fmt_int(len(ext_rows))}개.")
    gap = (float(f3.hours / tot.hours) - TARGET_RETENTION) * 100
    rep.add(f"- 90% 목표 대비(F3 예상 기준) {gap:+.2f}%p. 목표를 맞추기 위해 불확실한 매칭을 강제하지 않았으며, 남은 {fmt_int(ctx.remaining_total)}개 제목은 근거가 있을 때만 수동 매핑할 것.")
    rep.add("- 주의: 외부 조사 매핑은 사용자 제공 정보이며 오프라인 검증이 불가능하다. 사용자 ID 는 steam_id 로 확정되지 않았다.")


def mapping_rows(ctx, dec):
    out = []
    for t in sorted(ctx.v3, key=lambda t: (-float(ctx.title_stats[t].hours), t)):
        r, d = ctx.v3[t], dec[t]
        st = ctx.title_stats[t]
        gid = d.gid
        name = ""
        if gid is not None:
            name = ctx.games.meta[gid][0] if gid in ctx.games.meta else (ctx.h.by_appid[gid].name if gid in ctx.h.by_appid else "")
        base_gid = to_int(r["baseline_game_id"])
        out.append({
            "raw_title": t, "extended_key": r["extended_key"], "final_status": d.status, "approval_state": d.approval,
            "game_id": gid if gid is not None else "", "game_name": name, "metadata_state": metadata_state(d, ctx),
            "match_method": d.method, "data_source": d.source, "judgement_basis": d.basis,
            "exception_reason": d.exception, "v3_status": r["v3_status"],
            "baseline_game_id": base_gid if base_gid is not None else "",
            "changed_vs_baseline": int(d.changed_from is not None), "previous_game_id": d.changed_from if d.changed_from else "",
            "in_multi_title_appid": int(gid in ctx.multi_gid) if gid is not None else 0,
            "n_records": st.rows, "n_users": st.users, "n_played_users": st.played, "total_play_hours": iu.hours_out(st.hours),
        })
    return out


MAP_FIELDS = ["raw_title", "extended_key", "final_status", "approval_state", "game_id", "game_name", "metadata_state",
              "match_method", "data_source", "judgement_basis", "exception_reason", "v3_status", "baseline_game_id",
              "changed_vs_baseline", "previous_game_id", "in_multi_title_appid", "n_records", "n_users", "n_played_users",
              "total_play_hours"]


def remaining_list(ctx, dec):
    prio = {r["raw_title"]: r for r in ctx.prio_rows}
    rem = [t for t, d in dec.items() if d.gid is None]
    ctx.remaining_total = len(rem)
    ctx.remaining_hours = sum((ctx.title_stats[t].hours for t in rem), Decimal(0))
    keep = []
    excluded = 0
    for t in rem:
        cats = set(mu.strict_flags(mu.extended_key(t)))
        if cats & EXCLUDE_FROM_PRIORITY:
            excluded += 1
            continue
        keep.append(t)
    ctx.excluded_nongame = excluded
    ts = ctx.title_stats
    out = []
    for list_type, order in (("top10_play_hours", sorted(keep, key=lambda t: (-ts[t].hours, -ts[t].users, t))[:10]),
                             ("top10_users", sorted(keep, key=lambda t: (-ts[t].users, -ts[t].hours, t))[:10])):
        for i, t in enumerate(order, 1):
            p = prio.get(t, {})
            st = ts[t]
            out.append({
                "list_type": list_type, "rank": i, "raw_title": t, "v3_status": ctx.v3[t]["v3_status"],
                "final_status": dec[t].status, "exception_reason": dec[t].exception,
                "n_users": st.users, "n_played_users": st.played, "total_play_hours": iu.hours_out(st.hours),
                "share_of_total_play_hours_pct": round(float(st.hours) / (float(ctx.totals.hours) or 1.0) * 100, 4),
                "historical_candidate_appids": p.get("historical_candidate_appids", ctx.v3[t]["historical_candidate_appids"]),
                "current_db_candidates": p.get("current_db_candidates", ""),
                "estimated_cause": p.get("estimated_cause", ""),
                "external_research_needed_estimated": p.get("external_appid_research_needed_estimated", ""),
                "manual_priority_rank_prev": p.get("priority_rank", ""),
                "note": "추정 정보는 이전 보고서 기반. 추가 정규화/fuzzy 미수행",
            })
    return out


REMAIN_FIELDS = ["list_type", "rank", "raw_title", "v3_status", "final_status", "exception_reason", "n_users",
                 "n_played_users", "total_play_hours", "share_of_total_play_hours_pct", "historical_candidate_appids",
                 "current_db_candidates", "estimated_cause", "external_research_needed_estimated",
                 "manual_priority_rank_prev", "note"]


# --------------------------------------------------------------------------- #
# 메인
# --------------------------------------------------------------------------- #
def parse_args():
    ap = argparse.ArgumentParser(description="게임 제목 매핑 최종 확정 (읽기 전용)")
    ap.add_argument("--historical", type=Path, default=None)
    ap.add_argument("--raw", type=Path, default=iu.DEFAULT_RAW)
    ap.add_argument("--game", type=Path, default=iu.DEFAULT_GAME)
    ap.add_argument("--schema", type=Path, default=iu.DEFAULT_SCHEMA)
    ap.add_argument("--reports-dir", type=Path, default=iu.DEFAULT_REPORTS)
    ap.add_argument("--explicit-overrides-only", action="store_true", help="기존 확정 매칭 수정을 사용자 지정 5건으로 제한")
    return ap.parse_args()


def main():
    t0 = time.time()
    args = parse_args()
    hist_path, note = args.historical, ""
    if hist_path is None:
        if mh.DEFAULT_HIST.is_file():
            hist_path = mh.DEFAULT_HIST
        elif mh.FALLBACK_HIST.is_file():
            hist_path, note = mh.FALLBACK_HIST, f"{mh.DEFAULT_HIST} 가 없어 {mh.FALLBACK_HIST} 사용"
        else:
            hist_path = mh.DEFAULT_HIST
    rd = args.reports_dir
    missing = [str(p) for p in [hist_path, args.raw, args.game, args.schema, *(rd / n for n in NEEDED_INPUTS)] if not p.is_file()]
    if missing:
        print("입력 파일을 찾을 수 없습니다:\n  " + "\n  ".join(missing), file=sys.stderr)
        return 2
    out_dir = rd.resolve()
    if out_dir in (iu.RAW_DIR.resolve(), iu.PROCESSED_DIR.resolve()):
        print("리포트 폴더는 data/raw 또는 data/processed 일 수 없습니다 (원본 보호).", file=sys.stderr)
        return 2
    existing = set(iu.REPORT_FILES) | set(mu.RESULT_FILES) | set(mh.RESULT_FILES) | set(NEEDED_INPUTS)
    if set(OUT_FILES) & existing:
        print("결과 파일명이 기존 보고서와 겹칩니다.", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    iu.log("데이터 로딩")
    schema = iu.parse_schema(args.schema)
    games = iu.load_games(args.game)
    h = mh.load_historical(hist_path)
    scan = iu.scan_raw(args.raw)
    if not scan.records:
        print("분석 가능한 레코드가 없습니다.", file=sys.stderr)
        return 2
    _, combos = iu.build_aggregates(scan.records)
    title_stats = mu.build_title_stats(combos)
    v3_rows = read_csv(rd / "game_title_mapping_v3_candidates.csv")
    v3 = {r["raw_title"]: r for r in v3_rows}
    unknown = [t for t in v3 if t not in title_stats]
    if unknown or len(v3) != len(title_stats):
        print(f"v3 후보 파일과 원본 제목이 일치하지 않습니다 (파일 {len(v3)}, 원본 {len(title_stats)}, 불일치 {len(unknown)}).", file=sys.stderr)
        return 2
    conflicts = read_csv(rd / "historical_match_conflicts.csv")

    amb_basis = {}
    amb_path = rd / "historical_ambiguous_review.csv"
    if amb_path.is_file():
        for r in read_csv(amb_path):
            if r.get("is_top_candidate") == "1":
                amb_basis[(r["raw_title"], to_int(r["candidate_game_id"]))] = r.get("evidence_basis", "")

    wanted = set(h.by_appid)
    wanted.update(to_int(r["candidate_appid_for_review"]) for r in v3_rows if to_int(r["candidate_appid_for_review"]))
    genre_names = mh.load_names(iu.PROCESSED_DIR / "genre.csv", "genre_id", "genre_name")
    db_genres = mh.load_links(iu.PROCESSED_DIR / "game_genre.csv", "genre_id", genre_names, wanted)

    ctx = SimpleNamespace(
        args=args, games=games, h=h, schema=schema, combos=combos, title_stats=title_stats, v3=v3, conflicts=conflicts,
        exist={r["raw_title"]: r for r in read_csv(rd / "historical_existing_matches.csv")},
        prio_rows=read_csv(rd / "historical_manual_mapping_priority.csv"), amb_basis=amb_basis, db_genres=db_genres,
        genre_ids=load_name_ids(iu.PROCESSED_DIR / "genre.csv", "genre_id", "genre_name"),
        tag_ids=load_name_ids(iu.PROCESSED_DIR / "tag.csv", "tag_id", "tag_name"),
        category_ids=load_name_ids(iu.PROCESSED_DIR / "category.csv", "category_id", "category_name"),
        limits=mh.schema_limits(schema), hist_note=note,
        totals=SimpleNamespace(rows=sum(s.rows for s in title_stats.values()), combos=len(combos),
                               hours=sum((s.hours for s in title_stats.values()), Decimal(0))),
    )
    conflict_titles = {c["raw_title"] for c in conflicts if c["conflict_types"].startswith("T1")}
    ctx.year_counts, ctx.cutoff, ctx.peak = period_evidence(v3_rows, games, conflict_titles)

    iu.log("결정 적용")
    dec = decide_all(ctx)
    iu.log("보존율 계산")
    maps = scenario_maps(ctx, dec)
    cat = {t: "unmatched" for t in title_stats}
    evs = {k: mu.evaluate(title_stats, combos, m, cat) for k, m in maps.items()}
    ctx.checks = run_checks(ctx, dec, maps, evs)
    supp_rows = build_supplements(ctx, dec)
    ext_rows = build_external_required(ctx, dec)
    remaining = remaining_list(ctx, dec)

    iu.log("보고서/CSV 작성")
    rep = iu.Report()
    report_sections(rep, ctx, dec, maps, evs, supp_rows, ext_rows, remaining)
    mh.write_dict_csv(out_dir / "game_title_mapping_v4.csv", MAP_FIELDS, mapping_rows(ctx, dec))
    mh.write_dict_csv(out_dir / "supplemental_game_candidates.csv", SUPP_FIELDS, supp_rows)
    mh.write_dict_csv(out_dir / "external_metadata_required.csv", EXT_FIELDS, ext_rows)
    mh.write_dict_csv(out_dir / "remaining_priority_games.csv", REMAIN_FIELDS, remaining)
    (out_dir / "final_mapping_report.txt").write_text(rep.text(), encoding="utf-8")
    print(rep.text())
    iu.log(f"완료 ({time.time() - t0:.1f}초)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
