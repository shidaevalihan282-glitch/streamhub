-- ПР11. Пункт 3. Роль приложения с правами только на нужные таблицы.
-- Выполнять от администратора СУБД (postgres). Сайт подключается к базе этой ролью, а не владельцем таблиц.
-- На сервере роль уже создана; её пароль хранится только в /etc/streamhub.env (в отчёте скрыт).

-- 3а. Роль, которой можно войти в базу
CREATE ROLE streamhub_app LOGIN PASSWORD '********';
GRANT CONNECT ON DATABASE streaming_platform TO streamhub_app;

-- 3б. Права (те же команды выполняет setup() из app.py при каждом запуске сайта, APP_GRANTS).
-- Сначала забираем всё, потом выдаём только нужное: так не остаётся лишних прав от прошлых версий.
BEGIN;
REVOKE ALL ON ALL TABLES    IN SCHEMA public FROM streamhub_app;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM streamhub_app;
REVOKE ALL ON FUNCTION chat_make_parts(), refresh_category_stats() FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO streamhub_app;
GRANT SELECT, INSERT, UPDATE         ON viewers, streamers, streams, chat_messages, polls, reports, ban_appeals TO streamhub_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON watchers, chat_bans, notifications TO streamhub_app;
GRANT SELECT, INSERT, DELETE         ON follows, moderators TO streamhub_app;
GRANT SELECT, INSERT                 ON donations, poll_options, poll_votes, feedback TO streamhub_app;
GRANT SELECT                         ON categories, v_donation_feed, mv_category_stats TO streamhub_app;
GRANT SELECT, UPDATE                 ON v_channel_settings TO streamhub_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO streamhub_app;
GRANT EXECUTE ON FUNCTION chat_make_parts(), refresh_category_stats() TO streamhub_app;
COMMIT;

-- 3в. Что роли разрешено (по таблицам)
SELECT table_name, string_agg(privilege_type, ', ' ORDER BY privilege_type) AS privileges
FROM information_schema.role_table_grants
WHERE grantee = 'streamhub_app'
GROUP BY table_name
ORDER BY privileges, table_name;

-- 3г. Сайт сейчас подключён к базе этой ролью
SELECT usename, client_addr, COUNT(*) AS connections
FROM pg_stat_activity
WHERE datname = current_database() AND usename IS NOT NULL
GROUP BY usename, client_addr
ORDER BY usename;

-- 3д. Запросы под ролью приложения
SET ROLE streamhub_app;
SELECT current_user;

-- разрешено: читать и добавлять то, что нужно сайту
SELECT created_at::timestamp(0) AS created_at, donor, amount, stream_title
FROM v_donation_feed ORDER BY created_at DESC LIMIT 3;
BEGIN;
INSERT INTO feedback (viewer_id, rating, text) VALUES (2, 5, 'ПР11: проверка роли') RETURNING id, rating, text;
ROLLBACK;

-- запрещено: менять деньги, удалять аккаунты, менять структуру базы
UPDATE donations SET amount = 1 WHERE id = 1;
DELETE FROM viewers WHERE username = 'alikhan';
DROP TABLE donations;
CREATE TABLE hack (id INT);
RESET ROLE;
