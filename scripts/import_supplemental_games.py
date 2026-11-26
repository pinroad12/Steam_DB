"""누락 게임 증분 적재 스크립트 (기존 MySQL steammate DB 에 추가분만 INSERT).

모드를 반드시 지정해야 하며, 지정하지 않으면 아무 작업도 하지 않고 종료한다.

    python scripts/import_supplemental_games.py --files-only   # DB 접속 없이 CSV/해시/보고서 점검만
    python scripts/import_supplemental_games.py --dry-run      # DB 읽기 전용 점검 (DB/파일 변경 없음)
    python scripts/import_supplemental_games.py --execute      # 실제 적재 + 검증 + COMMIT + CSV 반영

옵션: --batch-size N (기본 5000), --confirm 스키마명 (--execute 비대화형), --no-promote (DB 만 반영하고 CSV 반영은 생략)

입력
  data/processed/supplemental/ (추가분 7개), data/processed/merged/ (병합 7개), data/processed/ (기존 7개),
  data/reports/supplemental_preprocessing_report.txt (FAIL 0 여야 함), data/reports/game_title_mapping_v4.csv,
  .env (DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME; 값은 출력하지 않음), sql/schema_01.sql(구조 기대값은 import_data.py 정의 사용)
  import_data.py 의 점검/변환/적재/검증 함수를 수정 없이 import 하여 재사용한다.

실행 흐름 (--execute)
  A. 파일 점검(DB 미접속): 7개 테이블의 병합 CSV = 기존 CSV(바이트 접두) + 추가분 CSV(바이트 꼬리) 인지, 행 수가 기대값과 같은지,
     전처리 보고서가 FAIL 0 인지 확인한다. 기존 CSV 가 이미 병합본으로 반영되었는지도 판정한다.
  B. DB 점검(읽기 전용): 서버/스키마/테이블 구조 확인, 상태 판정.
       OLD   = 7개 테이블 행 수가 기존 CSV 와 같음      -> DB 전체 내용을 기존 CSV 와 비교(일치해야 진행)
       NEW   = 7개 테이블 행 수가 최종 기대값과 같음     -> 이미 적재됨: INSERT 하지 않고 병합 CSV 와 전체 비교만 수행
       MIXED = 그 외(부분 적재 등)                       -> 아무것도 하지 않고 중단
     GET_LOCK 으로 동시 실행을 막고, user/user_game 행 수를 기록한다(읽기 전용).
  C. 적재(OLD 일 때만): 하나의 트랜잭션에서 game -> genre -> tag -> category -> game_genre -> game_tag -> game_category 순으로
     추가분만 INSERT (명시 ID, executemany). MySQL 경고/오류가 있으면 전체 ROLLBACK.
  D. 커밋 전 검증(트랜잭션 안): 행 수, DB 전체 = 병합 CSV(기존 행 변경/삭제 없음 + 추가분 전 컬럼 일치), PK/FK/UNIQUE,
     v4 승인 AppID 존재, user/user_game 불변. 하나라도 실패하면 ROLLBACK.
  E. COMMIT 후 새 연결로 다시 확인(행 수, 병합 CSV 와 전체 비교, v4 AppID, user/user_game).
  F. 성공 시 data/processed/ 의 기존 CSV 7개를 backup_pre_supplemental/<시각>/ 에 해시와 함께 백업하고 병합 CSV 로 교체한다.
     CSV 반영이 중간에 실패하면 이미 교체한 파일을 백업에서 복원하려고 시도하고, 상태와 복구 방법을 보고서에 기록한다.

안전 규칙
  - DELETE / TRUNCATE / DROP / REPLACE / INSERT IGNORE / ON DUPLICATE KEY 를 쓰지 않는다. DDL 이나 스키마 변경 없음.
  - FOREIGN_KEY_CHECKS / UNIQUE_CHECKS 를 변경하지 않는다. user, user_game 은 COUNT(*) 조회만 한다.
  - 빈 CSV 필드는 nullable 컬럼에서만 NULL 이다(import_data.py 와 동일). 문자열 "NULL" 은 실제 문자열이다.
  - 재실행해도 이중 적재되지 않는다(상태 판정 + 명시 PK + 단일 트랜잭션 + GET_LOCK).
  - 실행 전에 mysqldump 등으로 DB 백업을 받아 두는 것을 권장한다(스크립트는 만들지 않는다).

종료 코드: 0 = 성공/이미 완료/점검 통과, 1 = 적재·검증·CSV 반영 실패(상태는 보고서 참조), 2 = 실행 전 점검 실패(변경 없음)
"""

import argparse
import csv
import hashlib
import logging
import os
import re
import shutil
import sys
import time
from itertools import islice
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import import_data as idm  # noqa: E402  (수정 없이 재사용)

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass

PROJECT_ROOT = idm.PROJECT_ROOT
PROCESSED = PROJECT_ROOT / "data" / "processed"
SUPP_DIR = PROCESSED / "supplemental"
MERGED_DIR = PROCESSED / "merged"
BACKUP_ROOT = PROCESSED / "backup_pre_supplemental"
REPORTS = PROJECT_ROOT / "data" / "reports"
REPORT_FILE = REPORTS / "supplemental_import_report.txt"
PREPROCESS_REPORT = REPORTS / "supplemental_preprocessing_report.txt"
V4_MAPPING = REPORTS / "game_title_mapping_v4.csv"
LOCK_NAME = "steammate_supplemental_import"
TABLES = idm.LOAD_ORDER
AUX_TABLES = ("user", "user_game")

