"""API 요청 입력 검증."""

MAX_UINT = 4294967295  # DB 의 INT UNSIGNED 상한
MIN_GAMES = 3
MAX_GAMES = 1000
MAX_NICKNAME_LENGTH = 100  # user.nickname VARCHAR(100)
MAX_KEYWORD_LENGTH = 100
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50
MAX_PAGE = 100000


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def bad_request(code: str, message: str, details=None) -> ApiError:
    return ApiError(400, code, message, details)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def require_object(payload) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("invalid_json", "요청 본문은 JSON 객체여야 합니다.")
    return payload


def parse_user_id(value, field: str = "mate_user_id") -> int:
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if not _is_int(value) or not 1 <= value <= MAX_UINT:
        raise bad_request("invalid_user_id", f"{field}는 1 이상의 정수여야 합니다.")
    return value


def parse_nickname(payload: dict, required: bool) -> str | None:
    nickname = payload.get("nickname")
    if nickname is None:
        if required:
            raise bad_request("invalid_nickname", "nickname은 필수입니다.")
        return None
    if not isinstance(nickname, str) or not nickname.strip():
        raise bad_request("invalid_nickname", "nickname은 비어 있지 않은 문자열이어야 합니다.")
    nickname = nickname.strip()
    if len(nickname) > MAX_NICKNAME_LENGTH:
        raise bad_request("invalid_nickname", f"nickname은 {MAX_NICKNAME_LENGTH}자 이하여야 합니다.")
    return nickname


def parse_games(payload: dict) -> list:
    """games 를 검증하여 [(game_id, playtime_minutes)] 로 반환한다. playtime 누락/null 은 0분."""
    games = payload.get("games")
    if not isinstance(games, list) or not games:
        raise bad_request("invalid_games", "games는 비어 있지 않은 배열이어야 합니다.")
    if len(games) > MAX_GAMES:
        raise bad_request("invalid_games", f"games는 최대 {MAX_GAMES}개까지 입력할 수 있습니다.")

    parsed, seen, duplicates = [], set(), []
    for index, item in enumerate(games):
        if not isinstance(item, dict):
            raise bad_request("invalid_games", f"games[{index}]는 객체여야 합니다.")

        game_id = item.get("game_id")
        if not _is_int(game_id) or not 1 <= game_id <= MAX_UINT:
            raise bad_request("invalid_game_id", f"games[{index}].game_id는 1 이상의 정수여야 합니다.")

        playtime = item.get("playtime_minutes")
        if playtime is None:
            playtime = 0
        if not _is_int(playtime) or not 0 <= playtime <= MAX_UINT:
            raise bad_request(
                "invalid_playtime", f"games[{index}].playtime_minutes는 0 이상의 정수여야 합니다."
            )

        if game_id in seen:
            duplicates.append(game_id)
        seen.add(game_id)
        parsed.append((game_id, playtime))

    if duplicates:
        raise bad_request(
            "duplicate_game_id", "중복된 game_id가 있습니다.", {"game_ids": sorted(set(duplicates))}
        )
    if len(parsed) < MIN_GAMES:
        raise bad_request("too_few_games", f"보유 게임은 최소 {MIN_GAMES}개 이상 입력해야 합니다.")
    return parsed


def ensure_games_exist(cursor, games: list) -> None:
    ids = [game_id for game_id, _ in games]
    cursor.execute(
        f"SELECT game_id FROM game WHERE game_id IN ({', '.join(['%s'] * len(ids))})", tuple(ids)
    )
    found = {row["game_id"] for row in cursor.fetchall()}
    missing = [game_id for game_id in ids if game_id not in found]
    if missing:
        raise bad_request("unknown_game_id", "존재하지 않는 game_id가 있습니다.", {"game_ids": missing})


def ensure_user_exists(cursor, user_id: int) -> None:
    cursor.execute("SELECT 1 FROM `user` WHERE user_id = %s", (user_id,))
    if cursor.fetchone() is None:
        raise ApiError(404, "user_not_found", "존재하지 않는 사용자입니다.")


def parse_search_args(args) -> tuple:
    """(keyword, page, limit) 를 반환한다."""
    keyword = (args.get("q") or "").strip()
    if not keyword:
        raise bad_request("empty_query", "검색어(q)를 입력해야 합니다.")
    if len(keyword) > MAX_KEYWORD_LENGTH:
        raise bad_request("invalid_query", f"검색어는 {MAX_KEYWORD_LENGTH}자 이하여야 합니다.")

    def int_arg(name: str, default: int, low: int, high: int) -> int:
        raw = args.get(name)
        if raw is None or raw == "":
            return default
        if not (raw.isascii() and raw.isdigit()) or not low <= int(raw) <= high:
            raise bad_request("invalid_pagination", f"{name}는 {low}~{high} 사이의 정수여야 합니다.")
        return int(raw)

    page = int_arg("page", 1, 1, MAX_PAGE)
    limit = int_arg("limit", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    return keyword, page, limit


def escape_like(keyword: str) -> str:
    return keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
