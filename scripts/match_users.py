"""SteamMate 사용자 게임 제목 확장 정규화 매칭 분석 스크립트 (읽기 전용, 후보 제시용).

기존 1차(완전 일치)·2차(기본 정규화) 매칭 결과는 그대로 유지하고, 그 시점의 미매칭 제목에만
'확장 정규화'를 적용해 신규 매칭을 찾는다. 사용자 데이터는 삭제/필터링/적재하지 않는다.

scripts/inspect_users.py 를 수정 없이 import 하여 원본 스캔/집계/1·2차 매칭 로직을 그대로 재사용한다
(같은 정의를 써야 기존 검증 결과와 비교 가능하다). 이전 보고서의 수치는 계산에 사용하지 않고,
data/reports/user_title_match_report.csv 가 있으면 재계산한 기준선과 일치하는지 대조만 한다.

확장 정규화 (제목과 game.csv 이름 양쪽에 동일 적용)
  상표 기호(®™©℠) 제거(NFKC 전) -> 아포스트로피류/따옴표/대시 통일 -> NFKC -> casefold -> NFKC
  -> 아포스트로피 제거 -> 구두점(Unicode P*)과 공백류를 공백으로 -> 연속/앞뒤 공백 정리
  숫자/로마 숫자/연도/에디션·DLC 단어/괄호 내부 문자열/단어 순서는 유지하며, 약어 확장이나 단어 삭제는 하지 않는다.
  결과가 비어 있으면 매칭하지 않는다.

매칭 안전성
  - 확장 정규화 키가 정확히 일치하고 후보 AppID 가 1개일 때만 신규 매칭 대상이 된다.
  - 후보가 2개 이상이면 ambiguous_extended, 기존 ambiguous 는 해소하지 않는다.
  - 신규 후보라도 DLC/에디션/데모/사운드트랙/도구 키워드가 있으면 review_hold(검토 보류)로 분리하며 확정에 포함하지 않는다.
  - 유사 문자열/부분 포함/편집 거리로는 자동 매칭하지 않는다 (기존 후보는 수동 검토 참고용 정보일 뿐).
  - 후보가 1개라는 사실이 동일 게임임을 입증하지는 않는다. 확장 매칭은 '규칙 기반 신규 확정(검토 권장)'이다.

사용 예:
    python scripts/match_users.py
    python scripts/match_users.py --seed 7 --sample-size 50 --manual-top 500

생성 파일 (data/reports/, 기존 inspect_users.py 보고서는 덮어쓰지 않음; CSV 는 UTF-8 BOM)
  extended_matching_report.txt, game_title_mapping_v2.csv, new_normalized_matches.csv,
  remaining_unmatched_titles.csv, remaining_ambiguous_titles.csv, manual_mapping_candidates.csv,
  user_coverage_v2.csv, match_review_samples.csv

실행하지 않는 것: MySQL/인터넷/Steam API 접근, 원본·전처리 데이터·SQL·ERD·기존 Python 파일 수정, 수동 매핑 확정.
"""

import argparse
import csv
import random
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inspect_users as iu  # noqa: E402  (수정 없이 재사용)

PROJECT_ROOT = iu.PROJECT_ROOT
RESULT_FILES = (
    "extended_matching_report.txt",
    "game_title_mapping_v2.csv",
    "new_normalized_matches.csv",
    "remaining_unmatched_titles.csv",
    "remaining_ambiguous_titles.csv",
    "manual_mapping_candidates.csv",
    "user_coverage_v2.csv",
    "match_review_samples.csv",
)
TOP_N = 30
TOP_REMAIN = 100
UPPER_BOUND_NS = (10, 30, 50, 100)

# --- 확장 정규화 문자 테이블 -------------------------------------------------
TM_CHARS = "\u2122\u00ae\u00a9\u2120"
APOSTROPHE_CHARS = "'\u2019\u2018\u02bc\u02b9\u02bb\u00b4`\u2032\uff07"
QUOTE_CHARS = "\u201c\u201d\u201e\u201f\u00ab\u00bb\u2033\uff02"
DASH_CHARS = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\u2e3a\u2e3b\ufe58\ufe63\uff0d\u058a\u05be\u1806"
PRE_NFKC_TABLE = {
    **{ord(c): None for c in TM_CHARS},
    **{ord(c): None for c in APOSTROPHE_CHARS},
    **{ord(c): '"' for c in QUOTE_CHARS},
    **{ord(c): "-" for c in DASH_CHARS},
}
APOSTROPHE_SET = set(APOSTROPHE_CHARS)

# 검토 보류(의심) 키워드: 확장 정규화 키(소문자, 구두점 없음) 기준의 단어/구
STRICT_KEYWORDS = {
    "DLC/확장팩": ("dlc", "expansion", "expansion pack", "add on", "addon", "season pass", "map pack",
                  "content pack", "character pack", "skin pack", "booster pack", "starter pack"),
    "에디션": ("edition", "deluxe", "goty", "game of the year", "definitive", "anniversary", "remastered",
             "remaster", "remake", "directors cut", "bundle", "collection"),
    "데모/베타": ("demo", "beta", "playtest", "alpha", "trial", "prototype"),
    "사운드트랙/부가자료": ("soundtrack", "ost", "original score", "artbook", "art book", "wallpaper", "wallpapers"),
    "소프트웨어/도구": ("sdk", "dedicated server", "benchmark", "editor", "toolkit", "creation kit", "tool",
                  "tools", "software"),
}
DIFF_CHECKS = {
    "콜론": ":",
    "하이픈/대시": "-" + DASH_CHARS,
    "아포스트로피/따옴표": APOSTROPHE_CHARS + QUOTE_CHARS + '"',
    "상표 기호": TM_CHARS,
    "마침표/쉼표": ".,",
    "앰퍼샌드": "&",
    "느낌표/물음표": "!?",
    "괄호": "()[]{}",
}
CAND_RE = re.compile(r"^(\d+)\|(.*?)\|(\d\.\d+)\|([^|]*)(?:\|후보키워드:(.*))?$")
NUM_RE = re.compile(r"\d+")
ROMAN_RE = re.compile(r"\b[ivx]+\b", re.I)


def extended_key(s):
    s = unicodedata.normalize("NFKC", s.translate(PRE_NFKC_TABLE))
    s = unicodedata.normalize("NFKC", s.translate(PRE_NFKC_TABLE).casefold())
    out = []
    for ch in s:
        if ch in APOSTROPHE_SET:
            continue
        cat = unicodedata.category(ch)
        if cat == "Cf":
            continue
        if cat.startswith("P") or cat in ("Zs", "Zl", "Zp", "Cc"):
            out.append(" ")
        else:
            out.append(ch)
    return " ".join("".join(out).split())


def strict_flags(key):
    padded = f" {key} "
    flags = {}
    for cat, words in STRICT_KEYWORDS.items():
        hit = [w for w in words if f" {w} " in padded]
        if hit:
            flags[cat] = hit
    return flags


def flags_text(flags):
    return "; ".join(f"{cat}:{','.join(words)}" for cat, words in flags.items())


def numeric_signature(s):
    t = unicodedata.normalize("NFKC", s)
    return tuple(NUM_RE.findall(t)), tuple(w.lower() for w in ROMAN_RE.findall(t))


def diff_types(raw, db):
    out = []
    for label, chars in DIFF_CHECKS.items():
        if sum(1 for c in raw if c in chars) != sum(1 for c in db if c in chars):
            out.append(label)
    return out or ["대소문자/공백/기타 유니코드"]


