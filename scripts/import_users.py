"""사용자 데이터(user, user_game) MySQL 적재 스크립트 (steammate DB, 게임 관련 7개 테이블은 변경하지 않는다).

모드를 반드시 지정해야 하며, 지정하지 않으면 아무 작업도 하지 않고 종료한다.

    python scripts/import_users.py --dry-run     # DB 읽기 전용 사전 점검 (DB/파일 변경 없음, 결과는 콘솔과 user_import_dryrun_report.txt)
    python scripts/import_users.py --execute     # 실제 적재 + 커밋 전/후 검증 (결과는 data/reports/user_import_report.txt)

옵션: --batch-size N (기본 5000), --confirm 스키마명 (--execute 비대화형 실행용)

입력
  data/processed/user.csv, user_game.csv, game.csv, data/reports/user_preprocessing_report.txt, sql/schema_01.sql(구조 기대값은 아래 정의),
  .env (DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME; 값은 출력하지 않음)
  import_data.py 의 연결/서버 점검/게임 테이블 구조 점검/CSV 변환/배치 INSERT/경고 검사/접속정보 마스킹을 수정 없이 import 하여 재사용한다.
  user / user_game 의 Spec 은 import_data.TABLE_SPECS 에 실행 중에만 등록한다(파일은 수정하지 않음).

적재 전 점검 (--dry-run 과 --execute 공통, DB 읽기 전용)
  - 대상 스키마는 steammate 여야 한다. 서버/스키마 설정과 7개 게임 테이블 + user/user_game 구조(컬럼/타입/NULL/PK/UNIQUE/FK/InnoDB)를 확인한다.
  - 게임 7개 테이블 행 수가 기대값(game 150,676 등)과 같아야 하고, 변경 감지를 위해 CHECKSUM TABLE 값을 기록한다.
  - user, user_game 상태: EMPTY(둘 다 0행) -> 적재 가능 / FULL(기대 행 수) -> 이미 적재됨: INSERT 없이 전체 검증만 /
    그 외 -> 아무것도 하지 않고 중단. GET_LOCK 으로 동시 실행을 막는다.
  - CSV: 전처리 보고서가 PASS(FAIL 0) 이고, user.csv/user_game.csv 의 SHA-256 이 보고서에 기록된 값과 같아야 한다(검증 후 변경 감지).
    PK/FK/타입/길이/NULL(steam_id, country 빈 필드는 NULL), 닉네임 규칙(User_{user_id}), 예상 수치를 점검하고 하나라도 다르면 중단한다.
  - user_game 의 모든 game_id 가 실제 DB game 테이블에 존재해야 한다.

적재 (--execute)
  하나의 트랜잭션에서 user -> user_game 순서로 명시적 user_id 와 함께 배치(5,000행) INSERT. 배치별 커밋 없음.
  MySQL 경고/오류, 커밋 전 검증 실패 시 전체 ROLLBACK. COMMIT 후 새 연결로 같은 검증을 다시 수행한다.

안전 규칙
  - DELETE / TRUNCATE / DROP / REPLACE / INSERT IGNORE / ON DUPLICATE KEY 를 쓰지 않고 DDL 이나 스키마 변경도 하지 않는다.
  - FOREIGN_KEY_CHECKS / UNIQUE_CHECKS 를 변경하지 않는다. 게임 7개 테이블은 SELECT/CHECKSUM TABLE 만 한다.
  - 재실행해도 이중 적재되지 않는다(상태 판정 + 명시 PK + 단일 트랜잭션 + GET_LOCK).
  - 실행 전에 mysqldump 로 DB 백업을 받아 두는 것을 권장한다(스크립트는 만들지 않는다).

종료 코드: 0 = 성공/이미 적재됨/dry-run 통과, 1 = 적재·검증 실패(ROLLBACK 또는 커밋 후 문제; 보고서 참조), 2 = 실행 전 점검 실패(변경 없음)
"""

import argparse
import hashlib
import logging
import re
import sys
import time
from collections import Counter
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
REPORTS = PROJECT_ROOT / "data" / "reports"
USER_CSV, UG_CSV, GAME_CSV = PROCESSED / "user.csv", PROCESSED / "user_game.csv", PROCESSED / "game.csv"
PREPROCESS_REPORT = REPORTS / "user_preprocessing_report.txt"
REPORT_FILE = REPORTS / "user_import_report.txt"
DRYRUN_REPORT = REPORTS / "user_import_dryrun_report.txt"
TARGET_SCHEMA = "steammate"
LOCK_NAME = "steammate_user_import"
GAME_TABLES = idm.LOAD_ORDER
NEW_TABLES = ("user", "user_game")
IN_CHUNK = 1000
NICK_FMT = "User_{}"
MIN_OWNED, MIN_PLAYED, MIN_MINUTES = 5, 3, 600

