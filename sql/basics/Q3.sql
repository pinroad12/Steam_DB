USE steammate;
SET @target_user = 62990992;

# Q3. 공통 보유 게임이 많은 유사 사용자
# 구매 후 플레이하지 않은 게임도 포함시킴
SELECT
    b.user_id,
    u.nickname,
    COUNT(*) AS common_games
FROM user_game a
JOIN user_game b ON a.game_id = b.game_id
JOIN `user` u ON b.user_id = u.user_id
WHERE a.user_id = @target_user
    AND b.user_id != @target_user
GROUP BY b.user_id, u.nickname
ORDER BY common_games DESC
LIMIT 10;