def release_of(games, gid):
    return games.meta.get(gid, ("", "", ""))[1] or "출시일 없음"


# --------------------------------------------------------------------------- #
# 데이터 구성
# --------------------------------------------------------------------------- #
def build_title_stats(combos):
    stats = {}
    for (_, title), c in combos.items():
        ts = stats.get(title)
        if ts is None:
            ts = stats[title] = SimpleNamespace(rows=0, users=0, played=0, hours=Decimal(0))
        ts.rows += c.rows
        ts.users += 1
        ts.hours += c.hours
        if c.played:
            ts.played += 1
    return stats


def build_ext_index(games):
    idx = defaultdict(set)
    for gid, name in games.rows:
        key = extended_key(name)
        if key:
            idx[key].add(gid)
    return {k: tuple(sorted(v)) for k, v in idx.items()}


def apply_extended(titles, base, games, ext_index):
    """기준선 결과를 유지하고 기준선 미매칭 제목에만 확장 정규화를 적용한다."""
    res = {}
    for t in titles:
        m = base[t]
        key = extended_key(t)
        r = SimpleNamespace(status=m.status, basis="", ids=m.ids, gid=None, ext_key=key, hold_reason="",
                            gate_failed=False, db_flags={}, raw_flags=strict_flags(key))
        if m.status in ("exact", "normalized"):
            r.basis = f"baseline_{m.status}"
            r.gid = m.ids[0]
        elif m.status == "ambiguous":
            r.basis = "baseline_ambiguous"
        else:
            r.basis, r.ids = "none", ()
            ids = ext_index.get(key, ()) if key else ()
            if len(ids) > 1:
                r.status, r.basis, r.ids = "ambiguous_extended", "extended_multi_appid", ids
            elif len(ids) == 1:
                gid = ids[0]
                db_name = games.meta[gid][0]
                r.db_flags = strict_flags(extended_key(db_name))
                reasons = []
                if numeric_signature(t) != numeric_signature(db_name):
                    r.gate_failed = True
                    reasons.append("숫자/로마숫자/연도 불일치")
                if set(r.raw_flags) | set(r.db_flags):
                    merged = {**r.db_flags, **{k: sorted(set(v) | set(r.db_flags.get(k, ()))) for k, v in r.raw_flags.items()}}
                    reasons.append("DLC/에디션/데모 등 키워드 " + flags_text(merged))
                if reasons:
                    r.status, r.basis, r.ids, r.hold_reason = "review_hold", "extended_hold", ids, " | ".join(reasons)
                else:
                    r.status, r.basis, r.ids, r.gid = "extended", "extended_normalization", ids, gid
        res[t] = r
    return res


def category_of(status):
    if status in ("exact", "normalized", "extended"):
        return "confirmed"
    if status in ("ambiguous", "ambiguous_extended"):
        return "ambiguous"
    return "hold" if status == "review_hold" else "unmatched"


def compute_cov(combos, gid_map, cat_map):
    cov = {}
    for (uid, title), c in combos.items():
        u = cov.get(uid)
        if u is None:
            u = cov[uid] = SimpleNamespace(
                owned_before=0, played_before=0, hours_before=Decimal(0), matched=0, played_matched=0,
                hours_after=Decimal(0), pairs={}, cats=Counter(),
            )
        u.owned_before += 1
        u.hours_before += c.hours
        if c.played:
            u.played_before += 1
        gid = gid_map.get(title)
        if gid is None:
            u.cats[cat_map.get(title, "unmatched")] += 1
            continue
        u.cats["confirmed"] += 1
        u.matched += 1
        u.hours_after += c.hours
        if c.played:
            u.played_matched += 1
        slot = u.pairs.get(gid)
        if slot is None:
            u.pairs[gid] = [1, c.hours, c.hours, c.played]
        else:
            slot[0] += 1
            slot[1] += c.hours
            slot[2] = max(slot[2], c.hours)
            slot[3] = slot[3] or c.played
    for u in cov.values():
        u.games = len(u.pairs)
        u.played_games = sum(1 for p in u.pairs.values() if p[3])
        u.hours_max_policy = sum((p[2] for p in u.pairs.values()), Decimal(0))
        u.before_ok = iu.meets_conditions(u.owned_before, u.played_before, u.hours_before)
        u.after_ok = iu.meets_conditions(u.games, u.played_games, u.hours_after)
    return cov


def evaluate(title_stats, combos, gid_map, cat_map):
    ev = SimpleNamespace()
    ev.titles = len(gid_map)
    ev.rows = sum(title_stats[t].rows for t in gid_map)
    ev.combos = sum(title_stats[t].users for t in gid_map)
    ev.hours = sum((title_stats[t].hours for t in gid_map), Decimal(0))
    ev.cov = compute_cov(combos, gid_map, cat_map)
    ev.pairs = sum(u.games for u in ev.cov.values())
    ev.users_after = sum(1 for u in ev.cov.values() if u.matched > 0)
    ev.lost_users = len(ev.cov) - ev.users_after
    ev.hours_max_policy = sum((u.hours_max_policy for u in ev.cov.values()), Decimal(0))
    ev.collision_pairs = sum(1 for u in ev.cov.values() for p in u.pairs.values() if p[0] > 1)
    ev.collision_extra = sum(p[0] - 1 for u in ev.cov.values() for p in u.pairs.values() if p[0] > 1)
    ev.collision_users = sum(1 for u in ev.cov.values() if any(p[0] > 1 for p in u.pairs.values()))
    ev.cond = {
        "owned": sum(1 for u in ev.cov.values() if u.games >= iu.MIN_OWNED),
        "played": sum(1 for u in ev.cov.values() if u.played_games >= iu.MIN_PLAYED),
        "hours": sum(1 for u in ev.cov.values() if u.hours_after >= iu.MIN_HOURS),
        "all": sum(1 for u in ev.cov.values() if u.after_ok),
    }
    return ev


# --------------------------------------------------------------------------- #
# 이전 보고서 참조 (읽기 전용)
# --------------------------------------------------------------------------- #
def load_prior_status(path):
    if not path.is_file():
        return None
    out = {}
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            out[row["raw_title"]] = (row.get("match_status", ""), row.get("game_id", ""))
    return out


def load_prior_candidates(path):
    out = {}
    if not path.is_file():
        return out
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            lst = []
            for part in (row.get("review_candidates_unconfirmed") or "").split(" ; "):
                m = CAND_RE.match(part.strip())
                if m:
                    lst.append(SimpleNamespace(gid=int(m.group(1)), name=m.group(2), score=float(m.group(3)),
                                               reasons=m.group(4)))
            out[row["raw_title"]] = lst
    return out


def cand_text(cands, games):
    return " ; ".join(
        f"{c.gid}|{games.meta.get(c.gid, (c.name,))[0]}|{release_of(games, c.gid)}|{c.score:.3f}|{c.reasons}"
        for c in cands
    )


def id_list_text(ids, games):
    return " ; ".join(f"{g}|{games.meta[g][0]}|{release_of(games, g)}" for g in ids)


def candidate_strength(cands):
    if not cands:
        return "없음"
    ok = [c for c in cands if "숫자/로마숫자 불일치" not in c.reasons]
    if any("표기차이" in c.reasons for c in ok):
        return "강함(추정)"
    return "보통(추정)" if ok else "약함(추정: 숫자 불일치뿐)"


