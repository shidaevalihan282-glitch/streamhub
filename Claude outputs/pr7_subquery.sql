-- ПР №7. «Лучшие эфиры» стримера alikhan (id = 2): подзапросы в трёх местах запроса
-- 1) Все эфиры: подзапрос в списке столбцов (сообщения) и в источнике данных (средний пик по категории)
SELECT s.id, s.title, c.name AS category, s.started_at, s.peak_viewers,
       (SELECT COUNT(*) FROM chat_messages m
         WHERE m.stream_id = s.id AND NOT m.deleted)          AS messages,
       ROUND(ca.avg_peak, 1)                                  AS cat_avg
FROM streams s
JOIN categories c ON c.id = s.category_id
JOIN (SELECT category_id, AVG(peak_viewers) AS avg_peak
        FROM streams
       WHERE streamer_id = 2
       GROUP BY category_id) ca ON ca.category_id = s.category_id
WHERE s.streamer_id = 2
ORDER BY s.peak_viewers DESC, s.started_at DESC;

-- 2) Сравнение с итогом по всем строкам: только эфиры с пиком выше моего среднего
SELECT s.id, s.title, s.peak_viewers,
       (SELECT ROUND(AVG(peak_viewers), 1) FROM streams WHERE streamer_id = 2) AS my_avg
FROM streams s
WHERE s.streamer_id = 2
  AND s.peak_viewers > (SELECT AVG(peak_viewers) FROM streams WHERE streamer_id = 2)
ORDER BY s.peak_viewers DESC;

-- 3) Отбор по списку: эфиры, где зритель с ником «нек» писал в чат или донатил
SELECT s.id, s.title, s.peak_viewers
FROM streams s
WHERE s.streamer_id = 2
  AND s.id IN (SELECT m.stream_id FROM chat_messages m JOIN viewers v ON v.id = m.viewer_id
                WHERE v.username ILIKE '%нек%'
               UNION
               SELECT d.stream_id FROM donations d JOIN viewers v ON v.id = d.viewer_id
                WHERE v.username ILIKE '%нек%');

-- 4) Почему IN, а не JOIN: сколько строк даёт JOIN с чатом и донатами без DISTINCT
SELECT 'IN (подзапрос)' AS way, COUNT(*) AS rows FROM streams s
 WHERE s.streamer_id = 2 AND s.id IN (SELECT stream_id FROM chat_messages UNION ALL SELECT stream_id FROM donations)
UNION ALL
SELECT 'JOIN', COUNT(*) FROM streams s
  JOIN (SELECT stream_id FROM chat_messages UNION ALL SELECT stream_id FROM donations) a ON a.stream_id = s.id
 WHERE s.streamer_id = 2;