EXPECTED_FINAL = {
    "game": 150_676, "genre": 33, "tag": 467, "category": 68,
    "game_genre": 409_957, "game_tag": 1_183_114, "game_category": 698_315,
}
IN_CHUNK = 1000

log = logging.getLogger("import_supplemental")
redact = idm.redact


class PromotionError(Exception):
    pass


# --------------------------------------------------------------------------- #
# 상태 / 보고서
# --------------------------------------------------------------------------- #
class State:
    def __init__(self, mode):
        self.mode = mode
        self.started = time.time()
        self.schema = ""
        self.checks = []
        self.sections = []  # (제목, [줄])
        self.final = "NOT_STARTED"
        self.db_before = ""
        self.committed = False
        self.rolled_back = False
        self.post_verified = None
        self.promotion = "NOT_RUN"
        self.recovery = []

    def check(self, ok, text, level="FAIL"):
        self.checks.append(("PASS" if ok else level, text))
        (log.info if ok else log.error)("[%s] %s", "PASS" if ok else level, text)
        return ok

    def section(self, title):
        self.sections.append((title, []))
        return self.sections[-1][1]

    def fails(self):
        return [t for s, t in self.checks if s == "FAIL"]


def write_report(S):
    lines = ["SteamMate 누락 게임 증분 적재 보고서", "=" * 78,
             f"실행 시각: {time.strftime('%Y-%m-%d %H:%M:%S')} / 모드: {S.mode} / 소요 {time.time() - S.started:.1f}초",
             f"대상 스키마: {S.schema or '(미확인)'}",
             f"최종 상태: {S.final}",
             f"  DB 적재 직전 상태: {S.db_before or '-'} / COMMIT: {'예' if S.committed else '아니오'} / ROLLBACK: {'예' if S.rolled_back else '아니오'}"
             f" / 커밋 후 재확인: {S.post_verified if S.post_verified is not None else '-'} / CSV 반영: {S.promotion}"]
    fails = S.fails()
    lines.append(f"  점검 결과: PASS {sum(1 for s, _ in S.checks if s == 'PASS')}, WARN {sum(1 for s, _ in S.checks if s == 'WARN')}, FAIL {len(fails)}")
    for title, body in S.sections:
        lines += ["", title, "-" * 78, *body]
    lines += ["", "점검 항목", "-" * 78, *[f"[{s}] {t}" for s, t in S.checks]]
    if S.recovery:
        lines += ["", "상태 및 복구 방법", "-" * 78, *S.recovery]
    text = "\n".join(lines) + "\n"
    if S.mode == "execute":
        REPORTS.mkdir(parents=True, exist_ok=True)
        if REPORT_FILE.exists():
            prev = REPORT_FILE.with_name(f"supplemental_import_report.{time.strftime('%Y%m%d_%H%M%S')}.prev.txt")
            REPORT_FILE.replace(prev)
        REPORT_FILE.write_text(text, encoding="utf-8")
    print(text)
    return text


# --------------------------------------------------------------------------- #
# 파일 유틸
# --------------------------------------------------------------------------- #
def sha256_of(path, limit=None):
    h = hashlib.sha256()
    remaining = limit
    with path.open("rb") as fh:
        while True:
            size = 1 << 20 if remaining is None else min(1 << 20, remaining)
            if size == 0:
                break
            chunk = fh.read(size)
            if not chunk:
                break
            h.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return h.hexdigest()


def read_tail(path, n):
    size = path.stat().st_size
    with path.open("rb") as fh:
        fh.seek(max(0, size - n))
        return fh.read()


def norm(row):
    return tuple(v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v for v in row)