def estimate_cause(cands, title_flags, key):
    if not key:
        return "추정: 정규화 결과가 비어 있음"
    text = " ".join(c.reasons for c in cands)
    parts = []
    if "표기차이" in text:
        parts.append("확장 정규화 후에도 남은 표기 차이(공백 결합/특수 표기 등) 후보 존재")
    if "제목 확장" in text:
        parts.append("에디션/부가콘텐츠/명칭 확장 후보 존재")
    if "유사 문자열" in text:
        parts.append("유사 문자열 후보 존재(명칭 변경/오탈자 가능성)")
    if title_flags:
        parts.append("제목 키워드: " + ",".join(title_flags))
    if not parts:
        parts.append("후보 없음: 게임 DB 누락/제외/명칭 변경/비게임 가능성 (원인 미확정)")
    return "추정: " + "; ".join(parts)


# --------------------------------------------------------------------------- #
# 보고서
# --------------------------------------------------------------------------- #
def cmp_row(rep, label, b, v, fmt=iu.fmt_int, delta=True, note=""):
    d = ""
    if delta:
        try:
            diff = v - b
            d = f"{'+' if diff >= 0 else ''}{fmt(diff)}"
        except TypeError:
            d = ""
    rep.add(f"  {label:<44}{fmt(b):>16}{fmt(v):>16}{d:>14}{('  ' + note) if note else ''}")


def ratio_fmt(x):
    return f"{x * 100:.2f}%"


def show_match(ctx, t):
    r, st = ctx.res[t], ctx.title_stats[t]
    gid = r.ids[0]
    return (f"{t!r} -> DB {ctx.games.meta[gid][0]!r} (AppID {gid}) | 정규화 {r.ext_key!r} | "
            f"사용자 {iu.fmt_int(st.users)} / 플레이어 {iu.fmt_int(st.played)} / {iu.fnum(float(st.hours))}h")


def section_baseline(rep, ctx, args):
    rep.add("SteamMate 확장 정규화 매칭 분석 보고서 (후보 제시용, 데이터 변경 없음)")
    rep.section("1. 입력 및 기준선 재현")
    rep.add(f"실행 시각: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    rep.add(f"원본 {args.raw.name}: 레코드 {iu.fmt_int(ctx.scan.record_count)}, 분석 가능 {iu.fmt_int(len(ctx.scan.records))}, "
            f"형식 오류 {iu.fmt_int(ctx.scan.invalid_rows)}, 헤더 {'있음' if ctx.scan.header else '없음'}, 컬럼 {ctx.scan.expected_cols}개")
    rep.add(f"사용자 {iu.fmt_int(len(ctx.base_eval.cov))}명 / 고유 제목 {iu.fmt_int(len(ctx.title_stats))}개 / 고유 사용자-게임 조합 {iu.fmt_int(len(ctx.combos))}개")
    rep.add(f"game.csv 게임 {iu.fmt_int(len(ctx.games.rows))}개")
    ug = ctx.schema.get("user_game")
    if ug:
        rep.add(f"스키마 user_game PK: ({', '.join(ug.pk)}) -> 동일 사용자+AppID 는 1행만 허용되므로 AppID 통합 중복을 5번 섹션에서 별도 집계한다.")
    rep.add("중복 play 처리: 기존 검증과 동일하게 (사용자,제목) 별 최댓값 사용.")
    rep.sub("기준선(1·2차 매칭) 재계산 결과")
    c = Counter(m.status for m in ctx.base.values())
    for st, label in (("exact", "완전 일치"), ("normalized", "기본 정규화 일치"), ("ambiguous", "복수 후보"), ("unmatched", "미매칭")):
        rep.add(f"  {label:<14}: {iu.fmt_int(c[st]):>7} ({iu.pct(c[st], len(ctx.base))})")
    prior = ctx.prior_status
    if prior is None:
        rep.add("  이전 user_title_match_report.csv 없음 -> 기준선 대조 생략")
        return
    diffs = [(t, prior.get(t, ("<없음>", ""))[0], m.status) for t, m in ctx.base.items()
             if prior.get(t, ("<없음>", ""))[0] != m.status]
    missing = [t for t in prior if t not in ctx.base]
    rep.add(f"  이전 보고서 대조: 상태 불일치 {len(diffs)}건, 이전 보고서에만 있는 제목 {len(missing)}건")
    for t, old, new in diffs[:10]:
        rep.add(f"    {t!r}: 이전 {old} / 재계산 {new}")
    if diffs or missing:
        rep.add("  ! 기준선이 이전 보고서와 다르다. 입력 파일이 달라졌는지 확인할 것.")
    else:
        rep.add("  이전 보고서와 기준선 일치")


def section_extended(rep, ctx):
    res, games = ctx.res, ctx.games
    rep.section("2. 확장 정규화 적용 결과")
    rep.add("규칙: 상표기호 제거(NFKC 전) -> 아포스트로피/따옴표/대시 통일 -> NFKC+casefold -> 아포스트로피 제거 -> 구두점을 공백으로 -> 공백 정리")
    rep.add("유지: 숫자/로마숫자/연도/에디션·DLC 단어/괄호 내부 문자열/단어 순서. 약어 확장·단어 삭제 없음. 키가 비면 매칭하지 않음.")
    rep.add("안전장치: 키 정확 일치 + 후보 AppID 1개일 때만 신규 대상. 숫자/로마숫자/연도 불일치 또는 DLC·에디션·데모 계열 키워드가 있으면 검토 보류.")
    base_unmatched = [t for t, m in ctx.base.items() if m.status == "unmatched"]
    n = len(base_unmatched)
    cnt = Counter(res[t].status for t in base_unmatched)
    empty = sum(1 for t in base_unmatched if not res[t].ext_key)
    rep.add(f"대상(기준선 미매칭) 제목: {iu.fmt_int(n)}")
    rep.add(f"  신규 확정(extended)         : {iu.fmt_int(cnt['extended'])} ({iu.pct(cnt['extended'], n)})")
    rep.add(f"  검토 보류(review_hold)      : {iu.fmt_int(cnt['review_hold'])} ({iu.pct(cnt['review_hold'], n)})")
    rep.add(f"  신규 복수 후보(ambiguous_ext): {iu.fmt_int(cnt['ambiguous_extended'])} ({iu.pct(cnt['ambiguous_extended'], n)})")
    rep.add(f"  여전히 미매칭               : {iu.fmt_int(cnt['unmatched'])} ({iu.pct(cnt['unmatched'], n)}) (정규화 결과 빈 제목 {empty})")
    gate = sum(1 for t in base_unmatched if res[t].gate_failed)
    rep.add(f"  숫자/로마숫자/연도 서명 불일치로 보류: {gate} (키가 일치하면 발생하지 않아야 하는 방어적 검사)")
    rep.add("기존 확정(완전/기본 정규화)의 AppID 는 변경하지 않았고, 기존 ambiguous 는 해소하지 않았다.")
    changed = sum(1 for t, m in ctx.base.items() if m.confirmed and res[t].gid != m.game_id)
    rep.add(f"  검증: 기존 확정 매칭 중 AppID 가 바뀐 제목 = {changed} (0 이어야 함)")

    rep.sub("신규 확정 매칭의 표기 차이 유형 (원본 제목 vs DB 제목, 사실 기반 집계)")
    dt = Counter()
    for t in ctx.new_titles:
        for d in diff_types(t, games.meta[res[t].gid][0]):
            dt[d] += 1
    for d, k in dt.most_common():
        rep.add(f"  {d}: {iu.fmt_int(k)}개 제목 (복수 유형 중복 집계)")


