-- ПР11. Безопасность и целостность данных. Проект StreamHub (PostgreSQL).
-- Пункты 1 и 2: ограничения и внешние ключи. Выполнять от владельца таблиц (пользователь сайта streamhub).
-- На сайте эти ограничения добавляет setup() из app.py (CONSTRAINTS, NOT_NULL, FK_CATEGORY).
-- Здесь каждое пересоздаётся в одной транзакции: повторный запуск файла ничего не ломает.
-- Неверные INSERT/UPDATE падают с ошибкой и ничего не меняют; проверка CASCADE откатывается через ROLLBACK.


-- ===================== Пункт 1. Ограничения не пускают неверные данные =====================
-- 1а. ALTER TABLE … ADD CONSTRAINT: CHECK, UNIQUE и NOT NULL
BEGIN;
-- ник: 3–25 символов, буквы, цифры, точка, дефис, подчёркивание (ник стоит в адресе канала /u/<ник>)
ALTER TABLE viewers DROP CONSTRAINT IF EXISTS viewers_username_format,
    ADD CONSTRAINT viewers_username_format
    CHECK (username ~ '^[A-Za-z0-9_.А-Яа-яЁёӘәҒғҚқҢңӨөҰұҮүҺһІі-]{3,25}$');
ALTER TABLE streamers DROP CONSTRAINT IF EXISTS streamers_nickname_format,
    ADD CONSTRAINT streamers_nickname_format
    CHECK (nickname ~ '^[A-Za-z0-9_.А-Яа-яЁёӘәҒғҚқҢңӨөҰұҮүҺһІі-]{3,25}$');
-- эфир не может закончиться раньше, чем начался; счётчики не бывают отрицательными
ALTER TABLE streams DROP CONSTRAINT IF EXISTS streams_time_order,
    ADD CONSTRAINT streams_time_order CHECK (ended_at IS NULL OR ended_at >= started_at);
ALTER TABLE streams DROP CONSTRAINT IF EXISTS streams_counters,
    ADD CONSTRAINT streams_counters CHECK (peak_viewers >= 0 AND views >= 0);
-- медленный режим 0–120 сек, «только подписчики» 0–129600 мин (90 дней)
ALTER TABLE streamers DROP CONSTRAINT IF EXISTS streamers_chat_modes,
    ADD CONSTRAINT streamers_chat_modes CHECK (slow_mode BETWEEN 0 AND 120 AND
        (followers_only IS NULL OR followers_only BETWEEN 0 AND 129600));
-- донат: больше нуля (было с начала проекта) и не больше 1 000 000
ALTER TABLE donations DROP CONSTRAINT IF EXISTS donations_amount_max,
    ADD CONSTRAINT donations_amount_max CHECK (amount <= 1000000);
-- в одном опросе варианты ответа не повторяются
ALTER TABLE poll_options DROP CONSTRAINT IF EXISTS poll_options_text_uq,
    ADD CONSTRAINT poll_options_text_uq UNIQUE (poll_id, text);
-- пустого времени и счётчиков быть не может
ALTER TABLE donations ALTER COLUMN created_at   SET NOT NULL;
ALTER TABLE follows   ALTER COLUMN followed_at  SET NOT NULL;
ALTER TABLE streams   ALTER COLUMN peak_viewers SET NOT NULL,
                      ALTER COLUMN views        SET NOT NULL;
COMMIT;

-- 1б. Ограничения проекта в базе
SELECT conrelid::regclass AS "table", conname AS name,
       CASE contype WHEN 'c' THEN 'CHECK' WHEN 'u' THEN 'UNIQUE' END AS type,
       pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE connamespace = 'public'::regnamespace AND contype IN ('c', 'u')
  AND conrelid::regclass::text IN ('viewers', 'streamers', 'streams', 'donations', 'poll_options')
ORDER BY 1, 2;

-- 1в. Неверные данные: каждая команда падает с ошибкой, в таблицы ничего не попадает
INSERT INTO viewers (username, password_hash) VALUES ('ali khan', 'x');            -- пробел в нике
INSERT INTO viewers (username, password_hash) VALUES ('alikhan', 'x');             -- ник занят
INSERT INTO donations (stream_id, viewer_id, amount) VALUES (2, 2, 5000000);       -- больше 1 000 000
INSERT INTO donations (stream_id, viewer_id, amount) VALUES (2, 2, -100);          -- меньше нуля
INSERT INTO donations (stream_id, viewer_id, amount, created_at) VALUES (2, 2, 100, NULL);  -- пустое время
UPDATE streams SET ended_at = started_at - INTERVAL '1 hour' WHERE id = 2;         -- конец раньше начала
UPDATE streamers SET slow_mode = 999 WHERE nickname = 'alikhan';                   -- медленный режим 999 сек

-- опрос с двумя одинаковыми вариантами (в транзакции)
BEGIN;
INSERT INTO polls (stream_id, question, ends_at) VALUES (2, 'ПР11: кто победит?', NOW() + INTERVAL '2 minutes');
INSERT INTO poll_options (poll_id, text) VALUES (currval('polls_id_seq'), 'Да'), (currval('polls_id_seq'), 'Да');
ROLLBACK;


-- ===================== Пункт 2. Внешние ключи и ON DELETE =====================
-- 2а. Категорию, у которой есть эфиры, удалить нельзя: ON DELETE RESTRICT
ALTER TABLE streams
    DROP CONSTRAINT IF EXISTS streams_category_id_fkey,
    ADD CONSTRAINT streams_category_id_fkey FOREIGN KEY (category_id)
        REFERENCES categories(id) ON DELETE RESTRICT;

-- 2б. Внешние ключи эфира и доната: что происходит при удалении
SELECT conrelid::regclass AS "table", conname AS name,
       CASE confdeltype WHEN 'r' THEN 'RESTRICT' WHEN 'c' THEN 'CASCADE'
                        WHEN 'n' THEN 'SET NULL' WHEN 'a' THEN 'NO ACTION' END AS on_delete,
       pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE contype = 'f'
  AND conname IN ('streams_category_id_fkey', 'streams_streamer_id_fkey', 'donations_stream_id_fkey',
                  'donations_viewer_id_fkey', 'feedback_viewer_id_fkey')
ORDER BY 1, 2;

-- 2в. Ссылка на несуществующую строку: эфира 999999 нет
INSERT INTO donations (stream_id, viewer_id, amount) VALUES (999999, 2, 100);
INSERT INTO streams (streamer_id, category_id, title, started_at) VALUES (2, 999999, 'ПР11: эфир без категории', NOW());

-- 2г. Удаление строки, на которую ссылаются эфиры: категория CS2
SELECT c.id, c.name, COUNT(s.id) AS streams FROM categories c JOIN streams s ON s.category_id = c.id
WHERE c.name = 'CS2' GROUP BY c.id, c.name;
DELETE FROM categories WHERE name = 'CS2';

-- 2д. Для сравнения ON DELETE CASCADE: удаление эфира уносит его донаты и сообщения чата (в транзакции)
BEGIN;
SELECT (SELECT COUNT(*) FROM donations     WHERE stream_id = 2) AS donations,
       (SELECT COUNT(*) FROM chat_messages WHERE stream_id = 2) AS chat;
DELETE FROM streams WHERE id = 2;
SELECT (SELECT COUNT(*) FROM donations     WHERE stream_id = 2) AS donations,
       (SELECT COUNT(*) FROM chat_messages WHERE stream_id = 2) AS chat;
ROLLBACK;
