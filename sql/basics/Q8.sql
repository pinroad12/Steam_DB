USE steammate;

SET @target_user = 62990992;
SET @mate_user = 138941587;

# Q8 개선 – 선호 태그 TOP20 기반, 플레이 시간 급간별 가중치 부여 미보유 사용자에게 게임 추천
# 타겟과 메이트 서로 바꾸면 반대의 경우도 확인 가능

WITH preferred_tags AS (
    SELECT gt.tag_id
    FROM user_game ug
    JOIN game_tag gt ON ug.game_id = gt.game_id
    WHERE ug.user_id = @target_user
        AND ug.playtime_minutes > 0
    GROUP BY gt.tag_id
    ORDER BY SUM(ug.playtime_minutes) DESC, gt.tag_id ASC
    LIMIT 20
)

SELECT
    g.game_id,
    g.game_name,
    ROUND(ug.playtime_minutes / 60, 2) AS mate_hours,
    COUNT(DISTINCT gt.tag_id) AS matching_tags,

    COUNT(DISTINCT gt.tag_id) / 20 * 100 AS tag_score,

    CASE
        WHEN ug.playtime_minutes >= 600 THEN 100
        WHEN ug.playtime_minutes >= 300 THEN 60
        WHEN ug.playtime_minutes > 0 THEN 30
        ELSE 0
    END AS playtime_score,

    ROUND(
        (COUNT(DISTINCT gt.tag_id) / 20 * 100) * 0.5
        + CASE
            WHEN ug.playtime_minutes >= 600 THEN 100
            WHEN ug.playtime_minutes >= 300 THEN 60
            WHEN ug.playtime_minutes > 0 THEN 30
            ELSE 0
        END * 0.5, 2
    ) AS total_score

FROM user_game ug
JOIN game g ON ug.game_id = g.game_id
JOIN game_tag gt ON g.game_id = gt.game_id
JOIN preferred_tags pt ON gt.tag_id = pt.tag_id
WHERE ug.user_id = @mate_user
    AND NOT EXISTS (
        SELECT 1
        FROM user_game
        WHERE user_id = @target_user
            AND game_id = g.game_id
    )
GROUP BY g.game_id, g.game_name, ug.playtime_minutes
ORDER BY total_score DESC, matching_tags DESC,
         mate_hours DESC, g.game_id ASC
LIMIT 5;