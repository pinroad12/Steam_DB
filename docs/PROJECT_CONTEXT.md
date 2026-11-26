# SteamMate — 프로젝트 인수인계

기준: 2026-11-27. 데이터 구축 완료, SQL 분석 시작 전. 새 채팅에서는 이 문서를 기준으로 진행한다.

## 1. 목표와 작업 원칙
Steam 게임 보유 목록, 플레이 시간, 선호 장르를 이용해 게임 자체가 아니라 취향이 비슷한 **다른 사용자**를 추천하는 서비스. 대상은 함께 플레이하거나 취향이 비슷한 사람을 찾는 Steam 이용자. 목표는 유사 사용자 TOP 5와 추천 근거 제시. 회원가입, Steam 계정 연동, 추천 평가 기록은 확장 기능이며 현재 데이터 분석 및 정적 웹 구현이 우선이다.
- A안: MySQL SQL 분석 → 결과 CSV/JSON → 정적 대시보드/GitHub Pages. B안: 시간 여유 시 실제 로그인/API/평가 저장을 위한 백엔드.
- FR001 사용자 선택, FR002 게임 정보, FR003 취향 분석, FR004 유사 사용자 탐색, FR005 순위, FR006 추천 근거, FR007 평가(선택).
- 사용자와 함께 한 단계씩 결정하고, Copilot에 전달할 통합 프롬프트를 제공한다. 불필요한 추가 데이터 수집이나 매핑은 하지 않는다. 기존 데이터/스키마를 변경할 경우 먼저 이유와 영향 설명.

## 2. 개발 환경과 저장소
Windows, VS Code, GitHub Desktop, GitHub Copilot, MySQL Workbench, SQLTools 및 MySQL 드라이버. MySQL Server 8.0.46(이전 확인), localhost:3306, DB steammate, root(로컬). 프로젝트 폴더 Steam_DB. 사용자가 최종 GitHub commit/push 완료했다고 확인함. 원격 파일 목록은 직접 확인하지 않음.
- Python .venv, pandas, numpy, mysql-connector-python, python-dotenv, requests, ijson. requirements.txt 사용.
- 실행: `.\.venv\Scripts\python.exe scripts\파일명.py`
- .env: DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME. 비밀번호는 공유 금지. .env.example만 추적.
- docs/ERD_1.mwb, sql/schema_01.sql, sql/schema_test.sql, scripts/, web/, README.md, requirements.txt.
- data/raw/, data/processed/, data/reports/, .venv/, .env, 백업은 Git 제외. 실제 추적 상태는 git ls-files로 확인.

## 3. 최종 스키마
InnoDB, utf8mb4, snake_case. 모든 ID는 INT UNSIGNED. 연결 테이블은 두 ID 복합 PK 및 각각 FK. 기존 NO ACTION 정책 유지. user는 SQL에서 백틱 사용 권장.

| 테이블 | 컬럼 및 제약 | 최종 행 수 |
|---|---|---:|
| game | game_id PK, game_name VARCHAR(500) NOT NULL, release_date DATE NULL, price DECIMAL(10,2) NULL, header_image VARCHAR(2048) NULL, avg_playtime INT UNSIGNED NULL | 150676 |
| genre | genre_id PK AUTO_INCREMENT, genre_name VARCHAR(100) NOT NULL UNIQUE | 33 |
| tag | tag_id PK AUTO_INCREMENT, tag_name VARCHAR(100) NOT NULL UNIQUE | 467 |
| category | category_id PK AUTO_INCREMENT, category_name VARCHAR(150) NOT NULL UNIQUE | 68 |
| game_genre | game_id, genre_id | 409957 |
| game_tag | game_id, tag_id | 1183114 |
| game_category | game_id, category_id | 698315 |
| user | user_id PK AUTO_INCREMENT, nickname VARCHAR(100) NOT NULL, steam_id VARCHAR(20) NULL UNIQUE, country CHAR(2) NULL | 12393 |
| user_game | user_id, game_id, playtime_minutes INT UNSIGNED NOT NULL | 94179 |
| 합계 | 9개 테이블, 8개 FK | 2549202 |

정확한 DDL은 sql/schema_01.sql 및 실제 SHOW CREATE TABLE을 우선한다. game_name은 기존 255에서 500으로 확대했다. tag_votes는 저장하지 않는다. 추천/평가 테이블은 현재 없음.

