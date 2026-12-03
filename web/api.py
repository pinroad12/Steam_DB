"""SteamMate 백엔드 API (W1~W6). 모든 응답은 JSON 이며 DB 는 조회만 수행한다."""

import logging
from datetime import date, datetime
from decimal import Decimal

from flask import Blueprint, jsonify, request
from flask.json.provider import DefaultJSONProvider
from werkzeug.exceptions import HTTPException

from . import db, queries, validation
from .validation import ApiError

logger = logging.getLogger(__name__)
bp = Blueprint("api", __name__, url_prefix="/api")


class JSONProvider(DefaultJSONProvider):
    """Decimal 을 숫자로, 날짜를 ISO 문자열로 직렬화한다."""

    sort_keys = False
    ensure_ascii = False

    @staticmethod
    def default(value):
        if isinstance(value, Decimal):
            return int(value) if value.as_tuple().exponent >= 0 else float(value)
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _body() -> dict:
    return validation.require_object(request.get_json(silent=True))


def _run_with_mate(sql_name: str):
    """W4~W6 공통: 입력 검증 후 {my_games, mate_user_id} 로 SQL 을 실행하고 (mate_user_id, rows) 반환."""
    payload = _body()
    games = validation.parse_games(payload)
    mate_user_id = validation.parse_user_id(payload.get("mate_user_id"))
    sql, my_games_params = queries.render_with_my_games(sql_name, games)

    with db.get_cursor(dictionary=True) as cursor:
        validation.ensure_games_exist(cursor, games)
        validation.ensure_user_exists(cursor, mate_user_id)
        cursor.execute(sql, my_games_params + (mate_user_id,))
        return mate_user_id, cursor.fetchall()


@bp.post("/match")
def match():
    """W1: 신규 이용자 메이트 매칭."""
    payload = _body()
    nickname = validation.parse_nickname(payload, required=True)
    games = validation.parse_games(payload)
    sql, params = queries.render_with_my_games("w1_match.sql", games)

    with db.get_cursor(dictionary=True) as cursor:
        validation.ensure_games_exist(cursor, games)
        cursor.execute(sql, params)
        matches = cursor.fetchall()
    return jsonify({"nickname": nickname, "count": len(matches), "matches": matches})


@bp.get("/users/<user_id>")
def user_profile(user_id):
    """W2: 메이트 상세 프로필."""
    uid = validation.parse_user_id(user_id, "user_id")
    sections = queries.load_sections("w2_profile.sql")

    with db.get_cursor(dictionary=True) as cursor:
        results = {}
        for name in ("summary", "games", "genres", "tags"):
            cursor.execute(sections[name], (uid,))
            results[name] = cursor.fetchall()

    if not results["summary"]:
        raise ApiError(404, "user_not_found", "존재하지 않는 사용자입니다.")
    return jsonify(
        {
            "user": results["summary"][0],
            "games": results["games"],
            "top_genres": results["genres"],
            "top_tags": results["tags"],
        }
    )


@bp.get("/games/search")
def search_games():
    """W3: 게임 검색 (페이지네이션)."""
    keyword, page, limit = validation.parse_search_args(request.args)
    normalized = queries.normalize_keyword(keyword)
    if not normalized:
        raise validation.bad_request("empty_query", "검색할 수 있는 문자가 포함된 검색어를 입력해야 합니다.")
    escaped = validation.escape_like(normalized)
    params = (normalized, escaped, escaped, limit + 1, (page - 1) * limit)

    with db.get_cursor(dictionary=True) as cursor:
        cursor.execute(queries.load_search_sql(), params)
        rows = cursor.fetchall()

    games = rows[:limit]
    return jsonify(
        {
            "query": keyword,
            "page": page,
            "limit": limit,
            "count": len(games),
            "has_more": len(rows) > limit,
            "games": games,
        }
    )


@bp.post("/recommend/common")
def recommend_common():
    """W4: 공통 보유 게임 추천 (전체 결과 반환)."""
    mate_user_id, rows = _run_with_mate("w4_common.sql")
    return jsonify({"mate_user_id": mate_user_id, "count": len(rows), "games": rows})


@bp.post("/recommend/one-owned")
def recommend_one_owned():
    """W5: 한 명만 보유한 게임 양방향 추천."""
    mate_user_id, rows = _run_with_mate("w5_one_owned.sql")
    result = {"to_me": [], "to_mate": []}
    for row in rows:
        key = "to_me" if row.pop("direction") == "To Me" else "to_mate"
        result[key].append(row)
    return jsonify({"mate_user_id": mate_user_id, **result})


@bp.post("/recommend/new")
def recommend_new():
    """W6: 두 이용자 모두 미보유한 게임 추천."""
    mate_user_id, rows = _run_with_mate("w6_new.sql")
    return jsonify({"mate_user_id": mate_user_id, "count": len(rows), "games": rows})


def _error_response(status: int, code: str, message: str, details=None):
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return jsonify({"error": error}), status


def init_app(app) -> None:
    app.json = JSONProvider(app)
    app.register_blueprint(bp)

    @app.errorhandler(ApiError)
    def handle_api_error(exc):
        return _error_response(exc.status, exc.code, exc.message, exc.details)

    @app.errorhandler(db.DatabaseError)
    def handle_database_error(exc):
        # DatabaseError 메시지는 접속 정보를 포함하지 않지만 세부 내용은 응답에 쓰지 않는다.
        return _error_response(503, "database_error", "데이터베이스 요청을 처리하지 못했습니다.")

    @app.errorhandler(HTTPException)
    def handle_http_error(exc):
        if not request.path.startswith("/api/"):
            return exc
        return _error_response(exc.code, exc.name.lower().replace(" ", "_"), exc.description)

    @app.errorhandler(Exception)
    def handle_unexpected_error(exc):
        # 예외 메시지에 민감 정보가 있을 수 있어 타입만 기록한다.
        logger.error("Unhandled error: %s", type(exc).__name__)
        return _error_response(500, "internal_error", "서버 내부 오류가 발생했습니다.")
