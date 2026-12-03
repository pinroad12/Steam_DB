USE steammate;
SET @target_user = 62990992;

# Q5. 선호 장르가 유사한 사용자
# 기준은 공통 선호 장르에 대한 플레이 시간

SELECT
    ug.user_id,
    u.nickname,
    SUM(ug.playtime_minutes) / 60 AS genre_hours
FROM user_game ug
JOIN game_genre gg ON ug.game_id = gg.game_id
JOIN `user` u ON ug.user_id = u.user_id
JOIN (
    SELECT gg.genre_id
    FROM user_game ug
    JOIN game_genre gg ON ug.game_id = gg.game_id
    WHERE ug.user_id = @target_user
        AND ug.playtime_minutes > 0
    GROUP BY gg.genre_id
    ORDER BY SUM(ug.playtime_minutes) DESC
    LIMIT 5
) preferred ON gg.genre_id = preferred.genre_id
WHERE ug.user_id != @target_user
    AND ug.playtime_minutes > 0
GROUP BY ug.user_id, u.nickname
ORDER BY genre_hours DESC
LIMIT 10;