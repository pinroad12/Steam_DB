-- API용 W1 (원본: sql/basics/W1.sql). 계산 로직은 동일하며 my_games 만 동적 입력으로 교체.
-- {{MY_GAMES}} 는 코드가 "SELECT %s AS game_id, %s AS playtime_minutes UNION ALL ..." 로 치환한다.
-- 파라미터: my_games 의 (game_id, playtime_minutes) 쌍들
WITH my_games AS (
    {{MY_GAMES}}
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
LIMIT 5
