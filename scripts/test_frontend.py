"""프론트엔드(메인페이지/공통 레이아웃) 검증 스크립트 (읽기 전용).

화면에 표시하는 고정 콘텐츠(web/content.py)를 DB 및 sql/ 원본과 대조하고, 페이지 응답을 확인한다.
실행(프로젝트 최상위): .\\.venv\\Scripts\\python.exe -m scripts.test_frontend
"""

import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.test_api import MY_GAMES  # noqa: E402
from web import content, db  # noqa: E402
from web.app import app  # noqa: E402

results = []
client = app.test_client()


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))


def parse_w1_my_games() -> list:
    text = (PROJECT_ROOT / "sql" / "basics" / "W1.sql").read_text(encoding="utf-8")
    block = text.split("WITH my_games AS (")[1].split(")", 1)[0]
    pairs = re.findall(r"(\d+)(?:\s+AS\s+game_id)?\s*,\s*(\d+)", block)
    return [(int(g), int(p)) for g, p in pairs]


def check_content_against_sources():
    print("\n=== 1. 고정 콘텐츠 vs DB / SQL 원본 ===")
    with db.get_cursor(dictionary=True) as cursor:
        ids = [g["game_id"] for g in content.HERO_GAMES]
        cursor.execute(f"SELECT game_id, game_name, header_image FROM game WHERE game_id IN ({', '.join(['%s'] * len(ids))})", tuple(ids))
        rows = {r["game_id"]: r for r in cursor.fetchall()}
        ok = all(
            g["game_id"] in rows
            and rows[g["game_id"]]["game_name"] == g["game_name"]
            and rows[g["game_id"]]["header_image"] == g["header_image"]
            for g in content.HERO_GAMES
        )
        record("대표 게임 ID/이름/이미지 URL == DB", ok, f"{len(content.HERO_GAMES)}개")

        demo_ids = [g["game_id"] for g in content.DEMO_GAMES]
        cursor.execute(f"SELECT game_id, game_name, header_image FROM game WHERE game_id IN ({', '.join(['%s'] * len(demo_ids))})", tuple(demo_ids))
        demo_rows = {r["game_id"]: r for r in cursor.fetchall()}
        record(
            "체험 데이터 게임명/이미지 URL == DB",
            all(
                demo_rows.get(g["game_id"], {}).get("game_name") == g["game_name"]
                and demo_rows[g["game_id"]]["header_image"] == g["header_image"]
                for g in content.DEMO_GAMES
            ),
        )

        counts = {}
        for key, table in (("games", "game"), ("users", "user"), ("records", "user_game")):
            cursor.execute(f"SELECT COUNT(*) AS n FROM `{table}`")
            counts[key] = cursor.fetchone()["n"]
        record("통계 수치 == DB COUNT", all(counts[s["key"]] == s["value"] for s in content.DATASET_STATS), str(counts))

    demo = [(g["game_id"], g["playtime_minutes"]) for g in content.DEMO_GAMES]
    record("체험 데이터 == sql/basics/W1.sql my_games", sorted(demo) == sorted(parse_w1_my_games()))
    record("체험 데이터 == scripts/test_api.py MY_GAMES", sorted(demo) == sorted(MY_GAMES))

    sql = (PROJECT_ROOT / "sql" / "api" / "w1_match.sql").read_text(encoding="utf-8")
    weights = sorted(float(w) for w in re.findall(r"\* (0\.\d)", sql))
    shown = sorted(w["percent"] / 100 for w in content.ALGORITHM_WEIGHTS)
    record("표시 가중치 40/30/30 == w1_match.sql 0.4/0.3/0.3", weights == shown == [0.3, 0.3, 0.4], f"sql={weights}")