# 사용자가 지정한 기대값
EXPECTED_GAME_COUNTS = {
    "game": 150_676, "genre": 33, "tag": 467, "category": 68,
    "game_genre": 409_957, "game_tag": 1_183_114, "game_category": 698_315,
}
EXPECTED = {
    "user_rows": 12_393, "user_game_rows": 94_179, "total_minutes": 190_874_298,
    "users_with_games": 11_754, "users_without_games": 639, "zero_minute_rows": 36_073, "cond_all": 2_484,
}

# user / user_game Spec 등록 (import_data 의 iter_rows / load_table / preflight_csv 재사용용, 파일은 수정하지 않음)
idm.TABLE_SPECS["user"] = idm.Spec(
    cols=(idm._uint("user_id", auto=True), idm._str("nickname", 100), idm._str("steam_id", 20, nullable=True),
          idm.Col("country", "str", True, "char(2)", max_len=2)),
    pk=("user_id",), unique=(("steam_id",),))
idm.TABLE_SPECS["user_game"] = idm.Spec(
    cols=(idm._uint("user_id"), idm._uint("game_id"), idm._uint("playtime_minutes")),
    pk=("user_id", "game_id"),
    fks=((("user_id",), "user", ("user_id",)), (("game_id",), "game", ("game_id",))))

log = logging.getLogger("import_users")
redact = idm.redact


# --------------------------------------------------------------------------- #
# 상태 / 보고서
# --------------------------------------------------------------------------- #
class State:
    def __init__(self, mode):
        self.mode = mode
        self.started = time.time()
        self.schema = ""
        self.checks = []
        self.sections = []
        self.final = "NOT_STARTED"
        self.db_before = ""
        self.committed = False
        self.rolled_back = False
        self.post_verified = None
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
    fails = S.fails()
    lines = ["SteamMate 사용자 데이터 적재 보고서", "=" * 78,
             f"실행 시각: {time.strftime('%Y-%m-%d %H:%M:%S')} / 모드: {S.mode} / 소요 {time.time() - S.started:.1f}초",
             f"대상 스키마: {S.schema or '(미확인)'}",
             f"최종 상태: {S.final}",
             f"  적재 직전 상태: {S.db_before or '-'} / COMMIT: {'예' if S.committed else '아니오'} / ROLLBACK: {'예' if S.rolled_back else '아니오'}"
             f" / 커밋 후 새 연결 재검증: {S.post_verified if S.post_verified is not None else '-'}",
             f"  점검 결과: PASS {sum(1 for s, _ in S.checks if s == 'PASS')}, WARN {sum(1 for s, _ in S.checks if s == 'WARN')}, FAIL {len(fails)}"]
    for title, body in S.sections:
        lines += ["", title, "-" * 78, *body]
    lines += ["", "점검 항목", "-" * 78, *[f"[{s}] {t}" for s, t in S.checks]]
    if S.recovery:
        lines += ["", "상태 및 복구 방법", "-" * 78, *S.recovery]
    text = "\n".join(lines) + "\n"
    REPORTS.mkdir(parents=True, exist_ok=True)
    target = REPORT_FILE if S.mode == "execute" else DRYRUN_REPORT
    if S.mode == "execute" and target.exists():
        target.replace(target.with_name(f"user_import_report.{time.strftime('%Y%m%d_%H%M%S')}.prev.txt"))
    target.write_text(text, encoding="utf-8")
    print(text)


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def norm(row):
    return tuple(v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v for v in row)