# --------------------------------------------------------------------------- #
# A. 파일 점검 (DB 미접속)
# --------------------------------------------------------------------------- #
def stage_files(S):
    sec = S.section("1. 파일 점검 (DB 미접속)")
    for d in (SUPP_DIR, MERGED_DIR):
        for t in TABLES:
            if not (d / f"{t}.csv").is_file():
                raise idm.PreflightError(f"CSV 파일이 없습니다: {d / (t + '.csv')}")
    for t in TABLES:
        if not (PROCESSED / f"{t}.csv").is_file():
            raise idm.PreflightError(f"기존 CSV 파일이 없습니다: {PROCESSED / (t + '.csv')}")
    for p in (PREPROCESS_REPORT, V4_MAPPING):
        if not p.is_file():
            raise idm.PreflightError(f"입력 파일이 없습니다: {p}")

    text = PREPROCESS_REPORT.read_text(encoding="utf-8")
    m = re.search(r"종합:\s*(PASS|FAIL)\s*\(FAIL\s*(\d+),\s*WARN\s*(\d+),\s*PASS\s*(\d+)\)", text)
    if not m:
        raise idm.PreflightError("전처리 보고서에서 '종합: PASS (FAIL n, WARN n, PASS n)' 줄을 찾지 못했습니다.")
    S.check(m.group(1) == "PASS" and int(m.group(2)) == 0,
            f"증분 전처리 보고서 종합 {m.group(1)} (FAIL {m.group(2)}, WARN {m.group(3)}, PASS {m.group(4)})")
    sec.append(f"전처리 보고서: 종합 {m.group(1)}, FAIL {m.group(2)}, WARN {m.group(3)}, PASS {m.group(4)}")

    ctx = SimpleNamespace(supp={}, merged={}, n_old={}, promo={}, hashes={}, tail_ok={})
    for t in TABLES:
        log.info("CSV 사전 검증: %s", t)
        ctx.supp[t] = idm.preflight_csv(t, SUPP_DIR / f"{t}.csv")
        ctx.merged[t] = idm.preflight_csv(t, MERGED_DIR / f"{t}.csv")
    sec.append(f"  {'테이블':<14}{'기존':>12}{'추가':>10}{'병합':>12}{'기대(최종)':>12}  기존 CSV 상태")
    for t in TABLES:
        s_path, m_path, p_path = SUPP_DIR / f"{t}.csv", MERGED_DIR / f"{t}.csv", PROCESSED / f"{t}.csv"
        n_supp, n_merged = ctx.supp[t].rows, ctx.merged[t].rows
        ctx.n_old[t] = n_merged - n_supp
        S.check(n_merged == EXPECTED_FINAL[t], f"{t}: 병합 CSV 행 수 {n_merged:,} = 기대 {EXPECTED_FINAL[t]:,}")
        # 병합 = 기존(바이트 접두) + 추가분(바이트 꼬리)
        s_bytes = s_path.read_bytes()
        body = s_bytes[s_bytes.index(b"\n") + 1:] if b"\n" in s_bytes else b""
        old_size = m_path.stat().st_size - len(body)
        ctx.tail_ok[t] = old_size >= 0 and read_tail(m_path, len(body)) == body if body else old_size >= 0
        S.check(ctx.tail_ok[t], f"{t}: 병합 CSV 의 꼬리가 추가분 CSV 의 데이터 행과 바이트 단위로 동일")
        prefix_hash = sha256_of(m_path, old_size)
        merged_hash, proc_hash = sha256_of(m_path), sha256_of(p_path)
        ctx.hashes[t] = {"merged": merged_hash, "processed": proc_hash, "prefix": prefix_hash}
        if not body and proc_hash == merged_hash:
            ctx.promo[t] = "unchanged"  # 추가분이 없어 기존 파일과 병합 파일이 동일
        elif proc_hash == prefix_hash and proc_hash != merged_hash:
            ctx.promo[t] = "old"
        elif proc_hash == merged_hash:
            ctx.promo[t] = "promoted"
        else:
            ctx.promo[t] = "unexpected"
        sec.append(f"  {t:<14}{ctx.n_old[t]:>12,}{n_supp:>10,}{n_merged:>12,}{EXPECTED_FINAL[t]:>12,}  {ctx.promo[t]}")
    unexpected = [t for t in TABLES if ctx.promo[t] == "unexpected"]
    S.check(not unexpected, "data/processed/ 의 기존 CSV 가 병합 CSV 의 앞부분(또는 병합본 자체)과 일치" + (f" (불일치: {unexpected})" if unexpected else ""))
    if unexpected:
        raise idm.PreflightError("기존 CSV 가 예상과 다릅니다(수정되었을 가능성): " + ", ".join(unexpected))
    states = set(ctx.promo.values()) - {"unchanged"}
    ctx.promo_state = "promoted" if states == {"promoted"} else "old" if states == {"old"} else "partial"
    sec.append(f"기존 CSV 반영 상태: {ctx.promo_state} (old=아직 반영 전, promoted=이미 병합본으로 반영됨, partial=일부만 반영됨, unchanged=추가분 없는 테이블)")

    # ID 점검 (작은 테이블 + 추가분 연결)
    old_game_ids = {r[0] for r in islice(idm.iter_rows("game", MERGED_DIR / "game.csv"), ctx.n_old["game"])}
    supp_game_ids = {r[0] for r in idm.iter_rows("game", SUPP_DIR / "game.csv")}
    S.check(not (old_game_ids & supp_game_ids) and len(supp_game_ids) == ctx.supp["game"].rows,
            f"추가 game_id {len(supp_game_ids):,}개가 기존 {len(old_game_ids):,}개와 겹치지 않고 서로 중복 없음")
    ctx.supp_game_ids = supp_game_ids
    dim_ids = {}
    for t in ("genre", "tag", "category"):
        old_ids = {r[0] for r in islice(idm.iter_rows(t, MERGED_DIR / f"{t}.csv"), ctx.n_old[t])}
        new_ids = [r[0] for r in idm.iter_rows(t, SUPP_DIR / f"{t}.csv")]
        dim_ids[t] = old_ids | set(new_ids)
        S.check(all(i > max(old_ids) for i in new_ids) and not (old_ids & set(new_ids)),
                f"{t}: 신규 ID {len(new_ids)}개가 기존 최대({max(old_ids)})보다 크고 기존 ID 와 겹치지 않음")
    all_game_ids = old_game_ids | supp_game_ids
    for link, dim in (("game_genre", "genre"), ("game_tag", "tag"), ("game_category", "category")):
        bad = 0
        for g, d in idm.iter_rows(link, SUPP_DIR / f"{link}.csv"):
            if g not in supp_game_ids or d not in dim_ids[dim]:
                bad += 1
        S.check(bad == 0, f"{link}: 추가 연결이 신규 게임과 존재하는 {dim} ID 만 참조")
    ctx.v4_ids = load_v4_ids()
    S.check(supp_game_ids <= ctx.v4_ids, f"추가 게임 {len(supp_game_ids)}개가 모두 v4 승인 매핑 AppID({len(ctx.v4_ids):,}개)에 포함")
    S.check(ctx.v4_ids <= all_game_ids, f"v4 승인 AppID 가 모두 병합 game.csv 에 존재")
    return ctx


