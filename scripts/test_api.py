"""W1~W6 API 검증 스크립트 (읽기 전용).

1) sql/basics 원본 SQL 을 TiDB 에서 직접 실행한 결과와 API 결과를 비교하고
2) 예외/경계 상황을 검증하며 3) API 응답 시간을 측정한다.
실행(프로젝트 최상위): .\\.venv\\Scripts\\python.exe -m scripts.test_api
"""

import json
import statistics
import sys
import time
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from web import db  # noqa: E402
from web.app import app  # noqa: E402

BASICS = PROJECT_ROOT / "sql" / "basics"
MATE = 10599862
# W1/W4/W5/W6 원본 SQL 의 my_games 테스트 데이터
MY_GAMES = [(730, 39780), (8930, 33000), (214950, 11880), (200510, 7560), (48190, 4380), (347560, 0)]
PAYLOAD_GAMES = [{"game_id": g, "playtime_minutes": p} for g, p in MY_GAMES]
FEW_CANDIDATE_MATE = 15495423  # 보유 게임 1개 -> To Me 후보 5개 미만
NO_TAG_MATE = 103360  # 플레이 기록이 모두 0분 -> 선호 태그 없음
NO_GAME_USER = 25864738  # 보유 게임 없음
MISSING_ID = 999999999

client = app.test_client()
results = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))


def norm(value):
    if isinstance(value, Decimal):
        return round(float(value), 6)
    if isinstance(value, float):
        return round(value, 6)
    return value


def norm_rows(rows):
    return [{k: norm(v) for k, v in row.items()} for row in rows]


def run_original(filename: str) -> list:
    """원본 SQL 파일의 모든 SELECT 결과를 순서대로 반환한다(USE/SET 은 세션 설정만)."""
    lines = (BASICS / filename).read_text(encoding="utf-8").splitlines()
    text = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    outputs = []
    with db.get_cursor(dictionary=True) as cursor:
        for statement in (s.strip() for s in text.split(";")):
            if not statement:
                continue
            cursor.execute(statement)
            if cursor.with_rows:
                outputs.append(cursor.fetchall())
    return outputs


def call(method: str, url: str, **kwargs):
    start = time.perf_counter()
    response = client.open(url, method=method, **kwargs)
    return response, time.perf_counter() - start


def post(url: str, body):
    return call("POST", url, json=body)


def timed(label: str, fn, runs: int = 3) -> None:
    times = [fn()[1] for _ in range(runs)]
    print(f"  [TIME] {label}: " + ", ".join(f"{t:.2f}s" for t in times) + f" (median {statistics.median(times):.2f}s)")


def error_case(name, response, status, code):
    body = response.get_json(silent=True) or {}
    got = (response.status_code, body.get("error", {}).get("code"))
    record(name, got == (status, code), f"expected {(status, code)}, got {got}")


def compare_with_original():
    print("\n=== 1. 원본 SQL 결과 vs API 결과 ===")
    # W1
    expected = norm_rows(run_original("W1.sql")[0])
    response, _ = post("/api/match", {"nickname": "tester", "games": PAYLOAD_GAMES})
    actual = norm_rows(response.get_json()["matches"])
    record("W1 /api/match == W1.sql", response.status_code == 200 and actual == expected, f"{len(actual)} rows")
    timed("W1 /api/match", lambda: post("/api/match", {"nickname": "tester", "games": PAYLOAD_GAMES}))

    # W2
    summary, games, genres, tags = run_original("W2.sql")
    response, _ = call("GET", f"/api/users/{MATE}")
    body = response.get_json()
    ok = (
        response.status_code == 200
        and norm_rows(summary) == norm_rows([body["user"]])
        and norm_rows(games) == norm_rows(body["games"])
        and norm_rows(genres) == norm_rows(body["top_genres"])
        and norm_rows(tags) == norm_rows(body["top_tags"])
    )
    record("W2 /api/users/{id} == W2.sql", ok, f"games={len(games)}, genres={len(genres)}, tags={len(tags)}")
    timed("W2 /api/users/{id}", lambda: call("GET", f"/api/users/{MATE}"))

    # W3
    expected = norm_rows(run_original("W3.sql")[0])
    response, _ = call("GET", "/api/games/search", query_string={"q": "Terraria"})
    actual = norm_rows(response.get_json()["games"])
    record("W3 /api/games/search?q=Terraria == W3.sql", response.status_code == 200 and actual == expected, f"{len(actual)} rows")
    timed("W3 /api/games/search", lambda: call("GET", "/api/games/search", query_string={"q": "Terraria"}))

    mate_body = {"games": PAYLOAD_GAMES, "mate_user_id": MATE}
    # W4
    expected = norm_rows(run_original("W4.sql")[0])
    response, _ = post("/api/recommend/common", mate_body)
    actual = norm_rows(response.get_json()["games"])
    record("W4 /api/recommend/common == W4.sql", response.status_code == 200 and actual == expected, f"{len(actual)} rows")
    timed("W4 /api/recommend/common", lambda: post("/api/recommend/common", mate_body))

    # W5
    rows = norm_rows(run_original("W5.sql")[0])
    expected = {
        "to_me": [{k: v for k, v in r.items() if k != "direction"} for r in rows if r["direction"] == "To Me"],
        "to_mate": [{k: v for k, v in r.items() if k != "direction"} for r in rows if r["direction"] == "To Mate"],
    }
    response, _ = post("/api/recommend/one-owned", mate_body)
    body = response.get_json()
    actual = {"to_me": norm_rows(body["to_me"]), "to_mate": norm_rows(body["to_mate"])}
    record(
        "W5 /api/recommend/one-owned == W5.sql",
        response.status_code == 200 and actual == expected,
        f"to_me={len(actual['to_me'])}, to_mate={len(actual['to_mate'])}",
    )
    timed("W5 /api/recommend/one-owned", lambda: post("/api/recommend/one-owned", mate_body))

    # W6
    expected = norm_rows(run_original("W6.sql")[0])
    response, _ = post("/api/recommend/new", mate_body)
    actual = norm_rows(response.get_json()["games"])
    record("W6 /api/recommend/new == W6.sql", response.status_code == 200 and actual == expected, f"{len(actual)} rows")
    timed("W6 /api/recommend/new", lambda: post("/api/recommend/new", mate_body))