def check_pages():
    print("\n=== 2. 페이지 응답 ===")
    home = client.get("/")
    html = home.get_data(as_text=True)
    record("GET / 200", home.status_code == 200)
    for text in [
        "YOUR GAME.", "YOUR MATE.", "같은 게임, 비슷한 취향.", "새로운 메이트를 만나보세요.",
        "당신의 게임 라이브러리와 플레이 스타일을 분석해 가장 잘 맞는 게임 메이트를 찾아드립니다.",
        "메이트 찾기 시작", "체험하기", "회원가입 및 Steam 계정 연동 없이 시작할 수 있습니다.",
        "150,676", "12,393", "94,179", "STEP 01", "STEP 02", "STEP 03",
        "보유 게임 유사도", "플레이 시간 유사도", "장르 유사도", "40%", "30%",
        "https://github.com/pinroad12/Steam_DB", "공식 서비스가 아니며",
    ]:
        record(f"메인 텍스트 '{text[:24]}'", text in html)
    record("대표 게임 이미지 5개 렌더링", html.count("data-hero-slide ") == 5 and html.count('data-hero-bg') == 5)

    # 정적 파일 및 링크 대상이 모두 응답하는지
    urls = set(re.findall(r'(?:href|src)="(/[^"#?]*)', html))
    bad = [u for u in urls if client.get(u).status_code != 200]
    record("내부 링크/정적 파일 모두 200", not bad, f"{len(urls)}개, 실패 {bad}")

    match = client.get("/match")
    demo = client.get("/match?demo=1")
    record("GET /match, /match?demo=1 200", match.status_code == demo.status_code == 200)
    match_html = match.get_data(as_text=True)
    demo_html = demo.get_data(as_text=True)
    for text in ["나의 게임 라이브러리", "보유한 게임과 플레이 시간을 입력해 주세요.", "01", "게임 입력", "메이트 매칭", "게임 추천",
                 "검색창에 게임명을 입력해 보세요.", "아직 추가한 게임이 없습니다.", "체험 데이터 불러오기", "전체 초기화", "메이트 분석 시작"]:
        record(f"게임 입력 화면 텍스트 '{text}'", text in match_html)
    record("체험 데이터 JSON 6개(이미지 URL 포함)", match_html.count('"header_image"') == len(content.DEMO_GAMES) and 'id="demo-data"' in match_html)
    record("?demo=1 일 때만 data-demo-requested=1", 'data-demo-requested="1"' in demo_html and 'data-demo-requested="0"' in match_html)
    record("모듈 스크립트/스타일 로드", "js/match.js" in match_html and "css/match.css" in match_html)
    urls = set(re.findall(r'(?:href|src)="(/[^"#?]*)', match_html))
    bad = [u for u in urls if client.get(u).status_code != 200]
    record("게임 입력 화면 정적 파일 모두 200", not bad, f"{len(urls)}개, 실패 {bad}")
    for name in ("state.js", "ui.js", "match.js"):
        record(f"static/js/{name} 200", client.get(f"/static/js/{name}").status_code == 200)

    # 메인페이지는 DB 에 접속하지 않는다 (통계 COUNT 쿼리 미실행)
    original = db.get_connection
    db.get_connection = lambda: (_ for _ in ()).throw(AssertionError("DB access"))
    try:
        record("메인/체험 페이지는 DB 접속 없이 렌더링", client.get("/").status_code == 200 and client.get("/match?demo=1").status_code == 200)
    finally:
        db.get_connection = original

    health = client.get("/api/health")
    record("/api/health 유지", health.status_code == 200 and health.get_json()["database"]["connected"])