def section_compare(rep, ctx):
    b, v = ctx.base_eval, ctx.v2_eval
    tot = ctx.totals
    rep.section("3. 매칭 결과 비교 (기존 기준선 vs 확장 정규화 적용 후)")
    nt = len(ctx.title_stats)
    bc = Counter(m.status for m in ctx.base.values())
    vc = Counter(r.status for r in ctx.res.values())
    rep.add(f"  {'지표':<44}{'기존':>16}{'확장 후':>16}{'변화':>14}")
    cmp_row(rep, "완전 일치 제목 수", bc["exact"], vc["exact"])
    cmp_row(rep, "기본 정규화 일치 제목 수", bc["normalized"], vc["normalized"])
    cmp_row(rep, "확장 정규화 추가 일치 제목 수", 0, vc["extended"])
    cmp_row(rep, "검토 보류 제목 수", 0, vc["review_hold"])
    cmp_row(rep, "복수 후보 제목 수 (합계)", bc["ambiguous"], vc["ambiguous"] + vc["ambiguous_extended"])
    cmp_row(rep, "  기존 ambiguous", bc["ambiguous"], vc["ambiguous"])
    cmp_row(rep, "  확장 정규화 신규 ambiguous", 0, vc["ambiguous_extended"])
    cmp_row(rep, "최종 미매칭 제목 수", bc["unmatched"], vc["unmatched"])
    cmp_row(rep, "전체 제목 매칭률(확정)", b.titles / nt, v.titles / nt, ratio_fmt)
    cmp_row(rep, "행동 레코드 보존율", float(b.rows) / tot.rows, float(v.rows) / tot.rows, ratio_fmt)
    cmp_row(rep, "사용자-게임 조합 보존율(제목 기준)", b.combos / tot.combos, v.combos / tot.combos, ratio_fmt)
    cmp_row(rep, "AppID 통합 후 사용자-게임 조합 수", b.pairs, v.pairs)
    cmp_row(rep, "  통합 후 조합 보존율(원 조합 대비)", b.pairs / tot.combos, v.pairs / tot.combos, ratio_fmt)
    cmp_row(rep, "플레이 시간 보존율(기존과 동일, 합산)", float(b.hours / tot.hours), float(v.hours / tot.hours), ratio_fmt)
    cmp_row(rep, "플레이 시간 보존율(AppID 통합, 최댓값)", float(b.hours_max_policy / tot.hours), float(v.hours_max_policy / tot.hours), ratio_fmt)
    cmp_row(rep, "사용자 수(매칭 전)", len(b.cov), len(v.cov))
    cmp_row(rep, "사용자 수(매칭 후, 확정 1건 이상)", b.users_after, v.users_after)
    cmp_row(rep, "보유 게임이 전부 누락된 사용자 수", b.lost_users, v.lost_users)
    cmp_row(rep, f"보유 게임 {iu.MIN_OWNED}개 이상 사용자", b.cond["owned"], v.cond["owned"])
    cmp_row(rep, f"플레이 게임 {iu.MIN_PLAYED}개 이상 사용자", b.cond["played"], v.cond["played"])
    cmp_row(rep, f"총 플레이 {iu.MIN_HOURS}시간 이상 사용자", b.cond["hours"], v.cond["hours"])
    cmp_row(rep, "세 조건 모두 충족 사용자", b.cond["all"], v.cond["all"])
    bu = sum(1 for u in v.cov.values() if u.before_ok)
    rep.add(f"  (참고) 매칭 전(원본 제목 기준) 세 조건 충족 사용자: {iu.fmt_int(bu)} ({iu.pct(bu, len(v.cov))})")
    rep.add(f"  전체: 레코드 {iu.fmt_int(tot.rows)}, 조합 {iu.fmt_int(tot.combos)}, 플레이 시간 {iu.fnum(float(tot.hours))}h")

    rep.sub("검토 보류를 전부 승인한다고 가정한 이론적 상한 (확정 아님, 승인 여부는 수동 검토 필요)")
    h = ctx.hold_eval
    rep.add(f"  제목 매칭률 {ratio_fmt(h.titles / nt)}, 행동 레코드 {ratio_fmt(float(h.rows) / tot.rows)}, "
            f"조합 {ratio_fmt(h.combos / tot.combos)}, 플레이 시간 {ratio_fmt(float(h.hours / tot.hours))}, 세 조건 충족 사용자 {iu.fmt_int(h.cond['all'])}")

    rep.sub("AppID 통합 중복 (서로 다른 원본 제목 -> 같은 사용자+AppID). 적재 정책은 확정하지 않음")
    for label, e in (("기존", b), ("확장 후", v)):
        diff = e.hours - e.hours_max_policy
        rep.add(f"  [{label}] 중복 (사용자,AppID) {iu.fmt_int(e.collision_pairs)}쌍 / 영향 사용자 {iu.fmt_int(e.collision_users)} / 초과 조합 {iu.fmt_int(e.collision_extra)}")
        rep.add(f"         플레이 시간 합산 {iu.fnum(float(e.hours))}h vs 최댓값 {iu.fnum(float(e.hours_max_policy))}h -> 차이 {iu.fnum(float(diff))}h ({iu.pct(float(diff), float(e.hours))})")
    new_extra = v.collision_extra - b.collision_extra
    rep.add(f"  확장 정규화로 새로 생긴 초과 조합: {iu.fmt_int(new_extra)}")

    rep.sub("사용자별 분포 (AppID 통합 후 고유 게임 수 기준)")
    covs = (("매칭 전", None), ("기존", b.cov), ("확장 후", v.cov))
    for label, cov in covs:
        vals = [u.owned_before if cov is None else u.games for u in (cov or v.cov).values()]
        rep.stat(f"보유 게임 수 - {label}", vals)
    for label, cov in covs:
        vals = [u.played_before if cov is None else u.played_games for u in (cov or v.cov).values()]
        rep.stat(f"플레이 게임 수 - {label}", vals)
    for label, cov in (("기존", b.cov), ("확장 후", v.cov)):
        rep.stat(f"총 플레이 시간(h) - {label}", [float(u.hours_after) for u in cov.values()])

    rep.sub("사용자별 데이터 보존율 분포 (보유 게임 기준, 제목 단위)")
    edges = (("0% (전부 누락)", lambda r: r == 0), ("0% 초과 ~ 25% 미만", lambda r: 0 < r < 0.25),
             ("25% ~ 50% 미만", lambda r: 0.25 <= r < 0.5), ("50% ~ 75% 미만", lambda r: 0.5 <= r < 0.75),
             ("75% ~ 100% 미만", lambda r: 0.75 <= r < 1), ("100% (전부 보존)", lambda r: r == 1))
    for label, e in (("기존", b), ("확장 후", v)):
        ratios = [u.matched / u.owned_before for u in e.cov.values()]
        rep.stat(f"보유 게임 보존율(%) - {label}", [r * 100 for r in ratios])
        for name, fn in edges:
            k = sum(1 for r in ratios if fn(r))
            rep.add(f"      {name:<20}: {iu.fmt_int(k):>8} ({iu.pct(k, len(ratios))})")
    for label, e in (("기존", b), ("확장 후", v)):
        pr = [float(u.hours_after / u.hours_before) * 100 for u in e.cov.values() if u.hours_before > 0]
        rep.stat(f"플레이 시간 보존율(%) - {label} (플레이 시간이 있는 사용자 {iu.fmt_int(len(pr))}명)", pr)