def search_cases():
    print("\n=== 2. 게임 검색 ===")
    response, _ = call("GET", "/api/games/search", query_string={"q": "zzzqqqxxx_no_such_game"})
    body = response.get_json()
    record("검색 결과 없음 -> 빈 배열", response.status_code == 200 and body["games"] == [] and not body["has_more"])

    for params in ({}, {"q": ""}, {"q": "   "}):
        response, _ = call("GET", "/api/games/search", query_string=params)
        error_case(f"빈 검색어 {params}", response, 400, "empty_query")

    for params in ({"q": "a", "page": "0"}, {"q": "a", "limit": "999"}, {"q": "a", "page": "x"}):
        response, _ = call("GET", "/api/games/search", query_string=params)
        error_case(f"잘못된 페이지 파라미터 {params}", response, 400, "invalid_pagination")

    # 페이지네이션: 20개씩 5페이지 == 50개씩 2페이지 (중복/누락 없음)
    def ids(limit, pages):
        out = []
        for page in range(1, pages + 1):
            r, _ = call("GET", "/api/games/search", query_string={"q": "Civilization", "limit": limit, "page": page})
            out += [g["game_id"] for g in r.get_json()["games"]]
        return out

    small, large = ids(20, 5), ids(50, 2)
    record(
        "페이지네이션 일관성 (limit 20 x5 == limit 50 x2)",
        small == large and len(set(small)) == len(small),
        f"{len(small)} ids, 중복 {len(small) - len(set(small))}",
    )

    # 20개 초과 검색 결과에서 기본 20개 + has_more
    response, _ = call("GET", "/api/games/search", query_string={"q": "Civilization"})
    body = response.get_json()
    record("기본 limit 20 및 has_more", body["limit"] == 20 and body["count"] == 20 and body["has_more"])

    # LIKE 와일드카드는 문자 그대로 검색
    response, _ = call("GET", "/api/games/search", query_string={"q": "%"})
    names = [g["game_name"] for g in response.get_json()["games"]]
    # DB 콜레이션(ai_ci)상 전각 '％' 도 '%' 와 동일하게 취급된다
    record("'%' 는 와일드카드가 아닌 문자로 검색", response.status_code == 200 and all(("%" in n or "％" in n) for n in names), f"{len(names)} rows")

    # 이미지 NULL 처리
    response, _ = call("GET", "/api/games/search", query_string={"q": "Terraria"})
    record("검색 응답 JSON 정상(이미지 null 허용)", response.status_code == 200 and all("header_image" in g for g in response.get_json()["games"]))


