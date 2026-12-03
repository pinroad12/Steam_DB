USE steammate;

SET @keyword = 'Terraria';

# W2. 웹페이지에서 게임을 검색하고 선택

WITH search_results AS (
    SELECT
        game_id,
        game_name,
        header_image,

        ROW_NUMBER() OVER (
            PARTITION BY game_name
            ORDER BY game_id ASC
        ) AS rn,

        CASE
            WHEN game_name = @keyword THEN 1
            WHEN game_name LIKE CONCAT(@keyword, '%') THEN 2
            ELSE 3
        END AS search_priority

    FROM game
    WHERE game_name LIKE CONCAT('%', @keyword, '%')
)

SELECT
    game_id,
    game_name,
    header_image
FROM search_results
WHERE rn = 1
ORDER BY search_priority ASC, game_name ASC, game_id ASC
LIMIT 20;