#!/usr/bin/env bash
# Серверная часть автодеплоя StreamHub. Запускается из deploy.ps1, руками обычно не нужна.
# Использование: bash remote-deploy.sh <папка_с_новыми_файлами>
# Файлы: app.py, translations.py (переводы сайта), requirements.txt, статика.
# Делает: проверку синтаксиса -> резервную копию -> замену файлов -> pip (если поменялся requirements.txt)
#         -> перезапуск -> проверку, что сайт отвечает. Если проверка не прошла, возвращает старую версию.
set -euo pipefail

SRC="${1:?нужна папка с новыми файлами}"
APP=/opt/streamhub
SERVICE=streamhub
KEEP=10                                   # сколько резервных копий хранить
TS=$(date +%Y%m%d-%H%M%S)
BACKUP="$APP/backups/$TS"
HEALTH_URL=http://127.0.0.1:8000/
# файлы сайта в static/ (кроме папок categories, avatars и covers); загрузки пользователей деплой не трогает
STATIC_FILES="hls.min.js default_cover.png icon-180.png icon-192.png icon-512.png"

say() { echo "[deploy] $*"; }

# 1. Проверка синтаксиса до того, как что-то трогать
say "проверка синтаксиса app.py"
"$APP/venv/bin/python" -m py_compile "$SRC/app.py"
[ -f "$SRC/translations.py" ] && "$APP/venv/bin/python" -m py_compile "$SRC/translations.py"

# 2. Если app.py, requirements.txt и статика не изменились — ничего не делаем
changed=0
cmp -s "$SRC/app.py" "$APP/app.py" || changed=1
cmp -s "$SRC/requirements.txt" "$APP/requirements.txt" || changed=1
[ -f "$SRC/translations.py" ] && { cmp -s "$SRC/translations.py" "$APP/translations.py" 2>/dev/null || changed=1; }
if [ -d "$SRC/static" ]; then
  while IFS= read -r -d '' f; do
    rel=${f#"$SRC/"}
    cmp -s "$f" "$APP/$rel" 2>/dev/null || { changed=1; break; }
  done < <(find "$SRC/static" -type f -print0)
fi
if [ "$changed" = 0 ]; then
  say "на сервере уже эта версия, выкладывать нечего"
  rm -rf "$SRC"
  exit 0
fi

# 3. Резервная копия текущей версии (загрузки пользователей не копируем: их деплой не трогает)
say "резервная копия -> $BACKUP"
mkdir -p "$BACKUP"
cp -p "$APP/app.py" "$APP/requirements.txt" "$BACKUP/"
[ -f "$APP/translations.py" ] && cp -p "$APP/translations.py" "$BACKUP/"
[ -d "$APP/static/categories" ] && cp -rp "$APP/static/categories" "$BACKUP/"
for f in $STATIC_FILES; do if [ -f "$APP/static/$f" ]; then cp -p "$APP/static/$f" "$BACKUP/"; fi; done

rollback() {
  say "ОШИБКА: возвращаю версию из $BACKUP"
  cp -p "$BACKUP/app.py" "$BACKUP/requirements.txt" "$APP/"
  [ -f "$BACKUP/translations.py" ] && cp -p "$BACKUP/translations.py" "$APP/"
  [ -d "$BACKUP/categories" ] && cp -rp "$BACKUP/categories/." "$APP/static/categories/"
  for f in $STATIC_FILES; do if [ -f "$BACKUP/$f" ]; then cp -p "$BACKUP/$f" "$APP/static/"; fi; done
  chown -R www-data:www-data "$APP/app.py" "$APP/requirements.txt" "$APP/static"
  systemctl restart "$SERVICE" || true
  sleep 3
  systemctl is-active --quiet "$SERVICE" && say "старая версия снова работает" || say "СЕРВИС НЕ ЗАПУСТИЛСЯ, смотри: journalctl -u $SERVICE -n 50"
  rm -rf "$SRC"
  exit 1
}
trap rollback ERR

# 4. Замена файлов (только код и статика сайта; static/avatars и static/covers не трогаем)
reqs_changed=0
cmp -s "$SRC/requirements.txt" "$APP/requirements.txt" || reqs_changed=1
say "копирую файлы"
cp "$SRC/app.py" "$APP/app.py.new" && mv "$APP/app.py.new" "$APP/app.py"
cp "$SRC/requirements.txt" "$APP/requirements.txt"
[ -f "$SRC/translations.py" ] && cp "$SRC/translations.py" "$APP/translations.py" && chown www-data:www-data "$APP/translations.py"
if [ -d "$SRC/static" ]; then
  mkdir -p "$APP/static/categories"
  [ -d "$SRC/static/categories" ] && cp -r "$SRC/static/categories/." "$APP/static/categories/"
  for f in $STATIC_FILES; do if [ -f "$SRC/static/$f" ]; then cp "$SRC/static/$f" "$APP/static/$f"; fi; done
fi
chown -R www-data:www-data "$APP/app.py" "$APP/requirements.txt" "$APP/static"

# 5. Зависимости, если поменялся requirements.txt
if [ "$reqs_changed" = 1 ]; then
  say "requirements.txt изменился: pip install"
  "$APP/venv/bin/pip" install -q -r "$APP/requirements.txt"
fi

# 6. Перезапуск и проверка
say "перезапуск $SERVICE"
systemctl restart "$SERVICE"
ok=0
for i in $(seq 1 15); do
  sleep 1
  code=$(curl -s -o /dev/null -w '%{http_code}' "$HEALTH_URL" || true)
  if systemctl is-active --quiet "$SERVICE" && [ "$code" = 200 ]; then ok=1; break; fi
done
[ "$ok" = 1 ] || { say "сайт не ответил 200 за 15 секунд (последний код: ${code:-нет})"; false; }

trap - ERR
say "готово: сайт отвечает 200, md5 app.py $(md5sum "$APP/app.py" | cut -c1-32)"

# 7. Уборка: оставляем последние $KEEP копий
ls -1dt "$APP"/backups/*/ 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -rf
rm -rf "$SRC"