# --------------------------------------------------------------------------- #
# 파일 점검 (DB 미접속)
# --------------------------------------------------------------------------- #
def stage_files(S):
    sec = S.section("1. 파일 점검 (DB 미접속)")
    for p in (USER_CSV, UG_CSV, GAME_CSV, PREPROCESS_REPORT, idm.PROJECT_ROOT / "sql" / "schema_01.sql"):
        if not p.is_file():
            raise idm.PreflightError(f"입력 파일이 없습니다: {p}")
    text = PREPROCESS_REPORT.read_text(encoding="utf-8")
    m = re.search(r"종합:\s*(PASS|WARN|FAIL)\s*\(PASS\s*(\d+),\s*WARN\s*(\d+),\s*FAIL\s*(\d+)\)", text)
    if not m:
        raise idm.PreflightError("전처리 보고서에서 '종합: ... (PASS n, WARN n, FAIL n)' 줄을 찾지 못했습니다.")
    S.check(m.group(1) in ("PASS", "WARN") and int(m.group(4)) == 0 and "최종 CSV 확정: 예" in text,
            f"사용자 전처리 보고서: 종합 {m.group(1)} (PASS {m.group(2)}, WARN {m.group(3)}, FAIL {m.group(4)}), 최종 CSV 확정 예")
    hm = re.search(r"SHA-256:\s*user\.csv=([0-9a-f]+),\s*user_game\.csv=([0-9a-f]+)", text)
    ctx = SimpleNamespace()
    if not hm:
        S.check(False, "전처리 보고서에 user.csv/user_game.csv SHA-256 기록이 없음")
    else:
        for name, path, want in (("user.csv", USER_CSV, hm.group(1)), ("user_game.csv", UG_CSV, hm.group(2))):
            have = sha256(path)
            S.check(have.startswith(want), f"{name} SHA-256 이 전처리 검증 시점의 값과 일치({want}...)")
            sec.append(f"{name}: SHA-256 {have[:16]}... (보고서 {want})")

    log.info("CSV 사전 검증 (타입/길이/NULL)")
    ctx.user_info = idm.preflight_csv("user", USER_CSV)
    ctx.ug_info = idm.preflight_csv("user_game", UG_CSV)
    game_ids = {r[0] for r in idm.iter_rows("game", GAME_CSV)}
    ctx.game_rows = len(game_ids)
    users, bad_nick, bad_null = set(), 0, 0
    for uid, nick, steam, country in idm.iter_rows("user", USER_CSV):
        if uid in users:
            S.check(False, f"user.csv PK 중복: {uid}")
        users.add(uid)
        if nick != NICK_FMT.format(uid):
            bad_nick += 1
        if steam is not None or country is not None:
            bad_null += 1
    pairs, owned, played, mins = set(), Counter(), Counter(), Counter()
    total_minutes = zero_rows = fk_user = fk_game = 0
    dup = 0
    for uid, gid, m_ in idm.iter_rows("user_game", UG_CSV):
        key = (uid << 32) | gid
        if key in pairs:
            dup += 1
        pairs.add(key)
        owned[uid] += 1
        mins[uid] += m_
        total_minutes += m_
        if m_ > 0:
            played[uid] += 1
        else:
            zero_rows += 1
        fk_user += uid not in users
        fk_game += gid not in game_ids
    ctx.users, ctx.game_ids = users, game_ids
    ctx.ug_game_ids = {k & 0xFFFFFFFF for k in pairs}
    ctx.csv = SimpleNamespace(
        user_rows=ctx.user_info.rows, user_game_rows=ctx.ug_info.rows, total_minutes=total_minutes,
        users_with_games=len(owned), users_without_games=len(users) - len(owned), zero_minute_rows=zero_rows,
        cond_owned=sum(1 for u in users if owned[u] >= MIN_OWNED), cond_played=sum(1 for u in users if played[u] >= MIN_PLAYED),
        cond_minutes=sum(1 for u in users if mins[u] >= MIN_MINUTES),
        cond_all=sum(1 for u in users if owned[u] >= MIN_OWNED and played[u] >= MIN_PLAYED and mins[u] >= MIN_MINUTES))
    S.check(len(users) == ctx.user_info.rows, f"user.csv PK(user_id) 중복 없음 ({ctx.user_info.rows:,}행)")
    S.check(dup == 0 and len(pairs) == ctx.ug_info.rows, f"user_game.csv PK(user_id, game_id) 중복 없음 ({ctx.ug_info.rows:,}행)")
    S.check(fk_user == 0, f"CSV FK: user_game.user_id 가 모두 user.csv 에 존재 (위반 {fk_user})")
    S.check(fk_game == 0, f"CSV FK: user_game.game_id 가 모두 game.csv({ctx.game_rows:,}행)에 존재 (위반 {fk_game})")
    S.check(bad_nick == 0, f"닉네임이 모두 User_{{user_id}} 규칙 (위반 {bad_nick})")
    S.check(bad_null == 0, f"steam_id/country 가 모두 NULL(빈 필드) (위반 {bad_null})")
    S.check(ctx.game_rows == EXPECTED_GAME_COUNTS["game"], f"game.csv 행 수 {ctx.game_rows:,} = 기대 {EXPECTED_GAME_COUNTS['game']:,}")
    for key, label in (("user_rows", "user.csv 행 수"), ("user_game_rows", "user_game.csv 행 수"), ("total_minutes", "총 플레이 시간(분)"),
                       ("users_with_games", "게임 기록 보존 사용자"), ("users_without_games", "게임 기록 없는 사용자"),
                       ("zero_minute_rows", "구매 전용 0분 관계"), ("cond_all", "추천 분석 대상(세 조건 충족)")):
        got = getattr(ctx.csv, key)
        S.check(got == EXPECTED[key], f"CSV 예상 수치: {label} {got:,} = 기대 {EXPECTED[key]:,}")
    sec.append(f"CSV: user {ctx.csv.user_rows:,}행, user_game {ctx.csv.user_game_rows:,}행, 총 {ctx.csv.total_minutes:,}분, "
               f"게임 기록 사용자 {ctx.csv.users_with_games:,}명 / 없음 {ctx.csv.users_without_games:,}명, 0분 관계 {ctx.csv.zero_minute_rows:,}개")
    sec.append(f"CSV 추천 분석 대상: 보유>={MIN_OWNED} {ctx.csv.cond_owned:,}, 플레이>={MIN_PLAYED} {ctx.csv.cond_played:,}, "
               f"{MIN_MINUTES}분 이상 {ctx.csv.cond_minutes:,}, 세 조건 {ctx.csv.cond_all:,}")
    return ctx


