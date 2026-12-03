USE steammate;

SET @target_user = 62990992;
SET @mate_user = 138941587;

# Q9. 두 사용자 모두 미보유한 게임 중 공통 취향에 적합한 게임
# DLC 등 추천에서 제외하기 위해 중복된 게임의 경우 1번만 추천하도록 개선

WITH my_tags AS (
    SELECT gt.tag_id
    FROM user_game ug
    JOIN game_tag gt ON ug.game_id = gt.game_id
    WHERE ug.user_id = @target_user
        AND ug.playtime_minutes > 0
    GROUP BY gt.tag_id
    ORDER BY SUM(ug.playtime_minutes) DESC, gt.tag_id ASC
    LIMIT 20
),

mate_tags AS (
    SELECT gt.tag_id
    FROM user_game ug
    JOIN game_tag gt ON ug.game_id = gt.game_id
    WHERE ug.user_id = @mate_user
        AND ug.playtime_minutes > 0
    GROUP BY gt.tag_id
    ORDER BY SUM(ug.playtime_minutes) DESC, gt.tag_id ASC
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
        FROM user_game ug
        WHERE ug.game_id = gt.game_id
            AND ug.user_id IN (@target_user, @mate_user)
    )
    GROUP BY gt.game_id
    HAVING my_matching_tags > 0
        AND mate_matching_tags > 0
)

SELECT *
FROM (
    SELECT
        g.game_id,
        g.game_name,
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
) ranked
WHERE rn = 1
ORDER BY total_score DESC, game_id ASC
LIMIT 5;