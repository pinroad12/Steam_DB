-- API용 W2 (원본: sql/basics/W2.sql). @mate_user 를 %s 로 교체한 4개 쿼리를 '-- @@ 이름' 으로 구분한다.
-- 각 쿼리의 파라미터: (user_id)

-- @@ summary
SELECT
    u.user_id,
    u.nickname,
    COUNT(ug.game_id) AS owned_games,
    SUM(CASE WHEN ug.playtime_minutes > 0
        THEN 1 ELSE 0 END) AS played_games,
    ROUND(COALESCE(SUM(ug.playtime_minutes), 0) / 60, 2)
        AS total_hours
FROM `user` u
LEFT JOIN user_game ug ON u.user_id = ug.user_id
WHERE u.user_id = %s
GROUP BY u.user_id, u.nickname

-- @@ games
SELECT
    g.game_id,
    g.game_name,
    g.header_image,
    ROUND(ug.playtime_minutes / 60, 2) AS playtime_hours
FROM
    user_game ug
        JOIN
    game g ON ug.game_id = g.game_id
WHERE
    ug.user_id = %s
ORDER BY ug.playtime_minutes DESC , g.game_id ASC

-- @@ genres
SELECT
    g.genre_name,
    ROUND(SUM(ug.playtime_minutes) / 60, 2)
        AS genre_hours
FROM user_game ug
JOIN game_genre gg ON ug.game_id = gg.game_id
JOIN genre g ON gg.genre_id = g.genre_id
WHERE ug.user_id = %s
    AND ug.playtime_minutes > 0
GROUP BY g.genre_id, g.genre_name
ORDER BY genre_hours DESC, g.genre_id ASC
LIMIT 5

-- @@ tags
SELECT
    t.tag_name,
    ROUND(SUM(ug.playtime_minutes) / 60, 2)
        AS tag_hours
FROM user_game ug
JOIN game_tag gt ON ug.game_id = gt.game_id
JOIN tag t ON gt.tag_id = t.tag_id
WHERE ug.user_id = %s
    AND ug.playtime_minutes > 0
GROUP BY t.tag_id, t.tag_name
ORDER BY tag_hours DESC, t.tag_id ASC
LIMIT 20