def section_quality(rep, ctx, args):
    res, games, ts = ctx.res, ctx.games, ctx.title_stats
    new = ctx.new_titles
    rep.section("4. 신규 매칭 품질 검토")
    rep.add(f"신규 확정 매칭 제목 {iu.fmt_int(len(new))}개 (표기: 원본 제목 -> DB 제목 (AppID) | 정규화 결과 | 사용자/플레이어/플레이 시간)")
    rep.add("[참고] DB 출시일은 참고 정보일 뿐이며 사용자 행동 시점 추정에 사용하지 않는다.")

    rep.sub(f"신규 매칭 중 플레이 시간 상위 {TOP_N}")
    for i, t in enumerate(sorted(new, key=lambda t: (-ts[t].hours, -ts[t].users, t))[:TOP_N], 1):
        rep.add(f"  {i:>2}. {show_match(ctx, t)}")
    rep.sub(f"신규 매칭 중 사용자 수 상위 {TOP_N}")
    for i, t in enumerate(sorted(new, key=lambda t: (-ts[t].users, -ts[t].hours, t))[:TOP_N], 1):
        rep.add(f"  {i:>2}. {show_match(ctx, t)}")
    rep.sub(f"신규 매칭 무작위 표본 {len(ctx.sample)}개 (seed={args.seed})")
    for i, t in enumerate(ctx.sample, 1):
        rep.add(f"  {i:>2}. {show_match(ctx, t)}")

    rep.sub("검토 보류(review_hold) 제목 (사용자 수 상위, 확정에서 제외)")
    holds = sorted((t for t, r in res.items() if r.status == "review_hold"), key=lambda t: (-ts[t].users, t))
    rep.add(f"  총 {iu.fmt_int(len(holds))}개 (전체 목록: new_normalized_matches.csv 의 status=review_hold)")
    for t in holds[:TOP_N]:
        rep.add(f"  - {show_match(ctx, t)}")
        rep.add(f"      보류 사유: {res[t].hold_reason}")

    rep.sub("정규화 과정에서 발생한 제목 충돌")
    db_coll = {k: v for k, v in ctx.ext_index.items() if len(v) > 1}
    rep.add(f"  [DB 측] game.csv 에서 확장 정규화 키가 같은 서로 다른 AppID 그룹: {iu.fmt_int(len(db_coll))}개 (전체 DB 기준)")
    amb_new = sorted((t for t, r in res.items() if r.status == "ambiguous_extended"), key=lambda t: (-ts[t].users, t))
    rep.add(f"  [DB 측] 이 중 사용자 제목과 충돌해 ambiguous_extended 가 된 제목: {iu.fmt_int(len(amb_new))}개")
    for t in amb_new[:TOP_N]:
        rep.add(f"      {t!r}: {id_list_text(res[t].ids, games)}")
    groups = defaultdict(list)
    for t, r in res.items():
        if r.ext_key:
            groups[r.ext_key].append(t)
    ucoll = {k: v for k, v in groups.items() if len(v) > 1}
    rep.add(f"  [사용자 측] 서로 다른 원본 제목이 같은 확장 키를 갖는 그룹: {iu.fmt_int(len(ucoll))}개")
    for k, lst in sorted(ucoll.items(), key=lambda kv: -sum(float(ts[t].hours) for t in kv[1]))[:TOP_N]:
        rep.add(f"      키 {k!r}: " + " / ".join(f"{t!r}[{res[t].status}]" for t in lst))

    rep.sub("동일 AppID 에 연결된 복수 원본 제목 (확정 매칭 기준)")
    shared = ctx.shared
    involved_new = {g: v for g, v in shared.items() if any(res[t].status == "extended" for t in v)}
    rep.add(f"  전체 {iu.fmt_int(len(shared))}개 AppID / 이 중 신규 매칭 제목이 포함된 AppID {iu.fmt_int(len(involved_new))}개")
    for g, lst in sorted(involved_new.items(), key=lambda kv: -sum(float(ts[t].hours) for t in kv[1]))[:TOP_N]:
        rep.add(f"      AppID {g} {games.meta[g][0]!r}: " + " / ".join(f"{t!r}[{res[t].status}]" for t in lst))

    rep.sub("잠재적 오류 및 한계")
    kw_new = sum(1 for t in new if iu.keyword_flags(t))
    rep.add("  [확인된 사실]")
    rep.add(f"   - 신규 매칭 {iu.fmt_int(len(new))}개 모두 확장 정규화 키가 정확히 일치하고 후보 AppID 가 1개이다 (유사도/부분 포함 미사용).")
    rep.add(f"   - 신규 매칭 중 iu 광범위 키워드(complete/gold/pack 등 포함)에 걸린 제목: {iu.fmt_int(kw_new)}개 (엄격 키워드 보유 제목은 이미 보류됨).")
    rep.add(f"   - 보류 {iu.fmt_int(len(holds))}개는 확정 수치에서 제외했다.")
    rep.add("  [한계/추정]")
    rep.add("   - 구두점 제거로 서로 다른 게임이 같은 키가 되는 경우는 DB 에 둘 다 있을 때만 ambiguous 로 드러난다. DB 에 한쪽만 있으면 오매칭을 구분하지 못한다.")
    rep.add("   - 후보가 1개라는 사실은 동일 게임 입증이 아니다. 특히 상위 플레이 시간 제목은 표본과 함께 수동 확인을 권장한다.")
    rep.add("   - 리메이크/리마스터가 원작과 같은 이름을 쓰는 경우, 사용자 행동 시점을 알 수 없어 어느 쪽인지 판별할 수 없다.")
    rep.add("   - 같은 AppID 로 합쳐진 제목들의 플레이 시간은 합산(기존 정의)/최댓값 중 무엇이 타당한지 미확정이다.")
    rep.add("   - 게임 DB(game.csv)에 없는 게임(전처리 제외/삭제/비게임 등)은 어떤 정규화로도 매칭되지 않는다.")


