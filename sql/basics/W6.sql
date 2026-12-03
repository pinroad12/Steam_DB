USE steammate;

SET @mate_user = 10599862;

# W6. 둘 다 미보유한 게임 추천

WITH my_games AS (
    SELECT 214950 AS game_id, 11880 AS playtime_minutes
    UNION ALL SELECT 730, 39780
    UNION ALL SELECT 8930, 33000
    UNION ALL SELECT 200510, 7560
    UNION ALL SELECT 48190, 4380
    UNION ALL SELECT 347560, 0
),

mate_games AS (
    SELECT game_id, playtime_minutes
    FROM user_game
    WHERE user_id = @mate_user
),

my_tags AS (
    SELECT gt.tag_id
    FROM my_games mg
    JOIN game_tag gt ON mg.game_id = gt.game_id
    WHERE mg.playtime_minutes > 0
    GROUP BY gt.tag_id
    ORDER BY SUM(mg.playtime_minutes) DESC, gt.tag_id ASC
    LIMIT 20
),

mate_tags AS (
    SELECT gt.tag_id
    FROM mate_games mg
    JOIN game_tag gt ON mg.game_id = gt.game_id
    WHERE mg.playtime_minutes > 0
    GROUP BY gt.tag_id
    ORDER BY SUM(mg.playtime_minutes) DESC, gt.tag_id ASC
    LIMIT 20
),

game_scores AS (
    SELECT
        gt.game_id,
        COUNT(mt.tag_id) AS my_matching_tags,
        COUNT(bt.tag_id) AS mate_matching_tags
    FROM game_tag gt
    LEFT JOIN my_tags mt ON gt.tag_id = mt.tag_id
    LEFT JOIN mate_tags bt ON gt.tag_id = bt.tag_id

    WHERE NOT EXISTS (
        SELECT 1
        FROM my_games a
        WHERE a.game_id = gt.game_id
    )
    AND NOT EXISTS (
        SELECT 1
        FROM mate_games b
        WHERE b.game_id = gt.game_id
    )
    AND (mt.tag_id IS NOT NULL OR bt.tag_id IS NOT NULL)

    GROUP BY gt.game_id
    HAVING my_matching_tags > 0
        AND mate_matching_tags > 0
),

ranked_games AS (
    SELECT
        g.game_id,
        g.game_name,
        g.header_image,
        gs.my_matching_tags,
        gs.mate_matching_tags,
        gs.my_matching_tags * 5 AS my_score,
        gs.mate_matching_tags * 5 AS mate_score,

        (gs.my_matching_tags + gs.mate_matching_tags)
            * 2.5 AS total_score,

        ROW_NUMBER() OVER (
            PARTITION BY g.game_name
            ORDER BY
                (gs.my_matching_tags + gs.mate_matching_tags) DESC,
                g.game_id ASC
        ) AS rn

    FROM game_scores gs
    JOIN game g ON gs.game_id = g.game_id
)

SELECT
    game_id,
    game_name,
    header_image,
    my_matching_tags,
    mate_matching_tags,
    my_score,
    mate_score,
    total_score
FROM ranked_games
WHERE rn = 1
ORDER BY total_score DESC, game_id ASC
LIMIT 5;