def search_normalization_cases():
    print("\n=== 2-1. 특수문자 무시 검색 ===")

    def search(q, limit=50):
        response, elapsed = call("GET", "/api/games/search", query_string={"q": q, "limit": limit})
        return response.get_json()["games"], elapsed

    # (검색어, 결과에 반드시 포함되어야 하는 게임명)
    targets = [
        ("Civilization V", "Sid Meier's Civilization® V"),
        ("Assassins Creed", "Assassin's Creed 2"),
        ("Sid Meiers", "Sid Meier's Civilization VII"),
        ("Half Life", "Half-Life"),
        ("Terraria", "Terraria"),
        ("Portal 2", "Portal 2"),
        ("Dark Souls", None),
    ]
    for keyword, must_have in targets:
        games, elapsed = search(keyword)
        names = [g["game_name"] for g in games]
        ok = bool(names) and (must_have is None or must_have in names)
        record(f"검색 '{keyword}'", ok, f"{len(names)}건 {elapsed:.2f}s, 상위: {names[:3]}")

    # Half Life / Half-Life / HALF  LIFE 는 동일한 결과
    ids = [[g["game_id"] for g in search(q)[0]] for q in ("Half Life", "Half-Life", "half  life")]
    record("'Half Life' == 'Half-Life' == 'half  life'", ids[0] == ids[1] == ids[2] and len(ids[0]) > 0, f"{len(ids[0])}건")

    # 정확 일치 > 접두어 일치 > 부분 일치 우선순위 유지
    games, _ = search("Terraria")
    record("정확 일치 우선", games[0]["game_name"] == "Terraria")
    games, _ = search("Assassins Creed")
    names = [g["game_name"] for g in games]
    prefix = [n for n in names if n.lower().replace("'", "").startswith("assassins creed")]
    record("접두어 일치가 부분 일치보다 먼저", names[: len(prefix)] == prefix and len(prefix) > 0, f"접두어 {len(prefix)}건")

    # 특수문자만 있는 검색어는 거부, '_' 는 일반 문자로 유지
    response, _ = call("GET", "/api/games/search", query_string={"q": "®™!"})
    error_case("특수문자만 있는 검색어", response, 400, "empty_query")
    games, _ = search("_")
    record("'_' 는 일반 문자 검색", len(games) > 0 and all("_" in g["game_name"] for g in games), f"{len(games)}건")

    # 정규화 검색에서도 동일 게임명 중복 제거 + 페이지 간 중복/누락 없음
    names = [g["game_name"] for g in search("Civilization")[0]]
    record("동일 게임명 중복 제거", len(names) == len(set(names)))


def match_cases():
    print("\n=== 3. 입력 검증 (W1, 공통) ===")
    valid = {"nickname": "tester", "games": PAYLOAD_GAMES}
    three = PAYLOAD_GAMES[:3]
    cases = [
        ("보유 게임 2개", {**valid, "games": PAYLOAD_GAMES[:2]}, 400, "too_few_games"),
        ("games 빈 배열", {**valid, "games": []}, 400, "invalid_games"),
        ("games 누락", {"nickname": "tester"}, 400, "invalid_games"),
        ("빈 입력값({})", {}, 400, "invalid_nickname"),
        ("nickname 공백", {**valid, "nickname": "  "}, 400, "invalid_nickname"),
        ("nickname 누락", {"games": PAYLOAD_GAMES}, 400, "invalid_nickname"),
        ("중복 game_id", {**valid, "games": three + [three[0]]}, 400, "duplicate_game_id"),
        ("음수 플레이 시간", {**valid, "games": [{"game_id": 730, "playtime_minutes": -1}] + PAYLOAD_GAMES[1:4]}, 400, "invalid_playtime"),
        ("소수 플레이 시간", {**valid, "games": [{"game_id": 730, "playtime_minutes": 1.5}] + PAYLOAD_GAMES[1:4]}, 400, "invalid_playtime"),
        ("문자열 game_id", {**valid, "games": [{"game_id": "730 OR 1=1", "playtime_minutes": 1}] + PAYLOAD_GAMES[1:4]}, 400, "invalid_game_id"),
        ("bool game_id", {**valid, "games": [{"game_id": True, "playtime_minutes": 1}] + PAYLOAD_GAMES[1:4]}, 400, "invalid_game_id"),
        ("존재하지 않는 game_id", {**valid, "games": [{"game_id": MISSING_ID, "playtime_minutes": 1}] + PAYLOAD_GAMES[1:4]}, 400, "unknown_game_id"),
    ]
    for name, body, status, code in cases:
        response, _ = post("/api/match", body)
        error_case(f"/api/match {name}", response, status, code)

    response = client.post("/api/match", data="not json", content_type="application/json")
    error_case("/api/match JSON 아님", response, 400, "invalid_json")
    response, _ = post("/api/match", [1, 2, 3])
    error_case("/api/match JSON 배열", response, 400, "invalid_json")

    # playtime 누락 -> 0분 처리 (명시적 0 과 동일한 결과)
    omitted = [{"game_id": g} for g, _ in MY_GAMES[:3]]
    zeros = [{"game_id": g, "playtime_minutes": 0} for g, _ in MY_GAMES[:3]]
    r1, _ = post("/api/match", {"nickname": "t", "games": omitted})
    r2, _ = post("/api/match", {"nickname": "t", "games": zeros})
    record("playtime 누락 == 0분", r1.status_code == 200 and r1.get_json() == r2.get_json())

    # 인젝션 형태의 닉네임도 그대로 에코될 뿐 SQL 에 쓰이지 않는다
    response, _ = post("/api/match", {"nickname": "'; DROP TABLE user;--", "games": PAYLOAD_GAMES})
    record("SQL 인젝션 형태 닉네임 안전 처리", response.status_code == 200 and response.get_json()["count"] > 0)