def section_remaining(rep, ctx, games):
    ts, res = ctx.title_stats, ctx.res
    tot = ctx.totals
    v = ctx.v2_eval
    rep.section("5. 남은 미매칭 게임 분석")
    remaining = [t for t, r in res.items() if r.status == "unmatched"]
    rem_hours = sum((ts[t].hours for t in remaining), Decimal(0))
    rem_combos = sum(ts[t].users for t in remaining)
    rep.add(f"남은 미매칭 제목 {iu.fmt_int(len(remaining))}개 / 플레이 시간 {iu.fnum(float(rem_hours))}h ({iu.pct(float(rem_hours), float(tot.hours))}) / 조합 {iu.fmt_int(rem_combos)} ({iu.pct(rem_combos, tot.combos)})")
    rep.add("[확인된 사실] 사용자 수/플레이 시간/후보 AppID·제목/출시일은 데이터에서 직접 가져온 값이다.")
    rep.add("[추정] '예상 원인', '후보 강도'는 키워드/후보 유사도 기반 추정이며 확정이 아니다. 후보는 자동 확정에 쓰지 않았다.")
    rep.add("[참고] 후보 게임 출시일은 표기만 하며 사용자 행동 시점 추정에 쓰지 않는다. 후보는 이전 단계 탐색 결과(없으면 재탐색)이다.")

    def block(title, key_fn):
        rep.sub(title)
        for i, t in enumerate(sorted(remaining, key=key_fn)[:TOP_REMAIN], 1):
            st = ts[t]
            cands = ctx.cands.get(t, [])
            rep.add(f"  {i:>3}. {t!r} | 사용자 {iu.fmt_int(st.users)} / 플레이어 {iu.fmt_int(st.played)} / {iu.fnum(float(st.hours))}h | 수동 우선순위 {ctx.prio.get(t, '-')}")
            if cands:
                for c in cands[:3]:
                    rep.add(f"        후보 AppID {c.gid} {games.meta.get(c.gid, (c.name,))[0]!r} (출시일 {release_of(games, c.gid)}) 점수 {c.score:.3f} [{c.reasons}]")
            else:
                rep.add("        후보 없음")
            rep.add(f"        {ctx.cause[t]}")

    block(f"플레이 시간 상위 {TOP_REMAIN}", lambda t: (-ts[t].hours, -ts[t].users, t))
    block(f"사용자 수 상위 {TOP_REMAIN}", lambda t: (-ts[t].users, -ts[t].hours, t))

    rep.sub("추가 정확 매칭 시 이론적 개선 상한 (남은 미매칭 상위 N개가 모두 정확히 매칭된다고 가정; 실제 개선은 이보다 작거나 같음)")
    base_h, base_c = v.hours, v.combos
    rep.add(f"  현재(확장 후) 플레이 시간 보존율 {ratio_fmt(float(base_h / tot.hours))}, 조합 보존율 {ratio_fmt(base_c / tot.combos)}")
    by_hours = sorted(remaining, key=lambda t: (-ts[t].hours, -ts[t].users, t))
    unresolved = sorted((t for t, r in res.items() if r.status in ("unmatched", "ambiguous", "ambiguous_extended", "review_hold")),
                        key=lambda t: (-ts[t].hours, -ts[t].users, t))
    for label, order in (("남은 미매칭만 (플레이 시간 순)", by_hours), ("미매칭+복수후보+보류 전체 (플레이 시간 순)", unresolved)):
        rep.add(f"  [{label}]")
        for n in UPPER_BOUND_NS:
            sel = order[:n]
            h = sum((ts[t].hours for t in sel), Decimal(0))
            c = sum(ts[t].users for t in sel)
            new_h = float((base_h + h) / tot.hours)
            rep.add(f"    상위 {n:>3}개: 플레이 시간 +{iu.fnum(float(h))}h -> 보존율 {ratio_fmt(new_h)} "
                    f"(+{(new_h - float(base_h / tot.hours)) * 100:.2f}%p), 조합 보존율 {ratio_fmt((base_c + c) / tot.combos)}")

    rep.sub("확장 정규화로도 남은 구조적 원인 (추정 분포)")
    causes = Counter()
    for t in remaining:
        cs = ctx.cands.get(t, [])
        text = " ".join(c.reasons for c in cs)
        causes["후보 없음"] += 0 if cs else 1
        for k in ("표기차이", "제목 확장", "유사 문자열"):
            if k in text:
                causes[f"{k} 후보 존재"] += 1
    for k, n in causes.most_common():
        rep.add(f"  {k}: {iu.fmt_int(n)}개 제목 (복수 해당 시 중복 집계, 추정)")


def section_summary(rep, ctx):
    b, v, h, tot = ctx.base_eval, ctx.v2_eval, ctx.hold_eval, ctx.totals
    nt = len(ctx.title_stats)
    vc = Counter(r.status for r in ctx.res.values())
    rep.section("7. 종합 요약")
    rep.add(f"- 개선 폭: 제목 매칭률 {ratio_fmt(b.titles / nt)} -> {ratio_fmt(v.titles / nt)}, 행동 레코드 보존율 {ratio_fmt(float(b.rows) / tot.rows)} -> {ratio_fmt(float(v.rows) / tot.rows)}, "
            f"조합 보존율 {ratio_fmt(b.combos / tot.combos)} -> {ratio_fmt(v.combos / tot.combos)}, 플레이 시간 보존율 {ratio_fmt(float(b.hours / tot.hours))} -> {ratio_fmt(float(v.hours / tot.hours))}.")
    rep.add(f"- 사용자: 세 조건 충족 {iu.fmt_int(b.cond['all'])} -> {iu.fmt_int(v.cond['all'])}명, 보유 게임 전부 누락 {iu.fmt_int(b.lost_users)} -> {iu.fmt_int(v.lost_users)}명.")
    rep.add(f"- 신규 매칭 신뢰성: 확장 정규화 신규 확정 {iu.fmt_int(vc['extended'])}개는 키 정확 일치 + 단일 후보 규칙 기반이며 동일 게임의 증명은 아니다. 표본/상위 목록 수동 검토 후 사용 여부를 정할 것.")
    rep.add(f"- 보류 {iu.fmt_int(vc['review_hold'])}개(승인 시 플레이 시간 보존율 최대 {ratio_fmt(float(h.hours / tot.hours))}), 신규 복수 후보 {iu.fmt_int(vc['ambiguous_extended'])}개, 기존 복수 후보 {iu.fmt_int(vc['ambiguous'])}개는 미해소.")
    rep.add(f"- 남은 문제: 미매칭 {iu.fmt_int(vc['unmatched'])}개 ({iu.pct(vc['unmatched'], nt)}), AppID 통합 중복 {iu.fmt_int(v.collision_pairs)}쌍(합산/최댓값 정책 차이 {iu.fnum(float(v.hours - v.hours_max_policy))}h).")
    rep.add("- 수동 매핑 필요성: manual_mapping_candidates.csv 의 상위 항목(우선순위 P1~P3)부터 사람이 검토. 5번 섹션의 이론적 상한 표로 투입 대비 효과를 판단할 것.")
    rep.add("- 이 보고서는 어떤 매핑도 확정/적재하지 않았다. 사용자 ID 는 steam_id 로 확정되지 않았다.")