## 4. 데이터 출처 및 전처리
- 최신 게임: https://www.kaggle.com/datasets/fronkongames/steam-games-dataset — data/raw/games.json 사용(약 973MB), CSV는 비교용. JSON AppID 키를 game_id로 사용. 150466개 중 이름이 빈 AppID 396420 제외, 최초 150465개.
- 과거 게임: https://www.kaggle.com/nikdavis/steam-store-games — data/raw/historical/steam.csv, 27075개 AppID. 최신 DB에 없는 게임 보충 및 과거 제목 확인에 사용.
- 사용자: https://www.kaggle.com/datasets/tamber/steam-video-games — data/raw/steam-200k.csv, 헤더 없음, user_id/title/behavior/value/extra. 200000행, 12393명, 5155 제목, 128804 고유 사용자-제목 관계. purchase 129511행, play 70489행. extra 미사용.
- 게임: 날짜 ISO, 가격 소수 2자리, 빈 nullable 필드는 NULL, 0은 보존, 태그 이름 양끝 공백 제거, 연결 중복 제거. 장르/태그/카테고리 각각 별도 차원. 실제 이미지가 아닌 URL 저장. 빈 분류는 연결 없음. 원본 literal NULL 이름 및 avg_playtime 이상치는 유지. 가격 통화/평균 플레이 시간 단위는 검증되지 않음.
- 매핑: 정확 제목→보수적 정규화→과거 데이터→수동 승인. 숫자/연도/에디션 구별, 동일 AppID는 최신 이름 유지. 무조건 fuzzy 자동 승인하지 않음. 최종 data/reports/game_title_mapping_v4.csv 고정. 승인 3439 제목, 3437 AppID, 제외 1716 제목. 최신 DB에 없던 211개(과거 203, 외부 수동 8) 증분 추가. 외부 AppID 및 수동 장르의 독립 검증은 제한적. 추가 게임의 가격/이미지/평균시간 NULL, 일부 출시일 NULL. 외부 8개 태그/카테고리 없음. 기존 게임은 수정하지 않음.
- 사용자: 원본 ID 유지(실제 Steam ID 검증 안 됨), nickname User_{id}, steam_id/country NULL. 구매와 플레이 통합, 구매만 있으면 0분. 중복 play는 사용자-제목 최대값, 동일 AppID 별칭 충돌도 최대값. 시간×60 정확 변환, 실제 반올림 필요 0건. 승인 v4만 사용. 사용자 전원 유지.

## 5. 최종 검증과 분석 대상
- supplemental_import_report.txt: COMPLETED, PASS69 WARN0 FAIL0, 커밋 후 게임 7개 CSV/DB 전체 일치, 최종 CSV 반영 완료.
- user_preprocessing_report.txt: PASS41 WARN0 FAIL0, user.csv 및 user_game.csv 확정, 기존 게임 CSV와 매핑 해시 동일.
- user_import_report.txt: COMPLETED, PASS65 WARN0 FAIL0, 단일 트랜잭션 COMMIT, 새 연결 재검증, 사용자 CSV/DB 전체 일치, PK/FK 오류 0, 게임 7개 CHECKSUM 및 행 수 변경 없음.
- 플레이 시간 190874298분(3181238.3시간), 원본 3445346시간 대비 92.3344% 보존. 제목 66.71%, 행동 76.42%, 관계 73.12% 보존.
- 사용자 12393명 중 매칭 게임 있는 11754명, 없는 639명. 관계 94179개 중 58106개 양수 플레이, 36073개 구매만(0분).
- 추천 분석 기준(초기안): 보유 게임 >=5 (3226명), 양수 플레이 게임 >=3 (3145명), 총 플레이 >=600분 (6290명), 모두 충족 2484명(20.04%). 실제 MySQL SQL로 확인. CSV에서 제외하지 않았으며 분석 시 필터링한다.
- 검증은 사용자가 제공한 실행 보고서 기반이며 ChatGPT가 로컬 DB에 직접 접속한 것은 아니다.

## 6. 다음 단계: SQL 분석
다음 질문 순서로 진행하되 세부 정의는 사용자와 확정한다.
1. 사용자별 가장 많이 플레이한 게임은 무엇인가? 기본 조회/검증.
2. 사용자별 선호 장르는 무엇인가? 플레이 시간 기반.
3. 공통 보유 게임이 많은 유사 사용자는 누구인가?
4. 공통 게임에서 플레이 시간이 유사한 사용자는 누구인가?
5. 선호 장르 분포가 유사한 사용자는 누구인가?
6. 보유 게임·플레이 시간·장르 유사도를 결합한 TOP5 사용자는 누구인가?

Q3~Q5가 핵심, Q6 최종 서비스. 유사도 수식과 가중치는 아직 미확정. 공통 개수 편향을 줄이는 Jaccard, 플레이 시간 로그 변환/코사인, 장르 분포 코사인 등은 검토 후보일 뿐 확정 아님. 복수 장르에 시간을 중복 집계할지 분할할지 명시적으로 결정. 0분 구매 기록과 실제 플레이를 구분. 자기 자신 제외, 동점 처리, 최소 공통 게임, 추천 대상 조건, NULL/빈 벡터 처리 및 성능 검증. 카테고리 정보는 게임 특성이지 실제 사용자의 플레이 방식 증거가 아님. SQL 결과와 해석/한계를 함께 기록. 초기에는 VIEW 또는 SQL 파일로 구현하고 추천 결과를 JSON/CSV로 내보낸다.

