-- ПМ01. Практическая работа №9. Представления (VIEW) в проекте StreamHub.
-- База streaming_platform (PostgreSQL). Пункты 1–3 выполняются от владельца таблиц
-- (пользователь, под которым работает сайт), пункт 4 — от администратора СУБД (postgres).
-- Эти же CREATE VIEW сайт выполняет сам при запуске (app.py, функция setup()).

-- =====================================================================
-- 1. Представление скрывает запрос с соединением таблиц
-- =====================================================================
-- Лента донатов: донат + кто задонатил + эфир + стример (4 таблицы, 3 JOIN).
CREATE OR REPLACE VIEW v_donation_feed AS
SELECT d.id, d.created_at, d.amount, d.message,
       v.id  AS viewer_id,   v.username  AS donor,
       s.id  AS stream_id,   s.title     AS stream_title,
       st.id AS streamer_id, st.nickname AS streamer
FROM donations d
JOIN viewers   v  ON v.id  = d.viewer_id
JOIN streams   s  ON s.id  = d.stream_id
JOIN streamers st ON st.id = s.streamer_id;

-- 1а. Читаем представление как обычную таблицу: последние донаты на канале alikhan.
SELECT created_at::timestamp(0) AS created_at, donor, amount, stream_title
FROM v_donation_feed
WHERE streamer = 'alikhan'
ORDER BY created_at DESC
LIMIT 10;

-- 1б. Тот же запрос, что выполняет сайт на странице канала «О канале» (топ донатеров).
SELECT donor AS username, SUM(amount) AS total
FROM v_donation_feed
WHERE streamer_id = 2
GROUP BY viewer_id, donor
ORDER BY total DESC
LIMIT 5;

-- =====================================================================
-- 2. Изменение данных через представление (по одной таблице)
-- =====================================================================
-- Настройки канала: только нужные столбцы streamers, без password_hash и key_nonce.
CREATE OR REPLACE VIEW v_channel_settings AS
SELECT id, nickname, bio, slow_mode, followers_only
FROM streamers;

-- Проверка внутри транзакции, чтобы не менять настоящие настройки канала.
BEGIN;
-- 2а. Было:
SELECT id, nickname, slow_mode, followers_only FROM v_channel_settings WHERE nickname = 'alikhan';
-- 2б. Меняем через представление: медленный режим 10 секунд, чат для подписчиков от 60 минут.
UPDATE v_channel_settings SET slow_mode = 10, followers_only = 60 WHERE nickname = 'alikhan';
-- 2в. Изменилась сама таблица streamers:
SELECT id, nickname, slow_mode, followers_only FROM streamers WHERE nickname = 'alikhan';
ROLLBACK;

-- 2г. Пароля в представлении нет, поэтому через него его не прочитать и не изменить:
UPDATE v_channel_settings SET password_hash = 'x' WHERE id = 2;

-- =====================================================================
-- 3. Представление с сохранённым результатом и его обновление
-- =====================================================================
-- Статистика категорий: результат хранится на диске и пересчитывается командой REFRESH.
CREATE MATERIALIZED VIEW IF NOT EXISTS mv_category_stats AS
SELECT c.id AS category_id, c.name AS category,
       COUNT(s.id)                       AS streams,
       COUNT(DISTINCT s.streamer_id)     AS streamers,
       COALESCE(SUM(s.views), 0)         AS views,
       COALESCE(MAX(s.peak_viewers), 0)  AS best_peak,
       COALESCE((SELECT SUM(d.amount) FROM donations d JOIN streams s2 ON s2.id = d.stream_id
                  WHERE s2.category_id = c.id), 0) AS donations,
       clock_timestamp() AS refreshed_at
FROM categories c
LEFT JOIN streams s ON s.category_id = c.id
GROUP BY c.id, c.name;
-- Уникальный индекс нужен для REFRESH ... CONCURRENTLY (сайт читает старые данные, пока идёт пересчёт).
CREATE UNIQUE INDEX IF NOT EXISTS mv_category_stats_id ON mv_category_stats (category_id);

-- 3а. Обновляем и читаем.
REFRESH MATERIALIZED VIEW CONCURRENTLY mv_category_stats;
SELECT category, streams, streamers, views, best_peak, donations, refreshed_at::timestamp(0) AS refreshed_at
FROM mv_category_stats
WHERE streams > 0
ORDER BY views DESC, category;

-- 3б. Данные в таблице изменились, а сохранённый результат — нет, пока не выполнен REFRESH.
-- (в транзакции, чтобы тестовый донат не остался в базе)
BEGIN;
INSERT INTO donations (stream_id, viewer_id, amount, message)
VALUES ((SELECT s.id FROM streams s JOIN categories c ON c.id = s.category_id
          WHERE c.name = 'CS2' ORDER BY s.id LIMIT 1),
        (SELECT id FROM viewers WHERE username = 'alikhan'),
        5000, 'ПР9: проверка REFRESH');
SELECT 'до REFRESH' AS moment, category, donations, refreshed_at::timestamp(3) AS refreshed_at
FROM mv_category_stats WHERE category = 'CS2';
REFRESH MATERIALIZED VIEW mv_category_stats;
SELECT 'после REFRESH' AS moment, category, donations, refreshed_at::timestamp(3) AS refreshed_at
FROM mv_category_stats WHERE category = 'CS2';
ROLLBACK;
