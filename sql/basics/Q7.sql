USE steammate;

SET @target_user = 62990992;
SET @mate_user = 138941587;

# Q7. 매칭된 두 사용자가 공통으로 보유한 게임
# 멀티, 협동 게임 위주 우선 정렬

SELECT
    g.game_id,
    g.game_name,
    a.playtime_minutes / 60 AS my_hours,
    b.playtime_minutes / 60 AS mate_hours,
    CASE
        WHEN EXISTS (
            SELECT 1
            FROM game_category gc
            JOIN category c
                ON gc.category_id = c.category_id
            WHERE gc.game_id = g.game_id
                AND (
                    c.category_name LIKE '%Co-op%'
                    OR c.category_name LIKE '%Multi%'
                )
        ) THEN 'Multiplayer / Co-op'
        ELSE 'Other'
    END AS play_type
FROM user_game a
JOIN user_game b ON a.game_id = b.game_id
JOIN game g ON a.game_id = g.game_id
WHERE a.user_id = @target_user
    AND b.user_id = @mate_user
ORDER BY
    (play_type = 'Multiplayer / Co-op') DESC,
    (a.playtime_minutes + b.playtime_minutes) DESC,
    g.game_id ASC;