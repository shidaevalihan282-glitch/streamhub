-- ПМ01. Практическая работа №9. Пункт 4: роль, которая может только читать представление.
-- Выполняется от администратора СУБД (postgres): создавать роли может только он.

-- 4а. Роль для отчётов: без входа (NOLOGIN), без прав на таблицы.
CREATE ROLE streamhub_reader NOLOGIN;

-- 4б. Разрешаем видеть схему и только читать два представления: ленту донатов и настройки каналов.
GRANT USAGE ON SCHEMA public TO streamhub_reader;
GRANT SELECT ON v_donation_feed, v_channel_settings TO streamhub_reader;

-- 4в. Какие права есть у роли:
SELECT grantee, table_name, privilege_type
FROM information_schema.role_table_grants
WHERE grantee = 'streamhub_reader';

-- 4г. Проверка: переключаемся на роль.
SET ROLE streamhub_reader;

-- Представление читается:
SELECT created_at::timestamp(0) AS created_at, donor, amount, stream_title
FROM v_donation_feed ORDER BY created_at DESC LIMIT 3;

-- Таблицы с почтами и хэшами паролей — нет:
SELECT username, email FROM viewers LIMIT 1;
SELECT * FROM donations LIMIT 1;

-- Изменять представление тоже нельзя, у роли право только на SELECT
-- (v_channel_settings обновляемое: владелец таблиц через него UPDATE делает, а эта роль — нет):
UPDATE v_channel_settings SET slow_mode = 0 WHERE id = 2;

RESET ROLE;
