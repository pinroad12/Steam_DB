USE steammate;
SET @target_user = 62990992;

# Q2. 사용자가 선호하는 장르
# 한 게임에 여러 장르가 존재한다면 플레이 시간이 중복 집계

SELECT
    g.genre_name,
    SUM(ug.playtime_minutes) / 60 AS playtime_hours
FROM user_game ug
JOIN game_genre gg ON ug.game_id = gg.game_id
JOIN genre g ON gg.genre_id = g.genre_id
WHERE ug.user_id = @target_user
    AND ug.playtime_minutes > 0
GROUP BY g.genre_name
ORDER BY playtime_hours DESC
LIMIT 5;