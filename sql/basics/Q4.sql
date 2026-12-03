USE steammate;
SET @target_user = 62990992;

# Q4. 공통 게임에서 플레이 시간이 유사한 사용자
# 공통 플레이 게임이 3개 이상인 경우만 비교

SELECT
    b.user_id,
    u.nickname,
    COUNT(*) AS common_played_games,
    AVG(ABS(
        CAST(a.playtime_minutes AS SIGNED)
        - CAST(b.playtime_minutes AS SIGNED)
    )) / 60 AS avg_time_diff
FROM user_game a
JOIN user_game b ON a.game_id = b.game_id
JOIN `user` u ON b.user_id = u.user_id
WHERE a.user_id = @target_user
    AND b.user_id != @target_user
    AND a.playtime_minutes > 0
    AND b.playtime_minutes > 0
GROUP BY b.user_id, u.nickname
HAVING COUNT(*) >= 3
ORDER BY avg_time_diff ASC
LIMIT 10;