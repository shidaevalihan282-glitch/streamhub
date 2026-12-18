#!/bin/bash
# ПР12. Резервное копирование и восстановление базы StreamHub.
# Выполняется на сервере от root; команды PostgreSQL идут от пользователя postgres (вход без пароля, peer).
set -euo pipefail
DB=streaming_platform
NEW=streaming_platform_restore
DIR=/var/backups/streamhub

# ===== Пункт 1. Резервная копия: формат custom (-Fc), имя файла с датой и временем =====
install -d -o postgres -g postgres -m 700 "$DIR"            # папка копий: доступ только у postgres
FILE="$DIR/${DB}_$(date +%F_%H%M).dump"
sudo -u postgres pg_dump -Fc -f "$FILE" "$DB"
ls -lh "$FILE"
# что лежит в копии: таблицы, части таблицы чата, представления, ограничения, права
sudo -u postgres pg_restore -l "$FILE" | grep -E " (TABLE|MATERIALIZED VIEW|VIEW) "

# ===== Пункт 2. Восстановление в новую базу =====
sudo -u postgres dropdb --if-exists "$NEW"
sudo -u postgres createdb -O streamhub "$NEW"                # владелец — тот же, что у рабочей базы
sudo -u postgres pg_restore -d "$NEW" "$FILE"
# одинаковый запрос в обеих базах (pr12_counts.sql)
for db in "$DB" "$NEW"; do
    sudo -u postgres psql -X -d "$db" -f pr12_counts.sql
done
