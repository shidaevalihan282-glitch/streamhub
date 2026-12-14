-- ПР №6. Статистика по эфирам стримера alikhan (id = 2): 4 таблицы в одном ответе
-- 1) LEFT JOIN: все эфиры, даже без донатов
SELECT s.id, s.title, c.name AS category, s.started_at, s.peak_viewers,
       COUNT(d.id)                           AS donations,
       COALESCE(SUM(d.amount), 0)            AS total,
       STRING_AGG(DISTINCT v.username, ', ') AS donors
FROM streams s
JOIN categories c      ON c.id = s.category_id
LEFT JOIN donations d  ON d.stream_id = s.id AND d.amount >= 0
LEFT JOIN viewers v    ON v.id = d.viewer_id
WHERE s.streamer_id = 2
GROUP BY s.id, c.name
ORDER BY s.started_at DESC;

-- 2) INNER JOIN: только эфиры, у которых есть пара в donations
SELECT s.id, s.title, c.name AS category, COUNT(d.id) AS donations, SUM(d.amount) AS total
FROM streams s
JOIN categories c ON c.id = s.category_id
JOIN donations d  ON d.stream_id = s.id
JOIN viewers v    ON v.id = d.viewer_id
WHERE s.streamer_id = 2
GROUP BY s.id, c.name
ORDER BY s.started_at DESC;

-- 3) Условие соединения против условия отбора: порог 50000 в ON и в WHERE
SELECT 'в ON' AS where_filter, COUNT(*) AS rows FROM (
  SELECT s.id FROM streams s
  LEFT JOIN donations d ON d.stream_id = s.id AND d.amount >= 50000
  WHERE s.streamer_id = 2 GROUP BY s.id) t
UNION ALL
SELECT 'в WHERE', COUNT(*) FROM (
  SELECT s.id FROM streams s
  LEFT JOIN donations d ON d.stream_id = s.id
  WHERE s.streamer_id = 2 AND d.amount >= 50000 GROUP BY s.id) t;
