USE steammate;
SET @target_user = 62990992;

# Q1. 사용자가 가장 많이 플레이한 게임

SELECT
    g.game_name,
    ug.playtime_minutes / 60 AS playtime_hours
FROM user_game ug
JOIN game g ON ug.game_id = g.game_id
WHERE ug.user_id = @target_user
    AND ug.playtime_minutes > 0
ORDER BY playtime_hours DESC
LIMIT 5;