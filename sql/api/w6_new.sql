-- API용 W6 (원본: sql/basics/W6.sql). 계산 로직은 동일하며 my_games 와 @mate_user 만 동적 입력으로 교체.
-- 파라미터: my_games 의 (game_id, playtime_minutes) 쌍들, mate_user_id
WITH my_games AS (
    {{MY_GAMES}}
),

mate_games AS (
    SELECT game_id, playtime_minutes
    FROM user_game
    WHERE user_id = %s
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
LIMIT 5