def load_v4_ids():
    ids = set()
    with V4_MAPPING.open(encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["approval_state"].startswith("approved") and r["game_id"].strip():
                ids.add(int(r["game_id"]))
    return ids


# --------------------------------------------------------------------------- #
# B~E. DB 읽기/비교 유틸
# --------------------------------------------------------------------------- #
def table_counts(cnx, schema):
    cur = cnx.cursor()
    try:
        return {t: idm.fetch_one(cur, f"SELECT COUNT(*) FROM {idm.qt(schema, t)}")[0] for t in TABLES}
    finally:
        cur.close()


def aux_counts(cnx, schema):
    cur = cnx.cursor()
    try:
        return {t: idm.fetch_one(cur, f"SELECT COUNT(*) FROM {idm.qt(schema, t)}")[0] for t in AUX_TABLES}
    finally:
        cur.close()


def compare_table(cnx, schema, table, csv_rows):
    """DB 테이블 전체와 CSV 행 이터레이터를 컬럼 단위로 비교한다."""
    spec = idm.TABLE_SPECS[table]
    cols = ", ".join(idm.q(c.name) for c in spec.cols)
    res = SimpleNamespace(table=table, csv_rows=0, db_rows=0, missing=0, extra=0, changed=0, samples=[])
    single_pk = len(spec.pk) == 1
    expected = {}
    for row in csv_rows:
        res.csv_rows += 1
        if single_pk:
            expected[row[0]] = row
        else:
            expected[(row[0] << 32) | row[1]] = True
    cur = cnx.cursor()
    try:
        cur.execute(f"SELECT {cols} FROM {idm.qt(schema, table)}")
        while True:
            batch = cur.fetchmany(50_000)
            if not batch:
                break
            for raw in batch:
                row = norm(raw)
                res.db_rows += 1
                key = row[0] if single_pk else (row[0] << 32) | row[1]
                want = expected.pop(key, None)
                if want is None:
                    res.extra += 1
                    if len(res.samples) < 5:
                        res.samples.append(f"DB 에만 존재: {row[:3]}")
                elif single_pk and want != row:
                    res.changed += 1
                    if len(res.samples) < 5:
                        res.samples.append(f"값 불일치 {row[0]}: CSV={want[:3]} / DB={row[:3]}")
    finally:
        cur.close()
    res.missing = len(expected)
    if res.missing and len(res.samples) < 5:
        res.samples.append(f"CSV 에만 존재 예: {next(iter(expected))}")
    res.ok = res.csv_rows == res.db_rows and not (res.missing or res.extra or res.changed)
    return res


def compare_all(cnx, schema, row_source):
    """row_source(table) -> CSV 행 이터레이터. 7개 테이블 전체 비교 결과 목록."""
    out = []
    for t in TABLES:
        started = time.perf_counter()
        r = compare_table(cnx, schema, t, row_source(t))
        log.info("  전체 비교 %-14s CSV %10s / DB %10s -> %s (%s)", t, f"{r.csv_rows:,}", f"{r.db_rows:,}",
                 "일치" if r.ok else "불일치", idm.format_duration(time.perf_counter() - started))
        out.append(r)
    return out


def report_compare(S, sec, results, label):
    for r in results:
        S.check(r.ok, f"{label}: {r.table} 전체 일치 (CSV {r.csv_rows:,} / DB {r.db_rows:,}, 누락 {r.missing}, 초과 {r.extra}, 값 변경 {r.changed})")
        sec.append(f"  {r.table:<14}CSV {r.csv_rows:>10,} / DB {r.db_rows:>10,}  {'일치' if r.ok else '불일치'}")
        for s in r.samples:
            sec.append(f"      {s}")
    return all(r.ok for r in results)


def check_v4_in_db(cnx, schema, ids):
    cur = cnx.cursor()
    found = set()
    try:
        ids = sorted(ids)
        for i in range(0, len(ids), IN_CHUNK):
            chunk = ids[i:i + IN_CHUNK]
            cur.execute(f"SELECT `game_id` FROM {idm.qt(schema, 'game')} WHERE `game_id` IN ({', '.join(['%s'] * len(chunk))})", chunk)
            found.update(int(r[0]) for r in cur.fetchall())
    finally:
        cur.close()
    return sorted(set(ids) - found)


def unique_violations(cnx, schema):
    cur = cnx.cursor()
    out = {}
    try:
        for t, col in (("genre", "genre_name"), ("tag", "tag_name"), ("category", "category_name")):
            out[t] = idm.fetch_one(cur, f"SELECT COUNT(*) FROM (SELECT 1 FROM {idm.qt(schema, t)} GROUP BY {idm.q(col)} HAVING COUNT(*) > 1) d")[0]
    finally:
        cur.close()
    return out


def supplement_columns_match(cnx, schema, ctx):
    """추가분 CSV 의 모든 컬럼이 DB 와 일치하는지 (추가분 game_id 기준 조회)."""
    problems = []
    ids = sorted(ctx.supp_game_ids)
    expected_game = {r[0]: r for r in idm.iter_rows("game", SUPP_DIR / "game.csv")}
    got_game = {}
    cur = cnx.cursor()
    cols = ", ".join(idm.q(c.name) for c in idm.TABLE_SPECS["game"].cols)
    try:
        for i in range(0, len(ids), IN_CHUNK):
            chunk = ids[i:i + IN_CHUNK]
            cur.execute(f"SELECT {cols} FROM {idm.qt(schema, 'game')} WHERE `game_id` IN ({', '.join(['%s'] * len(chunk))})", chunk)
            for row in cur.fetchall():
                row = norm(row)
                got_game[row[0]] = row
        bad = [g for g, r in expected_game.items() if got_game.get(g) != r]
        if bad:
            problems.append(f"game: 추가분 {len(bad)}행이 CSV 와 다름 (예: {bad[:3]})")
        for link, dim in (("game_genre", "genre_id"), ("game_tag", "tag_id"), ("game_category", "category_id")):
            want = {(g, d) for g, d in idm.iter_rows(link, SUPP_DIR / f"{link}.csv")}
            have = set()
            for i in range(0, len(ids), IN_CHUNK):
                chunk = ids[i:i + IN_CHUNK]
                cur.execute(f"SELECT `game_id`, {idm.q(dim)} FROM {idm.qt(schema, link)} WHERE `game_id` IN ({', '.join(['%s'] * len(chunk))})", chunk)
                have.update((int(a), int(b)) for a, b in cur.fetchall())
            if want != have:
                problems.append(f"{link}: 추가 게임의 연결이 CSV 와 다름 (누락 {len(want - have)}, 초과 {len(have - want)})")
        for t, idcol in (("genre", "genre_id"), ("tag", "tag_id"), ("category", "category_id")):
            want = {r[0]: r for r in idm.iter_rows(t, SUPP_DIR / f"{t}.csv")}
            if not want:
                continue
            keys = sorted(want)
            cur.execute(f"SELECT {', '.join(idm.q(c.name) for c in idm.TABLE_SPECS[t].cols)} FROM {idm.qt(schema, t)} WHERE {idm.q(idcol)} IN ({', '.join(['%s'] * len(keys))})", keys)
            got = {norm(r)[0]: norm(r) for r in cur.fetchall()}
            if got != want:
                problems.append(f"{t}: 추가 분류 행이 CSV 와 다름")
    finally:
        cur.close()
    return problems


def full_verification(S, sec, cnx, schema, ctx, label, aux_before, merged_source):
    """커밋 전(트랜잭션 내부) 또는 커밋 후(새 연결) 공통 검증."""
    sec.append(f"[{label}]")
    counts = table_counts(cnx, schema)
    for t in TABLES:
        S.check(counts[t] == EXPECTED_FINAL[t], f"{label}: {t} 행 수 {counts[t]:,} = 기대 {EXPECTED_FINAL[t]:,}")
        sec.append(f"  {t:<14}{counts[t]:>12,} (기대 {EXPECTED_FINAL[t]:,})")
    log.info("%s: 병합 CSV 와 전체 비교 중...", label)
    results = compare_all(cnx, schema, merged_source)
    report_compare(S, sec, results, f"{label} 병합 CSV 대조")
    uniq = unique_violations(cnx, schema)
    S.check(not any(uniq.values()), f"{label}: 분류 이름 UNIQUE 위반 없음 {uniq}")
    miss = check_v4_in_db(cnx, schema, ctx.v4_ids)
    S.check(not miss, f"{label}: v4 승인 AppID {len(ctx.v4_ids):,}개가 모두 DB game 에 존재" + (f" (누락 {miss[:10]})" if miss else ""))
    probs = supplement_columns_match(cnx, schema, ctx)
    S.check(not probs, f"{label}: 추가분의 모든 컬럼/연결이 추가분 CSV 와 일치" + (f" -> {probs}" if probs else ""))
    aux = aux_counts(cnx, schema)
    S.check(aux == aux_before, f"{label}: user/user_game 행 수 변화 없음 {aux_before} -> {aux}")
    return not any(s == "FAIL" for s, _ in S.checks)


def old_source(ctx):
    return lambda t: islice(idm.iter_rows(t, MERGED_DIR / f"{t}.csv"), ctx.n_old[t])


def merged_source(t):
    return idm.iter_rows(t, MERGED_DIR / f"{t}.csv")


# --------------------------------------------------------------------------- #
# F. CSV 반영
# --------------------------------------------------------------------------- #
def promote_csvs(S, ctx):
    sec = S.section("7. 기존 전처리 CSV -> 병합 CSV 반영")
    todo = [t for t in TABLES if ctx.promo[t] == "old"]
    if not todo:
        S.promotion = "ALREADY"
        sec.append("이미 data/processed/ 의 7개 CSV 가 병합 CSV 와 동일합니다(반영 불필요).")
        return
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = BACKUP_ROOT / stamp
    backup.mkdir(parents=True, exist_ok=False)
    sums = []
    for t in todo:
        src, dst = PROCESSED / f"{t}.csv", backup / f"{t}.csv"
        shutil.copy2(src, dst)
        if sha256_of(dst) != ctx.hashes[t]["processed"]:
            raise PromotionError(f"백업 해시 불일치: {t}.csv (백업을 만들지 못해 원본을 교체하지 않았습니다)")
        sums.append(f"{ctx.hashes[t]['processed']}  {t}.csv")
    (backup / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    sec.append(f"백업: {backup} ({len(todo)}개 파일, SHA-256 검증 완료, SHA256SUMS.txt 포함)")
    replaced = []
    try:
        for t in todo:
            tmp = PROCESSED / f"{t}.csv.promote.tmp"
            shutil.copyfile(MERGED_DIR / f"{t}.csv", tmp)
            if sha256_of(tmp) != ctx.hashes[t]["merged"]:
                raise PromotionError(f"임시 복사본 해시 불일치: {t}.csv")
            os.replace(tmp, PROCESSED / f"{t}.csv")
            replaced.append(t)
            sec.append(f"  반영: {t}.csv")
        bad = [t for t in TABLES if sha256_of(PROCESSED / f"{t}.csv") != ctx.hashes[t]["merged"]]
        if bad:
            raise PromotionError(f"반영 후 해시 불일치: {bad}")
    except Exception as exc:  # noqa: BLE001
        restored, failed = [], []
        for t in replaced:
            try:
                tmp = PROCESSED / f"{t}.csv.restore.tmp"
                shutil.copyfile(backup / f"{t}.csv", tmp)
                os.replace(tmp, PROCESSED / f"{t}.csv")
                restored.append(t)
            except Exception:  # noqa: BLE001
                failed.append(t)
        for leftover in PROCESSED.glob("*.csv.promote.tmp"):
            try:
                leftover.unlink()
            except OSError:
                pass
        S.promotion = "FAILED"
        S.recovery += [
            "DB 는 COMMIT 되어 있으나 data/processed/ CSV 반영이 실패했습니다.",
            f"  원인: {redact(exc)}",
            f"  백업 위치: {backup}",
            f"  자동 복원 성공: {restored or '없음'} / 실패: {failed or '없음'}",
            "  복구 방법(PowerShell): 백업의 7개 파일을 data\\processed\\ 로 되돌리거나(원복),",
            "    병합 파일을 복사해 반영을 마무리합니다(DB 는 이미 병합 상태이므로 병합본이 최종본입니다):",
            f"    Copy-Item '{MERGED_DIR}\\*.csv' '{PROCESSED}' -Force",
            "  이후 --execute 를 다시 실행하면 DB 는 이미 적재된 상태(NEW)로 인식되어 INSERT 없이 검증과 CSV 반영만 수행합니다.",
        ]
        raise PromotionError(str(exc)) from exc
    S.promotion = "DONE"
    sec.append("반영 완료: data/processed/ 의 7개 CSV 가 병합 CSV 와 SHA-256 동일. (supplemental/, merged/ 폴더는 그대로 둠)")
    sec.append("참고: data/processed/preprocess_report.md 등 기존 보고서는 갱신하지 않았으므로 이전 행 수를 기재하고 있습니다.")
    sec.append(f"원복이 필요하면: Copy-Item '{backup}\\*.csv' '{PROCESSED}' -Force  (DB 와 CSV 가 어긋나므로 DB 도 함께 복원해야 함)")


# --------------------------------------------------------------------------- #
# 실행
# --------------------------------------------------------------------------- #
def run(args, S):
    ctx = stage_files(S)
    if args.files_only:
        S.final = "FILES_ONLY_OK" if not S.fails() else "FILES_ONLY_FAILED"
        return 0 if not S.fails() else 1
    if S.fails():
        S.final = "FAILED_PREFLIGHT"
        return 2

    config, schema = idm.load_config()
    if schema == idm.TEST_SCHEMA:
        raise idm.PreflightError(f".env 의 DB_NAME 이 테스트 스키마({idm.TEST_SCHEMA})입니다. 실제 스키마를 확인하세요.")
    idm.q(schema)
    S.schema = schema
    sec = S.section("2. DB 점검 (읽기 전용)")
    cnx = cnx2 = None
    locked = False
    try:
        cnx = idm.connect(config)
        cur = cnx.cursor()
        exists = idm.fetch_one(cur, "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (schema,))[0]
        if not exists:
            raise idm.PreflightError(f"대상 스키마 `{schema}` 가 존재하지 않습니다. 이 스크립트는 스키마를 만들지 않습니다.")
        cnx.database = schema
        idm.check_server(cur, schema)
        idm.check_structure(cur, schema)
        sec.append("서버/스키마/테이블 구조(컬럼·타입·NULL·PK·UNIQUE·FK·InnoDB) 점검 통과 (import_data.py 규칙)")
        got = idm.fetch_one(cur, "SELECT GET_LOCK(%s, 0)", (LOCK_NAME,))[0]
        if got != 1:
            raise idm.PreflightError("다른 증분 적재 프로세스가 실행 중입니다(GET_LOCK 실패). 변경 없음.")
        locked = True
        cur.close()

        counts = table_counts(cnx, schema)
        old_counts = {t: ctx.n_old[t] for t in TABLES}
        if counts == old_counts:
            state = "OLD"
        elif counts == EXPECTED_FINAL:
            state = "NEW"
        else:
            state = "MIXED"
        S.db_before = state
        sec.append("현재 DB 행 수: " + ", ".join(f"{t}={counts[t]:,}" for t in TABLES))
        sec.append(f"상태 판정: {state} (OLD=기존 CSV 와 같은 행 수, NEW=최종 기대 행 수, MIXED=그 외)")
        if state == "MIXED":
            S.check(False, "DB 행 수가 기존 상태(OLD)도 최종 상태(NEW)도 아님 - 부분 적재/외부 변경 가능성")
            raise idm.PreflightError("DB 상태가 OLD/NEW 가 아닙니다. 아무것도 변경하지 않고 중단합니다. (보고서의 행 수를 확인하세요)")
        aux_before = aux_counts(cnx, schema)
        sec.append(f"user/user_game 행 수(읽기 전용): {aux_before}")

        # DB 전체 내용 점검 (OLD: 기존 CSV 와, NEW: 병합 CSV 와)
        sec2 = S.section("3. 적재 전 DB 전체 비교")
        if state == "OLD":
            log.info("DB 전체를 기존 전처리 CSV 와 비교합니다...")
            res = compare_all(cnx, schema, old_source(ctx))
            if not report_compare(S, sec2, res, "적재 전 DB = 기존 CSV"):
                S.final = "FAILED_PREFLIGHT"
                raise idm.PreflightError("DB 내용이 기존 전처리 CSV 와 일치하지 않습니다. 변경 없이 중단합니다.")
        else:
            sec2.append("이미 NEW 상태이므로 INSERT 하지 않고 아래 검증에서 DB 전체를 병합 CSV 와 비교합니다.")

        if args.dry_run:
            sec2.append("DRY-RUN: 여기까지 DB/파일은 변경되지 않았습니다.")
            if state == "NEW":
                ok = full_verification(S, S.section("4. DRY-RUN: 이미 적재된 DB 검증"), cnx, schema, ctx, "DRY-RUN(NEW)", aux_before, merged_source)
                S.final = "DRY_RUN_ALREADY_APPLIED" if ok else "DRY_RUN_FAILED"
                return 0 if ok else 1
            S.final = "DRY_RUN_OK"
            return 0

        if not args.no_promote and ctx.promo_state == "partial":
            S.recovery.append("data/processed/ 의 일부 파일만 병합본입니다(이전 실행 중단 가능성). 이 실행이 남은 파일을 백업 후 반영합니다.")

        if state == "OLD":
            confirm(args, schema, ctx)
            insert_stage(S, cnx, schema, ctx, aux_before, args.batch_size)
        else:
            S.check(True, "이미 적재된 상태(NEW): INSERT 생략")
            ok = full_verification(S, S.section("4. 이미 적재된 DB 검증"), cnx, schema, ctx, "재실행 검증", aux_before, merged_source)
            if not ok:
                S.final = "FAILED_VERIFY"
                return 1
            S.committed = True  # 이전 실행에서 커밋됨

        if state == "OLD" and not S.committed:
            return 1

        # 커밋 후 새 연결로 재확인 (OLD 에서 방금 커밋한 경우)
        if state == "OLD":
            cnx2 = idm.connect(config)
            cnx2.database = schema
            ok = full_verification(S, S.section("6. COMMIT 후 새 연결 재확인"), cnx2, schema, ctx, "커밋 후 재확인", aux_before, merged_source)
            S.post_verified = "통과" if ok else "실패"
            if not ok:
                S.final = "COMMITTED_POST_VERIFY_FAILED"
                S.recovery += [
                    "DB 는 COMMIT 되었으나 커밋 후 재확인이 실패했습니다. CSV 는 반영하지 않았습니다(data/processed/ 는 기존 상태).",
                    "  이 스크립트는 DELETE 를 사용하지 않으므로 자동 원복하지 않습니다. 보고서의 불일치 항목을 확인하고,",
                    "  필요하면 사전 백업(mysqldump)에서 복원하거나 추가분 ID(supplemental/*.csv) 기준으로 수동 정리하세요.",
                    "  원인 해소 후 --dry-run 으로 상태를 확인할 수 있습니다.",
                ]
                return 1
        else:
            S.post_verified = "통과"

        if args.no_promote:
            S.promotion = "SKIPPED(--no-promote)"
            S.final = "COMPLETED_DB_ONLY" if state == "OLD" else "ALREADY_COMPLETED_DB_ONLY"
            return 0
        try:
            promote_csvs(S, ctx)
        except PromotionError as exc:
            S.final = "COMMITTED_PROMOTION_FAILED"
            if S.promotion != "FAILED":
                S.promotion = "FAILED(백업 단계)"
                S.recovery += [
                    "DB 는 COMMIT 되어 있으나 data/processed/ CSV 반영 전 백업 단계에서 실패했습니다(원본 CSV 는 교체되지 않음).",
                    f"  원인: {redact(exc)}",
                    "  조치: 원인(디스크 공간/권한)을 해결한 뒤 --execute 를 다시 실행하면 DB 는 NEW 로 인식되어 INSERT 없이 CSV 반영만 수행합니다.",
                ]
            return 1
        S.final = "COMPLETED" if state == "OLD" else "ALREADY_COMPLETED"
        return 0
    finally:
        for c in (cnx2, cnx):
            if c is not None and c.is_connected():
                try:
                    if c is cnx and locked:
                        rc = c.cursor()
                        rc.execute("SELECT RELEASE_LOCK(%s)", (LOCK_NAME,))
                        rc.fetchall()
                        rc.close()
                except Exception:  # noqa: BLE001
                    pass
                c.close()


def confirm(args, schema, ctx):
    total = sum(i.rows for i in ctx.supp.values())
    if args.confirm is not None:
        if args.confirm != schema:
            raise idm.PreflightError("--confirm 값이 대상 스키마 이름과 다릅니다.")
        return
    print(f"\n[주의] 실제 스키마 `{schema}` 에 추가분 총 {total:,}행(game {ctx.supp['game'].rows:,}행)을 INSERT 합니다.")
    print("       실행 전에 mysqldump 등으로 DB 백업을 받아 두었는지 확인하세요.")
    try:
        answer = input("계속하려면 대상 스키마 이름을 그대로 입력하세요: ").strip()
    except EOFError:
        raise idm.PreflightError("대화형 입력을 받을 수 없습니다. --confirm 스키마명 을 지정하세요.") from None
    if answer != schema:
        raise idm.PreflightError("입력한 스키마 이름이 일치하지 않아 중단합니다. (변경 없음)")


def insert_stage(S, cnx, schema, ctx, aux_before, batch_size):
    sec = S.section("4. 추가분 INSERT (단일 트랜잭션)")
    in_txn = False
    try:
        idm.begin_load_transaction(cnx)
        in_txn = True
        cur = cnx.cursor()
        sec.append("적재 트랜잭션 시작 (autocommit=OFF, 배치별 커밋 없음)")
        before = table_counts(cnx, schema)
        if before != {t: ctx.n_old[t] for t in TABLES}:
            raise idm.AbortLoad("트랜잭션 시작 직후 DB 행 수가 OLD 상태와 다릅니다(다른 세션의 변경 가능성).")
        timings = {}
        for t in TABLES:
            n = ctx.supp[t].rows
            log.info("적재 시작: %s (%s행)", t, f"{n:,}")
            timings[t] = idm.load_table(cur, schema, t, ctx.supp[t], batch_size)
            sec.append(f"  {t:<14}{n:>10,}행 INSERT ({idm.format_duration(timings[t])})")
        cur.close()
        log.info("커밋 전 검증 중 (CSV 대비 행 수/ID 범위/NULL 수/PK 중복/FK 고아, 전체 비교)...")
        results, problems = idm.verify_db(cnx.cursor(), schema, ctx.merged)
        sec3 = S.section("5. 커밋 전 검증 (트랜잭션 내부)")
        for table, csv_rows, db_rows, ok in results:
            sec3.append(f"  {table:<14}병합 CSV {csv_rows:>10,} / DB {db_rows:>10,}  {'OK' if ok else 'XX'}")
        for p in problems:
            S.check(False, f"커밋 전 import_data 검증: {p}")
        S.check(not problems, "커밋 전 행 수/ID 범위/NULL 수/PK 중복/FK 고아 행/문자열 'NULL' 검증 (import_data.verify_db 규칙)")
        full_verification(S, sec3, cnx, schema, ctx, "커밋 전", aux_before, merged_source)
        if S.fails():
            raise idm.AbortLoad("커밋 전 검증 실패:\n  - " + "\n  - ".join(S.fails()))
        cnx.commit()
        S.committed = True
        in_txn = False
        cnx.autocommit = True
        sec.append("COMMIT 완료")
        log.info("COMMIT 완료")
    except BaseException:
        if in_txn and cnx.is_connected():
            try:
                cnx.rollback()
                S.rolled_back = True
                log.error("ROLLBACK 완료 - 추가분이 반영되지 않았습니다.")
            except Exception as rb:  # noqa: BLE001
                log.error("ROLLBACK 중 오류: %s (연결이 끊기면 서버가 자동 롤백합니다)", redact(rb))
        if S.rolled_back:
            try:
                cnx.autocommit = True
                after = table_counts(cnx, schema)
                same = after == {t: ctx.n_old[t] for t in TABLES}
                S.check(same, f"ROLLBACK 후 DB 행 수가 적재 전(OLD)과 동일: {after}")
            except Exception:  # noqa: BLE001
                pass
        raise


def parse_args():
    ap = argparse.ArgumentParser(description="누락 게임 추가분을 MySQL steammate DB 에 증분 적재합니다. 모드를 반드시 지정해야 합니다.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--files-only", action="store_true", help="DB 접속 없이 CSV/해시/전처리 보고서만 점검")
    mode.add_argument("--dry-run", action="store_true", help="DB 읽기 전용 점검(DB/파일 변경 없음)")
    mode.add_argument("--execute", action="store_true", help="실제 적재 + 검증 + COMMIT + CSV 반영")
    ap.add_argument("--batch-size", type=int, default=idm.DEFAULT_BATCH_SIZE)
    ap.add_argument("--confirm", default=None, metavar="SCHEMA", help="--execute 비대화형 실행용: 대상 스키마 이름")
    ap.add_argument("--no-promote", action="store_true", help="DB 만 반영하고 data/processed/ CSV 반영은 생략")
    args = ap.parse_args()
    if args.batch_size < 1:
        ap.error("--batch-size 는 1 이상이어야 합니다.")
    return args


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    args = parse_args()
    mode = "files-only" if args.files_only else "dry-run" if args.dry_run else "execute"
    S = State(mode)
    code = 1
    try:
        code = run(args, S)
    except idm.PreflightError as exc:
        log.error("사전 점검 실패: %s", redact(exc))
        if S.final in ("NOT_STARTED", "FAILED_PREFLIGHT"):
            S.final = "FAILED_PREFLIGHT"
        S.sections.append(("오류", [f"사전 점검 실패(변경 없음 또는 기존 상태 유지): {redact(exc)}"]))
        code = 2
    except idm.AbortLoad as exc:
        log.error("적재 중단: %s", redact(exc))
        S.final = "ROLLED_BACK" if S.rolled_back else "FAILED"
        S.sections.append(("오류", [f"적재 중단: {redact(exc)}"]))
        code = 1
    except idm.MySQLError as exc:
        log.error("MySQL 오류 (errno=%s): %s", exc.errno, redact(exc.msg))
        S.final = "ROLLED_BACK" if S.rolled_back else ("FAILED_AFTER_COMMIT" if S.committed else "FAILED")
        S.sections.append(("오류", [f"MySQL 오류 errno={exc.errno}: {redact(exc.msg)}"]))
        code = 1
    except PromotionError:
        code = 1
    except KeyboardInterrupt:
        log.error("사용자에 의해 중단되었습니다.")
        S.final = "INTERRUPTED" + ("_AFTER_COMMIT" if S.committed else "")
        code = 1
    except OSError as exc:
        log.error("파일/네트워크 오류: %s", redact(exc))
        S.final = "FAILED_AFTER_COMMIT" if S.committed else "FAILED"
        S.sections.append(("오류", [f"파일/네트워크 오류: {redact(exc)}"]))
        code = 1
    if S.committed and S.final in ("FAILED_AFTER_COMMIT", "INTERRUPTED_AFTER_COMMIT") and not S.recovery:
        S.recovery.append("DB 는 이미 COMMIT 되었습니다. --execute 를 다시 실행하면 NEW 상태로 인식하여 INSERT 없이 검증과 CSV 반영만 수행합니다.")
    if S.fails() and code == 0:
        code = 1
    write_report(S)
    return code


if __name__ == "__main__":
    sys.exit(main())