def profile_cases():
    print("\n=== 4. 사용자 프로필 (W2) ===")
    response, _ = call("GET", f"/api/users/{MISSING_ID}")
    error_case("존재하지 않는 사용자", response, 404, "user_not_found")
    for value in ("abc", "0", "-5", "1.5"):
        response, _ = call("GET", f"/api/users/{value}")
        error_case(f"잘못된 user_id '{value}'", response, 400, "invalid_user_id")
    response, _ = call("GET", f"/api/users/{NO_GAME_USER}")
    body = response.get_json()
    record(
        "게임이 없는 사용자 -> 0/빈 배열",
        response.status_code == 200 and body["games"] == [] and body["top_tags"] == [] and body["user"]["owned_games"] == 0,
        str(body.get("user")),
    )


def recommend_cases():
    print("\n=== 5. 추천 API 예외/경계 (W4~W6) ===")
    for url in ("/api/recommend/common", "/api/recommend/one-owned", "/api/recommend/new"):
        response, _ = post(url, {"games": PAYLOAD_GAMES, "mate_user_id": MISSING_ID})
        error_case(f"{url} 존재하지 않는 mate", response, 404, "user_not_found")
        response, _ = post(url, {"games": PAYLOAD_GAMES})
        error_case(f"{url} mate_user_id 누락", response, 400, "invalid_user_id")
        response, _ = post(url, {"games": PAYLOAD_GAMES, "mate_user_id": -1})
        error_case(f"{url} 음수 mate_user_id", response, 400, "invalid_user_id")
        response, _ = post(url, {"games": PAYLOAD_GAMES[:2], "mate_user_id": MATE})
        error_case(f"{url} 보유 게임 2개", response, 400, "too_few_games")
        response, _ = post(url, {"games": PAYLOAD_GAMES + [PAYLOAD_GAMES[0]], "mate_user_id": MATE})
        error_case(f"{url} 중복 game_id", response, 400, "duplicate_game_id")
        response, _ = post(url, {"games": PAYLOAD_GAMES[:3] + [{"game_id": MISSING_ID}], "mate_user_id": MATE})
        error_case(f"{url} 존재하지 않는 game_id", response, 400, "unknown_game_id")
        response, _ = post(url, {})
        error_case(f"{url} 빈 입력값", response, 400, "invalid_games")

    # 후보가 5개 미만 / 없음
    response, _ = post("/api/recommend/one-owned", {"games": PAYLOAD_GAMES, "mate_user_id": FEW_CANDIDATE_MATE})
    body = response.get_json()
    record(
        "W5 후보 5개 미만 -> 존재하는 후보만 반환",
        response.status_code == 200 and len(body["to_me"]) < 5 and len(body["to_mate"]) <= 5,
        f"to_me={len(body['to_me'])}, to_mate={len(body['to_mate'])}",
    )
    response, _ = post("/api/recommend/new", {"games": PAYLOAD_GAMES, "mate_user_id": NO_TAG_MATE})
    body = response.get_json()
    record("W6 후보 없음 -> 빈 배열", response.status_code == 200 and body["games"] == [] and body["count"] == 0)
    response, _ = post("/api/recommend/common", {"games": PAYLOAD_GAMES, "mate_user_id": NO_GAME_USER})
    body = response.get_json()
    record("W4 공통 게임 없음 -> 빈 배열", response.status_code == 200 and body["games"] == [])


def misc_cases():
    print("\n=== 6. 기타 ===")
    response, _ = call("GET", "/api/nope")
    error_case("없는 API 경로 -> JSON 404", response, 404, "not_found")
    response, _ = call("GET", "/api/match")
    error_case("허용되지 않는 메서드 -> JSON 405", response, 405, "method_not_allowed")
    response, _ = call("GET", "/api/health")
    body = response.get_json()
    record("/api/health 유지", response.status_code == 200 and body["database"]["connected"], json.dumps(body, ensure_ascii=False))
    response, _ = call("GET", "/")
    record("GET / 유지", response.status_code == 200)


def main() -> int:
    try:
        compare_with_original()
        search_cases()
        search_normalization_cases()
        match_cases()
        profile_cases()
        recommend_cases()
        misc_cases()
    except db.DatabaseError as exc:
        print(f"[오류] DB 연결/쿼리 실패: {exc}")
        return 1
    passed = sum(results)
    print(f"\n결과: {passed}/{len(results)} PASS")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
