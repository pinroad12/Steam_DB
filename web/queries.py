"""sql/api/ 의 SQL 파일 로더와 동적 my_games CTE 생성기."""

from functools import lru_cache
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = PROJECT_ROOT / "sql" / "api"
MY_GAMES_MARKER = "{{MY_GAMES}}"
SECTION_PREFIX = "-- @@"
NORM_NAME_MARKER = "{{NORM_NAME}}"
# 검색 정규화에서 제거하는 문자. 하이픈/대시와 공백도 제거하여 'Half Life' 와 'Half-Life' 를 호환시킨다.
# '%' 와 '_' 는 제거하지 않는다(일반 문자로 검색).
IGNORED_SEARCH_CHARS = "®™©'’‘`\":;.,!? -–—"


def normalize_keyword(keyword: str) -> str:
    return keyword.translate({ord(char): None for char in IGNORED_SEARCH_CHARS})


def _norm_name_expression() -> str:
    """game_name 에서 IGNORED_SEARCH_CHARS 를 제거하는 중첩 REPLACE 식 (normalize_keyword 와 동일 규칙)."""
    expression = "game_name"
    for char in IGNORED_SEARCH_CHARS:
        literal = "''" if char == "'" else char
        expression = f"REPLACE({expression}, '{literal}', '')"
    return expression


@lru_cache(maxsize=None)
def load_search_sql() -> str:
    return load("w3_search.sql").replace(NORM_NAME_MARKER, _norm_name_expression())


def _strip_comments(text: str) -> str:
    # 주석 안의 %s 가 파라미터로 오인되지 않도록 '--' 주석 줄을 제거한다.
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("--")]
    return "\n".join(lines).strip()


@lru_cache(maxsize=None)
def load(name: str) -> str:
    return _strip_comments((SQL_DIR / name).read_text(encoding="utf-8"))


@lru_cache(maxsize=None)
def load_sections(name: str) -> dict:
    """'-- @@ 이름' 으로 구분된 SQL 파일을 {이름: SQL} 로 반환한다."""
    sections, current, buffer = {}, None, []
    for line in (SQL_DIR / name).read_text(encoding="utf-8").splitlines():
        if line.startswith(SECTION_PREFIX):
            if current:
                sections[current] = _strip_comments("\n".join(buffer))
            current, buffer = line[len(SECTION_PREFIX):].strip(), []
        elif current:
            buffer.append(line)
    if current:
        sections[current] = _strip_comments("\n".join(buffer))
    return sections


def build_my_games(games: list) -> tuple:
    """검증된 [(game_id, playtime_minutes)] 로 my_games CTE 본문과 바인딩 파라미터를 만든다.

    SQL 에는 개수만큼의 %s 자리표시자만 들어가며 값은 모두 파라미터로 바인딩된다.
    """
    first = "SELECT %s AS game_id, %s AS playtime_minutes"
    rest = "UNION ALL SELECT %s, %s"
    sql = "\n    ".join([first] + [rest] * (len(games) - 1))
    params = tuple(value for game in games for value in game)
    return sql, params


def render_with_my_games(name: str, games: list) -> tuple:
    """my_games 가 필요한 SQL 을 완성하고 (sql, my_games 파라미터)를 반환한다."""
    cte, params = build_my_games(games)
    return load(name).replace(MY_GAMES_MARKER, cte), params