def write_all(out_dir, ctx, args):
    res, games, ts = ctx.res, ctx.games, ctx.title_stats
    total_hours = float(ctx.totals.hours) or 1.0
    total_combos = ctx.totals.combos or 1
    order = sorted(res, key=lambda t: (-float(ts[t].hours), -ts[t].users, t))
    shared_n = {t: len(ctx.shared[res[t].gid]) for t in res if res[t].gid in ctx.shared}
    base_stage = {t: ctx.base[t].status for t in res}

    def base_cols(t):
        st = ts[t]
        return [st.rows, st.users, st.played, iu.hours_out(st.hours)]

    iu.write_csv(
        out_dir / "game_title_mapping_v2.csv",
        ["raw_title", "match_status", "match_basis", "game_id", "db_game_name", "candidate_game_ids", "candidate_count",
         "baseline_status", "basic_normalized_key", "extended_key", "shared_appid_title_count", "hold_reason",
         "strict_keyword_flags", "n_records", "n_users", "n_played_users", "total_play_hours"],
        [[t, res[t].status, res[t].basis, res[t].gid if res[t].gid is not None else "",
          games.meta[res[t].gid][0] if res[t].gid is not None else "",
          "|".join(map(str, res[t].ids)) if res[t].status in ("ambiguous", "ambiguous_extended", "review_hold") else "",
          len(res[t].ids), base_stage[t], iu.normalize_title(t), res[t].ext_key, shared_n.get(t, 1 if res[t].gid else 0),
          res[t].hold_reason, flags_text(res[t].raw_flags)] + base_cols(t)
         for t in order],
    )

    new_rows = []
    for t in sorted((t for t, r in res.items() if r.basis in ("extended_normalization", "extended_hold")),
                    key=lambda t: (res[t].status != "extended", -float(ts[t].hours), t)):
        r = res[t]
        gid = r.ids[0]
        db_name = games.meta[gid][0]
        others = [o for o in ctx.shared.get(r.gid, []) if o != t] if r.gid else []
        new_rows.append([
            r.status, t, db_name, gid, release_of(games, gid), r.ext_key, "|".join(diff_types(t, db_name)),
            flags_text(r.raw_flags), flags_text(r.db_flags), r.hold_reason, " ; ".join(others),
        ] + base_cols(t))
    iu.write_csv(
        out_dir / "new_normalized_matches.csv",
        ["status", "raw_title", "db_game_name", "game_id(confirmed_only_if_status=extended)",
         "db_release_date(reference_only)", "extended_key",
         "difference_types", "raw_strict_keywords", "db_strict_keywords", "hold_reason", "other_raw_titles_same_appid",
         "n_records", "n_users", "n_played_users", "total_play_hours"],
        new_rows,
    )

    rem = sorted((t for t, r in res.items() if r.status == "unmatched"), key=lambda t: (-float(ts[t].hours), -ts[t].users, t))
    rank_users = {t: i for i, t in enumerate(sorted(rem, key=lambda t: (-ts[t].users, -float(ts[t].hours), t)), 1)}
    iu.write_csv(
        out_dir / "remaining_unmatched_titles.csv",
        ["raw_title", "rank_by_play_hours", "rank_by_users", "extended_key", "n_records", "n_users", "n_played_users",
         "total_play_hours", "share_of_total_play_hours_pct", "share_of_combos_pct", "keyword_flags_estimated",
         "prior_candidates_unconfirmed(id|name|release|score|reasons)", "candidate_strength_estimated",
         "estimated_cause", "manual_priority_rank"],
        [[t, i, rank_users[t], res[t].ext_key] + base_cols(t) +
         [round(float(ts[t].hours) / total_hours * 100, 4), round(ts[t].users / total_combos * 100, 4),
          ",".join(iu.keyword_flags(t)), cand_text(ctx.cands.get(t, []), games),
          candidate_strength(ctx.cands.get(t, [])), ctx.cause[t], ctx.prio.get(t, "")]
         for i, t in enumerate(rem, 1)],
    )

    amb_rows = []
    for t in sorted((t for t, r in res.items() if r.status in ("ambiguous", "ambiguous_extended")),
                    key=lambda t: (-ts[t].users, t)):
        r = res[t]
        origin = "baseline" if r.status == "ambiguous" else "extended"
        for gid in r.ids:
            name, rel, price = games.meta[gid]
            amb_rows.append([t, origin, ctx.base[t].method if origin == "baseline" else "extended_multi_appid",
                             r.ext_key, len(r.ids), gid, name, rel, price] + base_cols(t)[1:])
    iu.write_csv(
        out_dir / "remaining_ambiguous_titles.csv",
        ["raw_title", "ambiguity_origin", "match_stage", "extended_key", "candidate_count", "candidate_game_id",
         "candidate_game_name", "candidate_release_date(reference_only)", "candidate_price(reference_only)",
         "n_users", "n_played_users", "total_play_hours"],
        amb_rows,
    )

    man_rows = []
    for t in ctx.prio_order[:args.manual_top]:
        r = res[t]
        st = ts[t]
        if r.status == "unmatched":
            kind, cands = "unmatched", ctx.cands.get(t, [])
            cand_ids = "|".join(str(c.gid) for c in cands)
            cand_info = cand_text(cands, games)
            strength = candidate_strength(cands)
        else:
            kind = "ambiguous" if r.status.startswith("ambiguous") else "review_hold"
            cand_ids = "|".join(map(str, r.ids))
            cand_info = id_list_text(r.ids, games)
            strength = "복수 후보: 수동 선택 필요" if kind == "ambiguous" else "단일 후보: 키워드 검토 후 승인 가능"
        rank = ctx.prio[t]
        tier = "P1" if rank <= 10 else "P2" if rank <= 30 else "P3" if rank <= 100 else "P4"
        man_rows.append([
            rank, tier, kind, t, st.users, st.played, iu.hours_out(st.hours),
            round(float(st.hours) / total_hours * 100, 4), round(st.users / total_combos * 100, 4),
            round(ctx.impact[t], 6), cand_ids, cand_info, strength,
            r.hold_reason if kind == "review_hold" else ctx.cause.get(t, "추정: 복수 AppID 가 같은 표기를 공유"),
            "", "",
        ])
    iu.write_csv(
        out_dir / "manual_mapping_candidates.csv",
        ["priority_rank", "priority_tier", "kind", "raw_title", "n_users", "n_played_users", "total_play_hours",
         "share_of_total_play_hours_pct", "share_of_combos_pct", "impact_score(0.5*hours_share+0.5*combo_share)",
         "candidate_game_ids", "candidates(id|name|release[|score|reasons])", "candidate_strength_estimated",
         "estimated_cause_or_hold_reason", "reviewer_decision_game_id", "reviewer_notes"],
        man_rows,
    )

    b, v = ctx.base_eval.cov, ctx.v2_eval.cov

    def rr(a, d):
        return round(float(a) / float(d), 4) if d else ""

    cov_rows = []
    for uid in sorted(v):
        u, bu = v[uid], b[uid]
        cov_rows.append([
            uid, u.owned_before, bu.matched, bu.games, u.matched, u.games, u.cats["ambiguous"], u.cats["hold"],
            u.cats["unmatched"], rr(bu.matched, u.owned_before), rr(u.matched, u.owned_before),
            u.played_before, u.played_matched, u.played_games, rr(u.played_matched, u.played_before),
            iu.hours_out(u.hours_before), iu.hours_out(bu.hours_after), iu.hours_out(u.hours_after),
            iu.hours_out(u.hours_max_policy), rr(bu.hours_after, u.hours_before), rr(u.hours_after, u.hours_before),
            int(bu.matched == 0), int(u.matched == 0), sum(1 for p in u.pairs.values() if p[0] > 1),
            int(u.before_ok), int(bu.after_ok), int(u.after_ok),
        ])
    iu.write_csv(
        out_dir / "user_coverage_v2.csv",
        ["user_id", "owned_before_titles", "owned_matched_titles_baseline", "owned_after_games_baseline",
         "owned_matched_titles_v2", "owned_after_games_v2", "owned_ambiguous_titles_v2", "owned_hold_titles_v2",
         "owned_unmatched_titles_v2", "owned_retention_baseline", "owned_retention_v2", "played_before_titles",
         "played_matched_titles_v2", "played_after_games_v2", "played_retention_v2", "play_hours_before",
         "play_hours_after_baseline", "play_hours_after_v2_sum_policy", "play_hours_after_v2_max_policy_by_appid",
         "playtime_retention_baseline", "playtime_retention_v2", "all_owned_missing_baseline", "all_owned_missing_v2",
         "appid_merge_collision_pairs_v2", "meets_review_conditions_before", "meets_review_conditions_baseline",
         "meets_review_conditions_v2"],
        cov_rows,
    )

    samples = []
    for kind, titles in (("random", ctx.sample), ("top_play_hours", ctx.top_hours), ("top_users", ctx.top_users)):
        for t in titles:
            r = res[t]
            gid = r.gid
            name = games.meta[gid][0]
            others = [o for o in ctx.shared.get(gid, []) if o != t]
            samples.append([kind, t, name, gid, release_of(games, gid), r.ext_key, "|".join(diff_types(t, name)),
                            ts[t].users, ts[t].played, iu.hours_out(ts[t].hours), " ; ".join(others), "", ""])
    iu.write_csv(
        out_dir / "match_review_samples.csv",
        ["sample_type", "raw_title", "db_game_name", "game_id", "db_release_date(reference_only)", "extended_key",
         "difference_types", "n_users", "n_played_users", "total_play_hours", "other_raw_titles_same_appid",
         "reviewer_verdict", "reviewer_notes"],
        samples,
    )