# --------------------------------------------------------------------------- #
# DB 읽기 유틸
# --------------------------------------------------------------------------- #
def check_user_structure(cursor, schema):
    problems = []
    cursor.execute("SELECT TABLE_NAME, ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN (%s, %s)",
                   (schema, *NEW_TABLES))
    engines = {idm.text(a): idm.text(b) for a, b in cursor.fetchall()}
    for t in NEW_TABLES:
        if t not in engines:
            problems.append(f"테이블 `{t}` 이(가) 없습니다.")
        elif (engines[t] or "").lower() != "innodb":
            problems.append(f"`{t}` ENGINE 이 InnoDB 가 아닙니다: {engines[t]}")
    cursor.execute("SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, EXTRA, CHARACTER_SET_NAME FROM information_schema.COLUMNS "
                   "WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN (%s, %s) ORDER BY TABLE_NAME, ORDINAL_POSITION", (schema, *NEW_TABLES))
    actual = {}
    for t, c, ctype, nullable, extra, cset in cursor.fetchall():
        ctype = re.sub(r"^(tinyint|smallint|mediumint|int|bigint)\(\d+\)", r"\1", idm.text(ctype).lower())
        actual.setdefault(idm.text(t), []).append((idm.text(c), ctype, idm.text(nullable) == "YES", "auto_increment" in idm.text(extra).lower(), idm.text(cset)))
    for t in NEW_TABLES:
        spec, got = idm.TABLE_SPECS[t], actual.get(t, [])
        if [g[0] for g in got] != [c.name for c in spec.cols]:
            problems.append(f"`{t}` 컬럼 목록/순서 불일치: DB={[g[0] for g in got]}")
            continue
        for col, (_n, ctype, nullable, auto, cset) in zip(spec.cols, got):
            if ctype != col.db_type:
                problems.append(f"`{t}`.`{col.name}` 타입 불일치: DB={ctype} / 기대={col.db_type}")
            if nullable != col.nullable:
                problems.append(f"`{t}`.`{col.name}` NULL 허용 불일치")
            if auto != col.auto_increment:
                problems.append(f"`{t}`.`{col.name}` AUTO_INCREMENT 불일치: DB={auto}")
            if col.kind == "str" and (cset or "").lower() != "utf8mb4":
                problems.append(f"`{t}`.`{col.name}` charset 이 utf8mb4 가 아닙니다: {cset}")
    cursor.execute("SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s "
                   "AND TABLE_NAME IN (%s, %s) ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX", (schema, *NEW_TABLES))
    idx = {}
    for t, name, non_unique, c in cursor.fetchall():
        e = idx.setdefault((idm.text(t), idm.text(name)), [int(non_unique), []])
        e[1].append(idm.text(c))
    for t in NEW_TABLES:
        spec = idm.TABLE_SPECS[t]
        pk = idx.get((t, "PRIMARY"))
        if not pk or tuple(pk[1]) != spec.pk:
            problems.append(f"`{t}` PRIMARY KEY 불일치: DB={pk[1] if pk else None} / 기대={list(spec.pk)}")
        for ucols in spec.unique:
            if not any(k[0] == t and v[0] == 0 and tuple(v[1]) == ucols for k, v in idx.items()):
                problems.append(f"`{t}` 에 UNIQUE 인덱스 {list(ucols)} 가 없습니다.")
    cursor.execute("SELECT TABLE_NAME, CONSTRAINT_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
                   "WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL AND TABLE_NAME IN (%s, %s) ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION",
                   (schema, *NEW_TABLES))
    fks = {}
    for t, cons, c, rt, rc in cursor.fetchall():
        e = fks.setdefault((idm.text(t), idm.text(cons)), [idm.text(rt), [], []])
        e[1].append(idm.text(c))
        e[2].append(idm.text(rc))
    for t in NEW_TABLES:
        want = {(cols, rt, rcols) for cols, rt, rcols in idm.TABLE_SPECS[t].fks}
        have = {(tuple(v[1]), v[0], tuple(v[2])) for (tt, _c), v in fks.items() if tt == t}
        for miss in sorted(want - have):
            problems.append(f"`{t}` FOREIGN KEY 없음: {miss[0]} -> {miss[1]}{miss[2]}")
    if problems:
        raise idm.PreflightError("user/user_game 테이블 구조가 기대와 다릅니다:\n  - " + "\n  - ".join(problems))