## 7. 웹과 과제 제출
GitHub Pages는 MySQL 직접 연결이나 서버 측 로그인/저장을 지원하지 않는다. 초기 정적 웹은 SQL 결과 스냅샷을 사용하며 공개 데이터 최소화. 사용자 선택, 취향 요약, TOP5와 추천 근거, 시각화 중심. 실시간 Steam 연동/가입/평가는 백엔드 확장으로 구분.
이전 과제 안내 정리 기준: PRD, 분석 질문 3개 이상(Why/What/So), ERD/PK/FK, MySQL 구축, SQL SELECT/WHERE/ORDER BY/GROUP BY/JOIN, 반복 분석, 시각화, 인사이트/한계/개선, GitHub 버전 관리, 데이터 출처 및 AI 활용 공개, 최종 SQL/보고서/발표. 이전 안내 일정은 11/27 중간 공유, 12/9 최종, 12/11 또는 18 발표로 파악했으나 제출 전 원본 과제 PDF 및 최신 공지 재확인. 이 문서가 과제 원문을 대체하지 않는다.

## 8. 백업 및 다른 PC에서 복원
현재 DB 백업 진행 예정(성공 여부는 사용자 확인 필요). PowerShell에서 MySQL bin PATH 설정 후:
```powershell
$env:Path += ";C:\Program Files\MySQL\MySQL Server 8.0\bin"
New-Item -ItemType Directory -Force backups
cmd /c "mysqldump -u root -p --single-transaction --default-character-set=utf8mb4 --databases steammate > backups\steammate_final.sql"
Compress-Archive -Path backups\steammate_final.sql -DestinationPath backups\steammate_final.zip
```
종료 코드 0, 파일 크기, Dump completed 확인. ZIP 및 SHA256을 별도 보관. 새 PC에 호환 MySQL Server 설치, ZIP 해제 후 비어 있는 서버/스키마에서 `cmd /c "mysql -u root -p < backups\steammate_final.sql"` 실행. 기존 동일 이름 DB가 있으면 덮어쓰기 위험이 있으므로 먼저 확인 및 백업. 복원 후 9개 테이블 행 수와 총 플레이 시간 검증. 복원 테스트는 아직 미확인. SQL 분석만 할 경우 원본/CSV/Python 불필요. 개발은 GitHub clone 및 환경 설정 추가.
- 백업/CSV 공유 전 데이터셋 재배포 조건 확인. 공개 GitHub에 DB dump, 원본 사용자 데이터, .env, 비밀번호를 올리지 않는다.
- 별도 보관 권장: 최종 CSV 9개, v4 매핑, data/manual/external_games.csv, 검증 보고서, 원본 데이터 버전/출처. v4는 reports/ 아래 있어 Git에서 제외될 수 있으므로 반드시 보존. 재구축에 필요한 수동 결정 파일과 매핑을 추적할지는 라이선스 확인 후 결정.
- 주요 스크립트: inspect_json.py, preprocess.py, validate_processed.py, import_data.py, validate_db.py, inspect_users.py, match_users.py, match_historical_games.py, finalize_game_mapping.py, import_supplemental_games.py, preprocess_users.py, import_users.py. 실제 파일/CLI는 저장소에서 확인. 기존 증분 적재 스크립트를 최종 DB에 다시 실행하지 않는다. 처음부터 재구축하는 절차는 초기 CSV와 최종 CSV 상태 차이 때문에 별도 검증 필요.

## 9. 한계 및 완료 상태
과거 사용자 행동과 최신 게임 메타데이터의 시점 차이, 미매칭 제목 1716개(시간 약 7.67% 제외), 수동 매핑 오류 가능성, 일부 비게임 콘텐츠 유지, 사용자 ID/국가/닉네임 실제 정보 없음, 구매/플레이 발생 시점 없음, 중복 최대값 정책은 가정, 장르/태그 누락, 가격 통화 및 평균 플레이 시간 단위 불확실. 데이터 전체를 현재 Steam 사용자 모집단으로 일반화하지 않는다. 실제 추천 만족도 검증은 아직 없음.
완료: 기획/ERD/환경/게임 전처리/매핑/보충/사용자 전처리/DB 적재/검증/GitHub commit 및 push(사용자 확인).
진행: 최종 백업 및 인수인계 문서 보존.
다음: SQL 분석 질문과 유사도 정의 → SQL 구현 및 검증 → 정적 웹/시각화 → 최종 보고서/발표/제출. 데이터 구축 단계로 돌아가지 않는다.
