USE steammate;

# W1. DB에 존재하지 않는 신규 이용자가 직접 게임 및 플레이 시간 입력
# 기존 타깃 62990992 활용

WITH my_games AS (
    SELECT 730 AS game_id, 39780 AS playtime_minutes
    UNION ALL SELECT 8930, 33000
    UNION ALL SELECT 214950, 11880
    UNION ALL SELECT 200510, 7560
    UNION ALL SELECT 48190, 4380
    UNION ALL SELECT 347560, 0
),

game_score AS (
    SELECT
        b.user_id,
        COUNT(*) / (
            SELECT COUNT(*) FROM my_games
        ) * 100 AS ownership_score,

        CASE
            WHEN SUM(a.playtime_minutes > 0
                 AND b.playtime_minutes > 0) >= 3
            THEN AVG(
                CASE
                    WHEN a.playtime_minutes = 0
                      OR b.playtime_minutes = 0 THEN NULL
                    WHEN ABS(CAST(a.playtime_minutes AS SIGNED)
                           - CAST(b.playtime_minutes AS SIGNED)) <= 300 THEN 100
                    WHEN ABS(CAST(a.playtime_minutes AS SIGNED)
                           - CAST(b.playtime_minutes AS SIGNED)) <= 600 THEN 80
                    WHEN ABS(CAST(a.playtime_minutes AS SIGNED)
                           - CAST(b.playtime_minutes AS SIGNED)) <= 1200 THEN 60
                    WHEN ABS(CAST(a.playtime_minutes AS SIGNED)
                           - CAST(b.playtime_minutes AS SIGNED)) <= 3000 THEN 40
                    ELSE 20
                END
            )
            ELSE 0
        END AS playtime_score

    FROM my_games a
    JOIN user_game b ON a.game_id = b.game_id
    GROUP BY b.user_id
),

target_genres AS (
    SELECT DISTINCT gg.genre_id
    FROM my_games mg
    JOIN game_genre gg ON mg.game_id = gg.game_id
    WHERE mg.playtime_minutes > 0
),

genre_score AS (
    SELECT
        ug.user_id,
        COUNT(DISTINCT gg.genre_id) / (
            SELECT COUNT(*) FROM target_genres
        ) * 100 AS score
    FROM user_game ug
    JOIN game_genre gg ON ug.game_id = gg.game_id
    JOIN target_genres tg ON gg.genre_id = tg.genre_id
    WHERE ug.playtime_minutes > 0
    GROUP BY ug.user_id
)

SELECT
    u.user_id,
    u.nickname,
    ROUND(g.ownership_score, 2) AS ownership_score,
    ROUND(g.playtime_score, 2) AS playtime_score,
    ROUND(COALESCE(t.score, 0), 2) AS genre_score,
    ROUND(
        g.ownership_score * 0.4
        + g.playtime_score * 0.3
        + COALESCE(t.score, 0) * 0.3,
        2
    ) AS similarity
FROM game_score g
JOIN `user` u ON g.user_id = u.user_id
LEFT JOIN genre_score t ON g.user_id = t.user_id
ORDER BY similarity DESC, u.user_id ASC
LIMIT 5;