def count_tables(cnx, schema, tables):
    cur = cnx.cursor()
    try:
        return {t: idm.fetch_one(cur, f"SELECT COUNT(*) FROM {idm.qt(schema, t)}")[0] for t in tables}
    finally:
        cur.close()


def game_fingerprint(cnx, schema):
    """게임 관련 7개 테이블의 행 수 + CHECKSUM TABLE (읽기 전용)."""
    counts = count_tables(cnx, schema, GAME_TABLES)
    cur = cnx.cursor()
    try:
        cur.execute("CHECKSUM TABLE " + ", ".join(idm.qt(schema, t) for t in GAME_TABLES))
        sums = {idm.text(name).split(".")[-1]: chk for name, chk in cur.fetchall()}
    finally:
        cur.close()
    return {"counts": counts, "checksums": sums}


def compare_rows(cnx, schema, table, csv_rows):
    """DB 테이블 전체와 CSV 행을 PK 기준으로 컬럼 값까지 비교한다."""
    spec = idm.TABLE_SPECS[table]
    cols = ", ".join(idm.q(c.name) for c in spec.cols)
    n_pk = len(spec.pk)
    expected = {}
    res = SimpleNamespace(table=table, csv_rows=0, db_rows=0, missing=0, extra=0, changed=0, samples=[])
    for row in csv_rows:
        res.csv_rows += 1
        expected[row[:n_pk]] = row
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
                want = expected.pop(row[:n_pk], None)
                if want is None:
                    res.extra += 1
                    if len(res.samples) < 5:
                        res.samples.append(f"DB 에만 존재: {row}")
                elif want != row:
                    res.changed += 1
                    if len(res.samples) < 5:
                        res.samples.append(f"값 불일치 {row[:n_pk]}: CSV={want} / DB={row}")
    finally:
        cur.close()
    res.missing = len(expected)
    if res.missing and len(res.samples) < 5:
        res.samples.append(f"CSV 에만 존재 예: {next(iter(expected))}")
    res.ok = res.csv_rows == res.db_rows and not (res.missing or res.extra or res.changed)
    return res


def db_stats(cnx, schema):
    u, ug, g = idm.qt(schema, "user"), idm.qt(schema, "user_game"), idm.qt(schema, "game")
    cur = cnx.cursor()
    one = lambda sql: idm.fetch_one(cur, sql)[0]  # noqa: E731
    try:
        s = SimpleNamespace(
            user_rows=one(f"SELECT COUNT(*) FROM {u}"), user_game_rows=one(f"SELECT COUNT(*) FROM {ug}"),
            total_minutes=int(one(f"SELECT COALESCE(SUM(`playtime_minutes`), 0) FROM {ug}")),
            users_with_games=one(f"SELECT COUNT(DISTINCT `user_id`) FROM {ug}"),
            users_without_games=one(f"SELECT COUNT(*) FROM {u} x WHERE NOT EXISTS (SELECT 1 FROM {ug} y WHERE y.`user_id` = x.`user_id`)"),
            zero_minute_rows=one(f"SELECT COUNT(*) FROM {ug} WHERE `playtime_minutes` = 0"),
            pk_dup_user=one(f"SELECT COUNT(*) FROM (SELECT 1 FROM {u} GROUP BY `user_id` HAVING COUNT(*) > 1) d"),
            pk_dup_ug=one(f"SELECT COUNT(*) FROM (SELECT 1 FROM {ug} GROUP BY `user_id`, `game_id` HAVING COUNT(*) > 1) d"),
            fk_orphan_user=one(f"SELECT COUNT(*) FROM {ug} c LEFT JOIN {u} p ON c.`user_id` = p.`user_id` WHERE p.`user_id` IS NULL"),
            fk_orphan_game=one(f"SELECT COUNT(*) FROM {ug} c LEFT JOIN {g} p ON c.`game_id` = p.`game_id` WHERE p.`game_id` IS NULL"),
            steam_dup=one(f"SELECT COUNT(*) FROM (SELECT 1 FROM {u} WHERE `steam_id` IS NOT NULL GROUP BY `steam_id` HAVING COUNT(*) > 1) d"),
            steam_not_null=one(f"SELECT COUNT(*) FROM {u} WHERE `steam_id` IS NOT NULL"),
            country_not_null=one(f"SELECT COUNT(*) FROM {u} WHERE `country` IS NOT NULL"),
            nickname_bad=one(f"SELECT COUNT(*) FROM {u} WHERE `nickname` <> CONCAT('User_', `user_id`)"),
            cond_owned=one(f"SELECT COUNT(*) FROM (SELECT 1 FROM {ug} GROUP BY `user_id` HAVING COUNT(*) >= {MIN_OWNED}) d"),
            cond_played=one(f"SELECT COUNT(*) FROM (SELECT 1 FROM {ug} GROUP BY `user_id` HAVING SUM(`playtime_minutes` > 0) >= {MIN_PLAYED}) d"),
            cond_minutes=one(f"SELECT COUNT(*) FROM (SELECT 1 FROM {ug} GROUP BY `user_id` HAVING SUM(`playtime_minutes`) >= {MIN_MINUTES}) d"),
            cond_all=one(f"SELECT COUNT(*) FROM (SELECT 1 FROM {ug} GROUP BY `user_id` HAVING COUNT(*) >= {MIN_OWNED} "
                         f"AND SUM(`playtime_minutes` > 0) >= {MIN_PLAYED} AND SUM(`playtime_minutes`) >= {MIN_MINUTES}) d"),
        )
    finally:
        cur.close()
    return s