def check_results_pages():
    print("\n=== 3. 메이트 추천 결과 화면 (PAGE 03) ===")
    match_html = client.get("/match").get_data(as_text=True)
    record("입력 화면의 임시 안내 모달 제거", "ready-modal" not in match_html and "분석 준비" not in match_html)

    results = client.get("/match/results")
    html = results.get_data(as_text=True)
    record("GET /match/results 200", results.status_code == 200)
    for text in [
        "당신과 닮은 메이트를 찾고 있어요.", "보유 게임, 플레이 시간, 선호 장르를 분석하고 있습니다.",
        "02", "메이트 매칭", "유사도는 어떻게 계산되나요?", "40%", "30%", "입력 정보 수정", "다시 분석하기",
        "BEST MATCH", "상세 프로필 보기", "게임 추천 보기",
        "현재 활동 중인 실제 Steam 이용자 또는 실시간 매칭 결과를 의미하지 않습니다.",
        "종합 유사도 100점은 현재 알고리즘의 조건",
    ]:
        record(f"결과 화면 텍스트 '{text[:26]}'", text in html)
    record("현재 단계(02) 강조", 'aria-current="step"><span class="flow-steps__no">02' in html)
    urls = set(re.findall(r'(?:href|src)="(/[^"#?]*)', html))
    bad = [u for u in urls if client.get(u).status_code != 200]
    record("결과 화면 링크/정적 파일 모두 200", not bad, f"{len(urls)}개, 실패 {bad}")
    for name in ("results.js", "profile.js", "recommendations.js", "state.js", "ui.js"):
        record(f"static/js/{name} 200", client.get(f"/static/js/{name}").status_code == 200)
    record("static/css/charts.css, results.css 200", all(client.get(f"/static/css/{n}").status_code == 200 for n in ("charts.css", "results.css")))

    # 도움말 설명이 W1 SQL 의 실제 조건과 일치하는지 (시간 차이 구간, 공통 플레이 3개 기준, 가중치)
    sql = (PROJECT_ROOT / "sql" / "api" / "w1_match.sql").read_text(encoding="utf-8")
    limits = [int(n) for n in re.findall(r"<= (\d+) THEN", sql)]
    scores = [int(n) for n in re.findall(r"<= \d+ THEN (\d+)", sql)]
    record("SQL 시간 차이 구간 300/600/1200/3000분 -> 100/80/60/40점 (+그 이상 20점)", limits == [300, 600, 1200, 3000] and scores == [100, 80, 60, 40] and "ELSE 20" in sql)
    record(
        "도움말의 5/10/20/50시간 및 점수 구간",
        all(t in html for t in ("5시간 이하면 100점", "10시간 이하 80점", "20시간 이하 60점", "50시간 이하 40점", "그보다 크면 20점")),
    )
    record("SQL 공통 플레이 3개 미만 -> 0점 조건 (>= 3)", ">= 3" in sql and "3개 미만이면 0점" in html)

    # 상세 프로필(PAGE 04)은 실제 화면
    profile = client.get("/mates/62990992")
    page = profile.get_data(as_text=True)
    record("GET /mates/{id} 200 (실제 프로필 화면)", profile.status_code == 200 and "준비 중" not in page and 'data-user-id="62990992"' in page)
    for text in ["추천 결과로 돌아가기", "친구 추가", "함께할 게임 찾기", "나와의 유사도 분석", "나와 메이트의 활동량 비교", "선호 장르 TOP 5",
                 "선호 태그 TOP 20", "게임 라이브러리", "공통 보유", "플레이한 게임", "더 보기", "친구 추가는 시연용입니다",
                 "중복 집계될 수 있습니다", "실제 Steam 계정 전체 활동량을 비교한 값이 아닙니다"]:
        record(f"프로필 화면 텍스트 '{text[:22]}'", text in page)
    urls = set(re.findall(r'(?:href|src)="(/[^"#?]*)', page))
    bad = [u for u in urls if client.get(u).status_code != 200]
    record("프로필 화면 링크/정적 파일(Chart.js 포함) 모두 200", not bad and any("chart.umd.js" in u for u in urls), f"{len(urls)}개, 실패 {bad}")
    record("프로필 화면 Chart.js 가 모듈 스크립트보다 먼저 로드", page.index("chart.umd.js") < page.index("js/profile.js"))

    # 게임 추천(PAGE 05): 추천 기준 설명이 W4~W6 SQL 의 실제 조건과 일치하는지 확인
    response = client.get("/mates/62990992/recommendations")
    page = response.get_data(as_text=True)
    record("GET /mates/{id}/recommendations 200 (실제 추천 화면)", response.status_code == 200 and "준비 중" not in page and 'data-user-id="62990992"' in page)
    for text in ["함께 즐길 게임을 찾아보세요.", "두 사람의 게임 라이브러리와 취향을 기반으로 게임을 추천합니다.", "함께 보유한 게임", "서로 추천하는 게임", "새롭게 즐길 게임",
                 "공통 보유 게임 (game_id 기준)", "추천 결과로 돌아가기", "메이트 프로필 보기", "다른 메이트 선택하기", "Steam 상점",
                 "태그 적합도 50% + 보유자의 플레이 경험 50%", "각각 1개 이상 일치", "멀티플레이 전용 추천이 아니며", "싱글플레이 전용이라는 뜻이 아닙니다",
                 "실제 Steam 계정의 전체 보유 상태와 다를 수 있습니다", "실제 만족도나 함께 플레이할 가능성을 보장하지 않습니다"]:
        record(f"추천 화면 텍스트 '{text[:24]}'", text in page)
    record("추천 화면 현재 단계(03) 강조", 'aria-current="step"><span class="flow-steps__no">03' in page)
    record("추천 화면 탭 3개, 기본 선택은 W4", page.count('role="tab"') == 3 and 'id="tab-common" aria-controls="panel-common" aria-selected="true"' in page)
    urls = set(re.findall(r'(?:href|src)="(/[^"#?]*)', page))
    bad = [u for u in urls if client.get(u).status_code != 200]
    record("추천 화면 링크/정적 파일 모두 200", not bad, f"{len(urls)}개, 실패 {bad}")
    record("Steam 상점 링크(카드 3종)는 새 탭 + noopener noreferrer", page.count('reco-card__store" target="_blank" rel="noopener noreferrer"') == 3)

    w4 = (PROJECT_ROOT / "sql" / "api" / "w4_common.sql").read_text(encoding="utf-8")
    w5 = (PROJECT_ROOT / "sql" / "api" / "w5_one_owned.sql").read_text(encoding="utf-8")
    w6 = (PROJECT_ROOT / "sql" / "api" / "w6_new.sql").read_text(encoding="utf-8")
    record("W4 정렬 조건 == 설명 (멀티 우선 -> 합산 시간 -> game_id)",
           "ORDER BY multiplayer DESC,\n         (my_hours + mate_hours) DESC,\n         game_id ASC" in w4 and "협동·멀티플레이로 분류된 게임을 먼저" in page and "플레이 시간 합이 큰 순서" in page)
    record("W5 경험 점수 구간(0/30/60/100)과 태그당 5점 == 설명",
           all(s in w5 for s in (">= 600 THEN 100", ">= 300 THEN 60", "> 0 THEN 30", "ELSE 0", "matching_tags * 5"))
           and all(t in page for t in ("0분 초과 300분 미만 30점", "300분 이상 600분 미만 60점", "600분 이상 100점", "일치하는 태그 1개당 5점")))
    record("W6 조건(양쪽 1개 이상 일치, 태그당 5점, 합계*2.5) == 설명",
           "my_matching_tags > 0" in w6 and "mate_matching_tags > 0" in w6 and "* 5 AS my_score" in w6 and "* 2.5 AS total_score" in w6
           and "각각 1개 이상 일치" in page and "일치하는 태그 1개당 5점" in page)
    record("프로필은 02, 게임 추천은 03 단계 강조",
           'aria-current="step"><span class="flow-steps__no">02' in client.get("/mates/1").get_data(as_text=True)
           and 'aria-current="step"><span class="flow-steps__no">03' in page)
    record("잘못된 메이트 ID 경로는 404", client.get("/mates/abc").status_code == 404 and client.get("/mates/-1").status_code == 404
           and client.get("/mates/abc/recommendations").status_code == 404)
    record("프로필/추천 화면은 DB 접속 없이 렌더링", _no_db(lambda: client.get("/match/results").status_code == 200 and client.get("/mates/5").status_code == 200 and client.get("/mates/5/recommendations").status_code == 200))


def _no_db(fn):
    original = db.get_connection
    db.get_connection = lambda: (_ for _ in ()).throw(AssertionError("DB access"))
    try:
        return fn()
    finally:
        db.get_connection = original


def main() -> int:
    try:
        check_content_against_sources()
        check_pages()
        check_results_pages()
    except db.DatabaseError as exc:
        print(f"[오류] DB 연결/쿼리 실패: {exc}")
        return 1
    passed = sum(results)
    print(f"\n결과: {passed}/{len(results)} PASS")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
