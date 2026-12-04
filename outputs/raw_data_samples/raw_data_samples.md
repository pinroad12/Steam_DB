# 원본 데이터 샘플 (RAW, 전처리 전)

> 모든 값은 `data/raw` 원본 파일의 값을 수정 없이 그대로 추출했다. 전처리 결과(`data/processed`)가 아니다.

## 최신 게임 원본 — data/raw/games.json (Kaggle: fronkongames/steam-games-dataset)

| AppID(JSON 키) | name | release_date | price | genres | average_playtime_forever |
|---|---|---|---|---|---|
| 496350 | Supipara - Chapter 1 Spring Has Come! | Jul 29, 2016 | 5.24 | ["Adventure"] | 8 |
| 1034400 | Mystery Solitaire The Black Raven | May 6, 2019 | 4.99 | ["Casual"] | 0 |
| 3292190 | 버튜버 파라노이아 - Vtuber Paranoia | Oct 31, 2024 | 8.99 | ["Casual", "Indie", "Simulation"] | 0 |
| 3631080 | Maze Quest VR | Apr 24, 2025 | 4.99 | ["Action", "Early Access"] | 0 |
| 1654170 | Agony VR | Apr 5, 2023 | 13.99 | ["Action", "Adventure"] | 0 |
| 1934300 | Armored Brigade II | Apr 8, 2025 | 35.99 | ["Simulation", "Strategy"] | 675 |
| 700340 | Galacatraz: Eject Equip Escape | Feb 1, 2018 | 0.99 | ["Action", "Indie"] | 0 |
| 1157670 | Hepta Beats | May 7, 2021 | 0.99 | ["Casual", "Indie"] | 0 |

## 과거 게임 원본 — data/raw/historical/steam.csv (Kaggle: nikdavis/steam-store-games)

| appid | name | release_date | genres | average_playtime | price |
|---|---|---|---|---|---|
| 10 | Counter-Strike | 2000-11-01 | Action | 17612 | 7.19 |
| 20 | Team Fortress Classic | 1999-04-01 | Action | 277 | 3.99 |
| 30 | Day of Defeat | 2003-05-01 | Action | 187 | 3.99 |
| 40 | Deathmatch Classic | 2001-06-01 | Action | 258 | 3.99 |
| 50 | Half-Life: Opposing Force | 1999-11-01 | Action | 624 | 3.99 |
| 60 | Ricochet | 2000-11-01 | Action | 175 | 3.99 |
| 70 | Half-Life | 1998-11-08 | Action | 1300 | 7.19 |
| 80 | Counter-Strike: Condition Zero | 2004-03-01 | Action | 427 | 7.19 |

## 사용자 행동 원본 — data/raw/steam-200k.csv (Kaggle: tamber/steam-video-games, 헤더 없음)

| user_id | title | behavior | value |
|---|---|---|---|
| 151603712 | The Elder Scrolls V Skyrim | purchase | 1.0 |
| 151603712 | The Elder Scrolls V Skyrim | play | 273.0 |
| 151603712 | Fallout 4 | purchase | 1.0 |
| 151603712 | Fallout 4 | play | 87.0 |
| 151603712 | Spore | purchase | 1.0 |
| 151603712 | Spore | play | 14.9 |
| 151603712 | Fallout New Vegas | purchase | 1.0 |
| 151603712 | Fallout New Vegas | play | 12.1 |
