-- ПР10. Партиционирование таблиц. Проект StreamHub (PostgreSQL).
-- Таблица chat_messages (сообщения чата) разделена на части по месяцу отправки (sent_at).
-- На сайте её переводит в разделённую миграция CHAT_PARTITIONED из app.py при запуске,
-- а части на текущий и следующий месяц сайт создаёт сам (CHAT_NEXT_PARTS).
-- Все тестовые изменения ниже делаются внутри BEGIN ... ROLLBACK: данные сайта не меняются.


-- ===================== Пункт 1. Таблица, разделённая по дате =====================
-- 1а. Создание (на сайте уже выполнено миграцией, здесь тот же код без цикла):
/*
CREATE TABLE chat_messages (
    id        INT          NOT NULL DEFAULT nextval('chat_messages_id_seq'),
    stream_id INT          NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
    viewer_id INT          NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
    text      VARCHAR(300) NOT NULL,
    sent_at   TIMESTAMP    NOT NULL DEFAULT NOW(),
    deleted   BOOLEAN      NOT NULL DEFAULT FALSE,
    PRIMARY KEY (id, sent_at)
) PARTITION BY RANGE (sent_at);

CREATE TABLE chat_messages_2026_11 PARTITION OF chat_messages
    FOR VALUES FROM ('2026-11-01') TO ('2026-12-01');
CREATE TABLE chat_messages_2026_12 PARTITION OF chat_messages
    FOR VALUES FROM ('2026-12-01') TO ('2027-01-01');
CREATE TABLE chat_messages_2027_01 PARTITION OF chat_messages
    FOR VALUES FROM ('2027-01-01') TO ('2027-02-01');
*/

-- 1б. Части таблицы и их границы
SELECT c.relname                            AS part,
       pg_get_expr(c.relpartbound, c.oid)   AS bounds
FROM pg_inherits i
JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = 'chat_messages'::regclass
ORDER BY c.relname;

-- 1в. INSERT строк в каждую часть: база сама кладёт строку в часть её месяца
BEGIN;
INSERT INTO chat_messages (stream_id, viewer_id, text, sent_at) VALUES
    (2, 2, 'ПР10: сообщение в ноябре', '2026-11-28 20:00'),
    (2, 2, 'ПР10: сообщение в декабре', '2026-12-02 12:00')
RETURNING id, sent_at, tableoid::regclass AS part;

SELECT tableoid::regclass                    AS part,
       COUNT(*)                              AS messages,
       MIN(sent_at)::timestamp(0)            AS first_msg,
       MAX(sent_at)::timestamp(0)            AS last_msg
FROM chat_messages
GROUP BY tableoid
ORDER BY part;
ROLLBACK;


-- ===================== Пункт 2. Запрос читает только нужную часть =====================
-- 2а. Условие по дате: только декабрь. В плане одна часть — chat_messages_2026_12
EXPLAIN
SELECT id, stream_id, text, sent_at
FROM chat_messages
WHERE sent_at >= '2026-12-01' AND sent_at < '2027-01-01';

-- 2б. Для сравнения: без условия по дате база читает все части
EXPLAIN
SELECT id, stream_id, text, sent_at
FROM chat_messages;


-- ===================== Пункт 3. Новая часть и отсоединение старой =====================
BEGIN;
-- сообщение в ноябре, чтобы в старой части были данные
INSERT INTO chat_messages (stream_id, viewer_id, text, sent_at)
VALUES (2, 2, 'ПР10: старое сообщение', '2026-11-28 20:00');

-- 3а. Новая часть на февраль 2027
CREATE TABLE chat_messages_2027_02 PARTITION OF chat_messages
    FOR VALUES FROM ('2027-02-01') TO ('2027-03-01');

-- 3б. Отсоединяем ноябрь 2026: он перестаёт быть частью чата, но остаётся отдельной таблицей (архив)
ALTER TABLE chat_messages DETACH PARTITION chat_messages_2026_11;

-- 3в. Какие части остались
SELECT c.relname                            AS part,
       pg_get_expr(c.relpartbound, c.oid)   AS bounds
FROM pg_inherits i
JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = 'chat_messages'::regclass
ORDER BY c.relname;

-- 3г. Ноябрьские сообщения: в чате сайта их нет, в архивной таблице они есть
SELECT 'chat_messages (сайт)' AS source, COUNT(*) AS november
FROM chat_messages WHERE sent_at < '2026-12-01'
UNION ALL
SELECT 'chat_messages_2026_11 (архив)', COUNT(*)
FROM chat_messages_2026_11;
ROLLBACK;


-- ===================== Запрос сайта в работе: чат эфира «strim» (/stream/2) =====================
-- api_chat() в app.py берёт сообщения только между началом и концом эфира.
-- Эфир шёл с 25 ноября по 3 декабря, поэтому база читает две части: ноябрь и декабрь, январь пропускает.
SELECT id, started_at, ended_at, title FROM streams WHERE id = 2;

SELECT m.id, m.sent_at::timestamp(0) AS sent_at, v.username, m.text
FROM chat_messages m
JOIN viewers v ON v.id = m.viewer_id
WHERE m.stream_id = 2
  AND m.sent_at BETWEEN '2026-11-25 01:19:49.37378' AND '2026-12-03 05:03:08.360842'
  AND NOT m.deleted
ORDER BY m.id DESC
LIMIT 300;

EXPLAIN
SELECT m.id, m.sent_at, v.username, m.text
FROM chat_messages m
JOIN viewers v ON v.id = m.viewer_id
WHERE m.stream_id = 2
  AND m.sent_at BETWEEN '2026-11-25 01:19:49.37378' AND '2026-12-03 05:03:08.360842'
  AND NOT m.deleted
ORDER BY m.id DESC
LIMIT 300;