# --------------------------------------------------------------------------- #
# 메인
# --------------------------------------------------------------------------- #
def parse_args():
    ap = argparse.ArgumentParser(description="사용자 게임 제목 확장 정규화 매칭 분석 (읽기 전용)")
    ap.add_argument("--raw", type=Path, default=iu.DEFAULT_RAW)
    ap.add_argument("--game", type=Path, default=iu.DEFAULT_GAME)
    ap.add_argument("--schema", type=Path, default=iu.DEFAULT_SCHEMA)
    ap.add_argument("--reports-dir", type=Path, default=iu.DEFAULT_REPORTS)
    ap.add_argument("--seed", type=int, default=42, help="무작위 표본 seed (기본 42)")
    ap.add_argument("--sample-size", type=int, default=50)
    ap.add_argument("--manual-top", type=int, default=500, help="manual_mapping_candidates.csv 에 담을 최대 행 수")
    ap.add_argument("--fuzzy-threshold", type=float, default=0.85, help="이전 후보가 없는 제목의 재탐색 임계값")
    return ap.parse_args()


def main():
    t0 = time.time()
    args = parse_args()
    for p in (args.raw, args.game, args.schema):
        if not p.is_file():
            print(f"입력 파일을 찾을 수 없습니다: {p}", file=sys.stderr)
            return 2
    out_dir = args.reports_dir.resolve()
    if out_dir in (iu.RAW_DIR.resolve(), iu.PROCESSED_DIR.resolve()):
        print("리포트 폴더는 data/raw 또는 data/processed 일 수 없습니다 (원본 보호).", file=sys.stderr)
        return 2
    if set(RESULT_FILES) & set(iu.REPORT_FILES):
        print("결과 파일명이 기존 검증 보고서와 겹칩니다.", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    iu.log("원본/게임/스키마 로딩")
    schema = iu.parse_schema(args.schema)
    games = iu.load_games(args.game)
    scan = iu.scan_raw(args.raw)
    if not scan.records:
        print("분석 가능한 레코드가 없습니다.", file=sys.stderr)
        return 2
    _, combos = iu.build_aggregates(scan.records)
    title_stats = build_title_stats(combos)

    iu.log("기준선(1·2차) 매칭 재계산")
    exact_index, norm_index = iu.build_indexes(games)
    titles = sorted(title_stats)
    base = iu.match_titles(titles, exact_index, norm_index)

    iu.log("확장 정규화 적용")
    ext_index = build_ext_index(games)
    res = apply_extended(titles, base, games, ext_index)

    base_gid = {t: m.game_id for t, m in base.items() if m.confirmed}
    base_cat = {t: ("ambiguous" if m.status == "ambiguous" else "unmatched") for t, m in base.items() if not m.confirmed}
    v2_gid = {t: r.gid for t, r in res.items() if r.gid is not None}
    v2_cat = {t: category_of(r.status) for t, r in res.items()}
    hold_gid = dict(v2_gid)
    hold_gid.update({t: r.ids[0] for t, r in res.items() if r.status == "review_hold"})

    iu.log("보존율/사용자 지표 계산")
    base_eval = evaluate(title_stats, combos, base_gid, base_cat)
    v2_eval = evaluate(title_stats, combos, v2_gid, v2_cat)
    hold_eval = evaluate(title_stats, combos, hold_gid, v2_cat)

    ctx = SimpleNamespace(
        scan=scan, games=games, schema=schema, combos=combos, title_stats=title_stats, base=base, res=res,
        ext_index=ext_index, base_eval=base_eval, v2_eval=v2_eval, hold_eval=hold_eval,
        prior_status=load_prior_status(out_dir / "user_title_match_report.csv"),
        totals=SimpleNamespace(
            rows=sum(s.rows for s in title_stats.values()), combos=len(combos),
            hours=sum((s.hours for s in title_stats.values()), Decimal(0)),
        ),
    )
    ctx.new_titles = sorted(t for t, r in res.items() if r.status == "extended")
    gid_titles = defaultdict(list)
    for t, g in v2_gid.items():
        gid_titles[g].append(t)
    ctx.shared = {g: sorted(v) for g, v in gid_titles.items() if len(v) > 1}

    rng = random.Random(args.seed)
    ctx.sample = rng.sample(ctx.new_titles, min(args.sample_size, len(ctx.new_titles)))
    ctx.top_hours = sorted(ctx.new_titles, key=lambda t: (-title_stats[t].hours, -title_stats[t].users, t))[:TOP_N]
    ctx.top_users = sorted(ctx.new_titles, key=lambda t: (-title_stats[t].users, -title_stats[t].hours, t))[:TOP_N]

    iu.log("남은 미매칭 후보 로딩")
    remaining = [t for t, r in res.items() if r.status == "unmatched"]
    prior_cands = load_prior_candidates(out_dir / "unmatched_game_titles.csv")
    ctx.cands = {t: prior_cands[t] for t in remaining if t in prior_cands}
    missing = sorted(t for t in remaining if t not in prior_cands)
    if missing:
        iu.log(f"이전 후보 없는 제목 {len(missing)}개 재탐색")
        for t, lst in iu.find_candidates(missing, games, args.fuzzy_threshold, fuzzy=True).items():
            ctx.cands[t] = [SimpleNamespace(gid=g, name=n, score=sc, reasons="/".join(rs)) for g, n, sc, rs, _ in lst]
    ctx.cause = {t: estimate_cause(ctx.cands.get(t, []), iu.keyword_flags(t), res[t].ext_key) for t in remaining}

    ctx.impact = {}
    unresolved = [t for t, r in res.items() if r.status in ("unmatched", "ambiguous", "ambiguous_extended", "review_hold")]
    th, tc = float(ctx.totals.hours) or 1.0, ctx.totals.combos or 1
    for t in unresolved:
        ctx.impact[t] = 0.5 * float(title_stats[t].hours) / th + 0.5 * title_stats[t].users / tc
    ctx.prio_order = sorted(unresolved, key=lambda t: (-ctx.impact[t], t))
    ctx.prio = {t: i for i, t in enumerate(ctx.prio_order, 1)}

    iu.log("보고서 작성")
    rep = iu.Report()
    section_baseline(rep, ctx, args)
    section_extended(rep, ctx)
    section_compare(rep, ctx)
    section_quality(rep, ctx, args)
    section_remaining(rep, ctx, games)
    rep.section("6. 결과 파일")
    for name in RESULT_FILES:
        rep.add(f"  {out_dir / name}")
    rep.add("  (CSV 는 UTF-8 BOM 으로 저장. 수동 매핑 우선순위 = 0.5*플레이 시간 점유율 + 0.5*조합 점유율 의 내림차순)")
    section_summary(rep, ctx)

    iu.log("CSV 저장")
    write_all(out_dir, ctx, args)
    (out_dir / "extended_matching_report.txt").write_text(rep.text(), encoding="utf-8")
    print(rep.text())
    iu.log(f"완료 ({time.time() - t0:.1f}초)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
