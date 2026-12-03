USE steammate;

SET @mate_user = 10599862;

# W4. 공통 보유 게임 추천

WITH my_games AS (
    SELECT 730 AS game_id, 39780 AS playtime_minutes
    UNION ALL SELECT 8930, 33000
    UNION ALL SELECT 214950, 11880
    UNION ALL SELECT 200510, 7560
    UNION ALL SELECT 48190, 4380
    UNION ALL SELECT 347560, 0
),

common_games AS (
    SELECT
        g.game_id,
        g.game_name,
        g.header_image,
        ROUND(a.playtime_minutes / 60, 2) AS my_hours,
        ROUND(b.playtime_minutes / 60, 2) AS mate_hours,

        CASE
            WHEN EXISTS (
                SELECT 1
                FROM game_category gc
                JOIN category c
                    ON gc.category_id = c.category_id
                WHERE gc.game_id = g.game_id
                    AND (
                        c.category_name LIKE '%Co-op%'
                        OR c.category_name LIKE '%Multi%'
                    )
            ) THEN 1
            ELSE 0
        END AS multiplayer

    FROM my_games a
    JOIN user_game b ON a.game_id = b.game_id
    JOIN game g ON a.game_id = g.game_id
    WHERE b.user_id = @mate_user
),

ranked_games AS (
    SELECT *,
        ROW_NUMBER() OVER (
            PARTITION BY game_name
            ORDER BY multiplayer DESC,
                     (my_hours + mate_hours) DESC,
                     game_id ASC
        ) AS rn
    FROM common_games
)

SELECT
    game_id,
    game_name,
    header_image,
    my_hours,
    mate_hours,
    CASE
        WHEN multiplayer = 1 THEN 'Multiplayer / Co-op'
        ELSE 'Other'
    END AS play_type
FROM ranked_games
WHERE rn = 1
ORDER BY multiplayer DESC,
         (my_hours + mate_hours) DESC,
         game_id ASC;