-- ПР12. Сколько строк в главных таблицах проекта StreamHub.
-- Запускать в исходной базе streaming_platform и в восстановленной streaming_platform_restore:
-- если копия полная, результаты совпадают построчно.
SELECT current_database() AS db, t.tbl AS "table", t.rows
FROM (
    SELECT 1 AS n, 'viewers'       AS tbl, COUNT(*) AS rows FROM viewers
    UNION ALL SELECT 2,  'streamers',     COUNT(*) FROM streamers
    UNION ALL SELECT 3,  'categories',    COUNT(*) FROM categories
    UNION ALL SELECT 4,  'streams',       COUNT(*) FROM streams
    UNION ALL SELECT 5,  'donations',     COUNT(*) FROM donations
    UNION ALL SELECT 6,  'follows',       COUNT(*) FROM follows
    UNION ALL SELECT 7,  'chat_messages', COUNT(*) FROM chat_messages
    UNION ALL SELECT 8,  'notifications', COUNT(*) FROM notifications
    UNION ALL SELECT 9,  'polls',         COUNT(*) FROM polls
    UNION ALL SELECT 10, 'reports',       COUNT(*) FROM reports
    UNION ALL SELECT 11, 'feedback',      COUNT(*) FROM feedback
) t
ORDER BY t.n;

-- контрольная сумма донатов: суммы должны совпасть до копейки
SELECT current_database() AS db, COUNT(*) AS donations, SUM(amount) AS total, MAX(created_at)::timestamp(0) AS last_donation
FROM donations;