def game_ids_missing_in_db(cnx, schema, ids):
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


def verify_state(S, sec, cnx, schema, ctx, label, fp_before):
    """커밋 전(트랜잭션 내부) / 커밋 후(새 연결) 공통 검증."""
    sec.append(f"[{label}]")
    st = db_stats(cnx, schema)
    for key, name in (("user_rows", "user 행 수"), ("user_game_rows", "user_game 행 수"), ("total_minutes", "총 플레이 시간(분)"),
                      ("users_with_games", "게임 기록 보존 사용자"), ("users_without_games", "게임 기록 없는 사용자"),
                      ("zero_minute_rows", "구매 전용 0분 관계"), ("cond_all", "추천 분석 대상(SQL, 세 조건 충족)")):
        got = getattr(st, key)
        S.check(got == EXPECTED[key] and got == getattr(ctx.csv, key),
                f"{label}: {name} DB {got:,} = 기대 {EXPECTED[key]:,} = CSV {getattr(ctx.csv, key):,}")
        sec.append(f"  {name:<28}{got:>14,} (기대 {EXPECTED[key]:,})")
    for key, name in (("cond_owned", f"보유 게임 {MIN_OWNED}개 이상"), ("cond_played", f"플레이 게임 {MIN_PLAYED}개 이상"),
                      ("cond_minutes", f"총 플레이 {MIN_MINUTES}분 이상")):
        S.check(getattr(st, key) == getattr(ctx.csv, key), f"{label}: {name} 사용자 DB {getattr(st, key):,} = CSV {getattr(ctx.csv, key):,}")
        sec.append(f"  {name:<28}{getattr(st, key):>14,}")
    for key, name in (("pk_dup_user", "user PK 중복"), ("pk_dup_ug", "user_game PK 중복"), ("fk_orphan_user", "FK 고아(user)"),
                      ("fk_orphan_game", "FK 고아(game)"), ("steam_dup", "steam_id UNIQUE 중복"), ("steam_not_null", "steam_id NULL 아님"),
                      ("country_not_null", "country NULL 아님"), ("nickname_bad", "닉네임 규칙 위반")):
        S.check(getattr(st, key) == 0, f"{label}: {name} 0건 (실제 {getattr(st, key)})")
    log.info("%s: CSV 와 전체 행/컬럼 값 비교 중...", label)
    for t in NEW_TABLES:
        r = compare_rows(cnx, schema, t, idm.iter_rows(t, USER_CSV if t == "user" else UG_CSV))
        S.check(r.ok, f"{label}: {t} CSV 와 DB 전체 일치 (CSV {r.csv_rows:,} / DB {r.db_rows:,}, 누락 {r.missing}, 초과 {r.extra}, 값 불일치 {r.changed})")
        sec.append(f"  {t:<12}CSV {r.csv_rows:>10,} / DB {r.db_rows:>10,}  {'일치' if r.ok else '불일치'}")
        for s_ in r.samples:
            sec.append(f"      {s_}")
    missing = game_ids_missing_in_db(cnx, schema, ctx.ug_game_ids)
    S.check(not missing, f"{label}: user_game 의 game_id {len(ctx.ug_game_ids):,}개가 모두 DB game 에 존재" + (f" (누락 {missing[:10]})" if missing else ""))
    fp = game_fingerprint(cnx, schema)
    S.check(fp["counts"] == EXPECTED_GAME_COUNTS, f"{label}: 게임 7개 테이블 행 수가 기대값과 동일 {fp['counts']}")
    S.check(fp["checksums"] == fp_before["checksums"] and fp["counts"] == fp_before["counts"],
            f"{label}: 게임 7개 테이블의 행 수와 CHECKSUM 이 적재 전과 동일(변경 없음)")
    return st


