-- API용 W3 (원본: sql/basics/W3.sql). 우선순위/중복 제거/정렬 로직은 동일하며 다음만 변경:
--   1) LIMIT 20 -> LIMIT/OFFSET 페이지네이션
--   2) 특수문자 무시 검색: game_name 과 키워드에 동일한 정규화(®™'’:.! 등, 하이픈, 공백 제거)를 적용해 비교
-- {{NORM_NAME}} 는 코드가 정규화 REPLACE 식으로 치환한다(키워드는 같은 규칙으로 파이썬에서 정규화).
-- 파라미터: (정규화 keyword, 정규화 escaped_keyword, 정규화 escaped_keyword, limit, offset)
-- escaped_keyword 는 LIKE 와일드카드(% _ \)를 이스케이프한 값이다.
-- 정렬 키 (search_priority, game_name, game_id) 는 rn = 1 인 행에서 유일하므로 페이지 간 중복/누락이 없다.
WITH normalized AS (
    SELECT
        game_id,
        game_name,
        header_image,
        {{NORM_NAME}} AS norm_name
    FROM game
),

search_results AS (
    SELECT
        game_id,
        game_name,
        header_image,

        ROW_NUMBER() OVER (
            PARTITION BY game_name
            ORDER BY game_id ASC
        ) AS rn,

        CASE
            WHEN norm_name = %s THEN 1
            WHEN norm_name LIKE CONCAT(%s, '%%') THEN 2
            ELSE 3
        END AS search_priority

    FROM normalized
    WHERE norm_name LIKE CONCAT('%%', %s, '%%')
)

SELECT
    game_id,
    game_name,
    header_image
FROM search_results
WHERE rn = 1
ORDER BY search_priority ASC, game_name ASC, game_id ASC
LIMIT %s OFFSET %s
