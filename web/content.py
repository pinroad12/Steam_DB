"""페이지에 표시하는 고정 콘텐츠. 값은 scripts/test_frontend.py 가 DB 및 sql/basics 와 대조해 검증한다."""

GITHUB_URL = "https://github.com/pinroad12/Steam_DB"

# 검증된 고정 데이터셋 수치 (방문마다 COUNT 쿼리를 실행하지 않는다)
DATASET_STATS = [
    {"key": "games", "label": "등록 게임", "value": 150676, "unit": "개"},
    {"key": "users", "label": "데이터셋 이용자", "value": 12393, "unit": "명"},
    {"key": "records", "label": "보유 게임 기록", "value": 94179, "unit": "건"},
]

# DB game.game_id / game_name / header_image 와 일치하는 대표 게임 (이미지 URL 은 DB 값 그대로)
_IMAGE_BASE = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps"
HERO_GAMES = [
    {"game_id": 214950, "game_name": "Total War: ROME II - Emperor Edition", "header_image": f"{_IMAGE_BASE}/214950/header.jpg?t=1763646540"},
    {"game_id": 730, "game_name": "Counter-Strike 2", "header_image": f"{_IMAGE_BASE}/730/header.jpg?t=1749053861"},
    {"game_id": 8930, "game_name": "Sid Meier's Civilization® V", "header_image": f"{_IMAGE_BASE}/8930/header.jpg?t=1724341158"},
    {"game_id": 105600, "game_name": "Terraria", "header_image": f"{_IMAGE_BASE}/105600/header.jpg?t=1731252354"},
    {"game_id": 620, "game_name": "Portal 2", "header_image": f"{_IMAGE_BASE}/620/header.jpg?t=1745363004"},
]

# sql/basics/W1.sql 및 scripts/test_api.py 의 my_games 검증 데이터 (체험하기)
DEMO_NICKNAME = "체험 이용자"
DEMO_GAMES = [
    {"game_id": 730, "game_name": "Counter-Strike 2", "header_image": f"{_IMAGE_BASE}/730/header.jpg?t=1749053861", "playtime_minutes": 39780},
    {"game_id": 8930, "game_name": "Sid Meier's Civilization® V", "header_image": f"{_IMAGE_BASE}/8930/header.jpg?t=1724341158", "playtime_minutes": 33000},
    {"game_id": 214950, "game_name": "Total War: ROME II - Emperor Edition", "header_image": f"{_IMAGE_BASE}/214950/header.jpg?t=1763646540", "playtime_minutes": 11880},
    {"game_id": 200510, "game_name": "XCOM: Enemy Unknown", "header_image": f"{_IMAGE_BASE}/200510/header.jpg?t=1587584126", "playtime_minutes": 7560},
    {"game_id": 48190, "game_name": "Assassin’s Creed® Brotherhood", "header_image": f"{_IMAGE_BASE}/48190/header.jpg?t=1681861086", "playtime_minutes": 4380},
    {"game_id": 347560, "game_name": "Terra Incognita Chapter One: The Descendant", "header_image": f"{_IMAGE_BASE}/347560/header.jpg?t=1672941724", "playtime_minutes": 0},
]

# W1 매칭 가중치 (sql/api/w1_match.sql 의 0.4 / 0.3 / 0.3 과 동일, 표시 전용)
ALGORITHM_WEIGHTS = [
    {"key": "ownership", "label": "보유 게임 유사도", "percent": 40,
     "description": "입력한 게임 중 상대도 보유한 게임의 비율입니다."},
    {"key": "playtime", "label": "플레이 시간 유사도", "percent": 30,
     "description": "함께 플레이한 게임에서 플레이 시간이 비슷할수록 높은 점수를 받습니다."},
    {"key": "genre", "label": "장르 유사도", "percent": 30,
     "description": "내가 플레이한 게임의 장르를 상대도 얼마나 플레이했는지 비교합니다."},
]
