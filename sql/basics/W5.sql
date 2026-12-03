USE steammate;

SET @mate_user = 10599862;

# W5. 한 명만 보유한 게임 추천

WITH my_games AS (
    SELECT 730 AS game_id, 39780 AS playtime_minutes
    UNION ALL SELECT 8930, 33000
    UNION ALL SELECT 214950, 11880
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

candidates AS (
    -- 메이트만 보유한 게임: 나에게 추천
    SELECT
        mg.game_id,
        mg.playtime_minutes,
        COUNT(DISTINCT gt.tag_id) AS matching_tags,
        'To Me' AS direction
    FROM mate_games mg
    JOIN game_tag gt ON mg.game_id = gt.game_id
    JOIN my_tags mt ON gt.tag_id = mt.tag_id
    WHERE NOT EXISTS (
        SELECT 1
        FROM my_games a
        WHERE a.game_id = mg.game_id
    )
    GROUP BY mg.game_id, mg.playtime_minutes

    UNION ALL

    -- 나만 보유한 게임: 메이트에게 추천
    SELECT
        mg.game_id,
        mg.playtime_minutes,
        COUNT(DISTINCT gt.tag_id) AS matching_tags,
        'To Mate' AS direction
    FROM my_games mg
    JOIN game_tag gt ON mg.game_id = gt.game_id
    JOIN mate_tags mt ON gt.tag_id = mt.tag_id
    WHERE NOT EXISTS (
        SELECT 1
        FROM mate_games b
        WHERE b.game_id = mg.game_id
    )
    GROUP BY mg.game_id, mg.playtime_minutes
),

scored_games AS (
    SELECT
        g.game_id,
        g.game_name,
        g.header_image,
        c.direction,
        ROUND(c.playtime_minutes / 60, 2) AS owner_hours,
        c.matching_tags,
        c.matching_tags * 5 AS tag_score,

        CASE
            WHEN c.playtime_minutes >= 600 THEN 100
            WHEN c.playtime_minutes >= 300 THEN 60
            WHEN c.playtime_minutes > 0 THEN 30
            ELSE 0
        END AS playtime_score

    FROM candidates c
    JOIN game g ON c.game_id = g.game_id
),

deduplicated AS (
    SELECT *,
        (tag_score + playtime_score) / 2 AS total_score,

        ROW_NUMBER() OVER (
            PARTITION BY direction, game_name
            ORDER BY (tag_score + playtime_score) DESC,
                     matching_tags DESC,
                     owner_hours DESC,
                     game_id ASC
        ) AS rn
    FROM scored_games
),

ranked AS (
    SELECT *,
        ROW_NUMBER() OVER (
            PARTITION BY direction
            ORDER BY total_score DESC,
                     matching_tags DESC,
                     owner_hours DESC,
                     game_id ASC
        ) AS game_rank
    FROM deduplicated
    WHERE rn = 1
)

SELECT
    direction,
    game_id,
    game_name,
    header_image,
    owner_hours,
    matching_tags,
    tag_score,
    playtime_score,
    total_score
FROM ranked
WHERE game_rank <= 5
ORDER BY direction, game_rank;