# --------------------------------------------------------------------------- #
# 실행
# --------------------------------------------------------------------------- #
def run(args, S):
    ctx = stage_files(S)
    if S.fails():
        S.final = "FAILED_PREFLIGHT"
        return 2
    config, schema = idm.load_config()
    S.schema = schema
    if schema != TARGET_SCHEMA:
        raise idm.PreflightError(f".env 의 DB_NAME 이 `{TARGET_SCHEMA}` 가 아닙니다(`{schema}`). 이 스크립트는 {TARGET_SCHEMA} DB 에만 적재합니다.")
    idm.q(schema)
    sec = S.section("2. DB 점검 (읽기 전용)")
    cnx = cnx2 = None
    locked = False
    try:
        cnx = idm.connect(config)
        cur = cnx.cursor()
        if not idm.fetch_one(cur, "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (schema,))[0]:
            raise idm.PreflightError(f"대상 스키마 `{schema}` 가 존재하지 않습니다. 이 스크립트는 스키마를 만들지 않습니다.")
        cnx.database = schema
        idm.check_server(cur, schema)
        idm.check_structure(cur, schema)
        check_user_structure(cur, schema)
        sec.append("서버/스키마 설정과 게임 7개 테이블 + user/user_game 구조(컬럼·타입·NULL·PK·UNIQUE·FK·InnoDB) 점검 통과")
        if idm.fetch_one(cur, "SELECT GET_LOCK(%s, 0)", (LOCK_NAME,))[0] != 1:
            raise idm.PreflightError("다른 사용자 적재 프로세스가 실행 중입니다(GET_LOCK 실패). 변경 없음.")
        locked = True
        cur.close()

        fp = game_fingerprint(cnx, schema)
        S.check(fp["counts"] == EXPECTED_GAME_COUNTS, f"게임 7개 테이블 행 수 = 기대값 {fp['counts']}")
        sec.append("게임 테이블 행 수: " + ", ".join(f"{t}={n:,}" for t, n in fp["counts"].items()))
        if fp["counts"] != EXPECTED_GAME_COUNTS:
            raise idm.PreflightError("게임 관련 테이블 행 수가 기대값과 다릅니다(game 은 150,676행이어야 함). 적재를 중단합니다.")
        missing = game_ids_missing_in_db(cnx, schema, ctx.ug_game_ids)
        S.check(not missing, f"user_game.csv 의 game_id {len(ctx.ug_game_ids):,}개가 모두 DB game 에 존재" + (f" (누락 {missing[:10]})" if missing else ""))
        if missing:
            raise idm.PreflightError("user_game 의 game_id 중 DB 에 없는 값이 있어 적재를 중단합니다.")
        counts = count_tables(cnx, schema, NEW_TABLES)
        if counts == {"user": 0, "user_game": 0}:
            state = "EMPTY"
        elif counts == {"user": EXPECTED["user_rows"], "user_game": EXPECTED["user_game_rows"]}:
            state = "FULL"
        else:
            state = "OTHER"
        S.db_before = state
        sec.append(f"user/user_game 현재 행 수: {counts} -> 상태 {state} (EMPTY=적재 가능, FULL=이미 적재됨, OTHER=중단)")
        if state == "OTHER":
            S.check(False, f"user/user_game 이 비어 있지도 기대 행 수도 아님: {counts} (부분 적재 가능성)")
            raise idm.PreflightError("user/user_game 상태가 EMPTY/FULL 이 아닙니다. 아무것도 변경하지 않고 중단합니다.")

        if args.dry_run:
            if state == "FULL":
                verify_state(S, S.section("3. DRY-RUN: 이미 적재된 DB 검증"), cnx, schema, ctx, "DRY-RUN(FULL)", fp)
                S.final = "DRY_RUN_ALREADY_APPLIED" if not S.fails() else "DRY_RUN_FAILED"
            else:
                sec.append("DRY-RUN: 적재 가능 상태입니다. DB 는 변경되지 않았습니다.")
                S.final = "DRY_RUN_OK"
            return 0 if not S.fails() else 1

        if state == "EMPTY":
            confirm(args, schema, ctx)
            insert_stage(S, cnx, schema, ctx, fp, args.batch_size)
            cnx2 = idm.connect(config)
            cnx2.database = schema
            verify_state(S, S.section("5. COMMIT 후 새 연결 재검증"), cnx2, schema, ctx, "커밋 후 재검증", fp)
            ok = not S.fails()
            S.post_verified = "통과" if ok else "실패"
            if not ok:
                S.final = "COMMITTED_POST_VERIFY_FAILED"
                S.recovery += [
                    "DB 는 COMMIT 되었으나 커밋 후 재검증이 실패했습니다.",
                    "  이 스크립트는 DELETE 를 사용하지 않아 자동 원복하지 않습니다. 보고서의 불일치 항목을 확인하고,",
                    "  필요하면 사전 백업(mysqldump)에서 복원하거나 user/user_game 을 수동으로 정리하세요(게임 테이블은 변경되지 않았음).",
                    "  원인 해소 후 --dry-run 으로 상태를 확인할 수 있습니다.",
                ]
                return 1
            S.final = "COMPLETED"
            return 0
        verify_state(S, S.section("3. 이미 적재된 DB 검증"), cnx, schema, ctx, "재실행 검증", fp)
        S.committed = True
        S.post_verified = "통과" if not S.fails() else "실패"
        S.final = "ALREADY_COMPLETED" if not S.fails() else "ALREADY_APPLIED_VERIFY_FAILED"
        return 0 if not S.fails() else 1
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
    if args.confirm is not None:
        if args.confirm != schema:
            raise idm.PreflightError("--confirm 값이 대상 스키마 이름과 다릅니다.")
        return
    print(f"\n[주의] 실제 스키마 `{schema}` 에 user {ctx.csv.user_rows:,}행, user_game {ctx.csv.user_game_rows:,}행을 INSERT 합니다.")
    print("       실행 전에 mysqldump 등으로 DB 백업을 받아 두었는지 확인하세요.")
    try:
        answer = input("계속하려면 대상 스키마 이름을 그대로 입력하세요: ").strip()
    except EOFError:
        raise idm.PreflightError("대화형 입력을 받을 수 없습니다. --confirm 스키마명 을 지정하세요.") from None
    if answer != schema:
        raise idm.PreflightError("입력한 스키마 이름이 일치하지 않아 중단합니다. (변경 없음)")


def insert_stage(S, cnx, schema, ctx, fp, batch_size):
    sec = S.section("3. 적재 (단일 트랜잭션: user -> user_game)")
    in_txn = False
    try:
        idm.begin_load_transaction(cnx)
        in_txn = True
        sec.append("적재 트랜잭션 시작 (autocommit=OFF, 배치별 커밋 없음)")
        if count_tables(cnx, schema, NEW_TABLES) != {"user": 0, "user_game": 0}:
            raise idm.AbortLoad("트랜잭션 시작 직후 user/user_game 이 비어 있지 않습니다(다른 세션의 변경 가능성).")
        cur = cnx.cursor()
        for t, info in (("user", ctx.user_info), ("user_game", ctx.ug_info)):
            log.info("적재 시작: %s (%s행)", t, f"{info.rows:,}")
            took = idm.load_table(cur, schema, t, info, batch_size)
            sec.append(f"  {t:<12}{info.rows:>10,}행 INSERT ({idm.format_duration(took)}, 배치 {batch_size:,}행)")
        cur.close()
        verify_state(S, S.section("4. 커밋 전 검증 (트랜잭션 내부)"), cnx, schema, ctx, "커밋 전", fp)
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
                log.error("ROLLBACK 완료 - user/user_game 이 반영되지 않았습니다.")
            except Exception as rb:  # noqa: BLE001
                log.error("ROLLBACK 중 오류: %s (연결이 끊기면 서버가 자동 롤백합니다)", redact(rb))
        if S.rolled_back:
            try:
                cnx.autocommit = True
                after = count_tables(cnx, schema, NEW_TABLES)
                S.check(after == {"user": 0, "user_game": 0}, f"ROLLBACK 후 user/user_game 이 적재 전(0행)과 동일: {after}")
                fp_after = game_fingerprint(cnx, schema)
                S.check(fp_after == fp, "ROLLBACK 후 게임 7개 테이블이 적재 전과 동일")
            except Exception:  # noqa: BLE001
                pass
        raise


def parse_args():
    ap = argparse.ArgumentParser(description="사용자 데이터(user, user_game)를 MySQL steammate DB 에 적재합니다. 모드를 반드시 지정해야 합니다.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="DB 읽기 전용 사전 점검(DB/데이터 변경 없음)")
    mode.add_argument("--execute", action="store_true", help="실제 적재 + 커밋 전/후 검증")
    ap.add_argument("--batch-size", type=int, default=idm.DEFAULT_BATCH_SIZE, help="executemany 배치 크기 (기본 5000)")
    ap.add_argument("--confirm", default=None, metavar="SCHEMA", help="--execute 비대화형 실행용: 대상 스키마 이름")
    args = ap.parse_args()
    if args.batch_size < 1:
        ap.error("--batch-size 는 1 이상이어야 합니다.")
    return args


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    args = parse_args()
    S = State("dry-run" if args.dry_run else "execute")
    code = 1
    try:
        code = run(args, S)
    except idm.PreflightError as exc:
        log.error("사전 점검 실패: %s", redact(exc))
        S.final = "FAILED_PREFLIGHT"
        S.sections.append(("오류", [f"사전 점검 실패(DB 변경 없음): {redact(exc)}"]))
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
        S.recovery.append("DB 는 이미 COMMIT 되었습니다. --dry-run 으로 상태(FULL)와 검증 결과를 확인하거나 --execute 를 다시 실행(INSERT 없이 검증만)하세요.")
    if S.fails() and code == 0:
        code = 1
    write_report(S)
    return code


if __name__ == "__main__":
    sys.exit(main())
