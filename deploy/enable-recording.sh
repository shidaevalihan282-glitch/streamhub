#!/bin/bash
# Включает запись эфиров на уже работающем сервере.
# Запуск (на сервере, из папки, куда положены app.py, mediamtx.yml и этот файл): bash enable-recording.sh
set -e
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "Запусти от root"; exit 1; }
for f in app.py mediamtx.yml; do [ -f "$f" ] || { echo "Нет файла $f рядом со скриптом"; exit 1; }; done

echo "== Копии старых файлов"
cp /opt/mediamtx/mediamtx.yml /opt/mediamtx/mediamtx.yml.bak
cp /opt/streamhub/app.py /opt/streamhub/app.py.bak

echo "== Новые файлы"
mkdir -p /opt/mediamtx/recordings
cp mediamtx.yml /opt/mediamtx/mediamtx.yml
cp app.py /opt/streamhub/app.py
chown www-data:www-data /opt/streamhub/app.py

echo "== nginx: адрес /rec/ без буферизации"
NGX=/etc/nginx/sites-available/streamhub
if grep -q "location /rec/" "$NGX"; then
  echo "уже есть, пропускаю"
else
  cp "$NGX" "$NGX.bak"
  python3 - "$NGX" <<'PY'
import sys
p = sys.argv[1]
s = open(p, encoding="utf-8").read()
blk = ("    location /rec/ {\n        proxy_pass http://127.0.0.1:8000;\n"
       "        proxy_buffering off;\n        proxy_read_timeout 600s;\n    }\n\n")
key = "    location /hls/ {"
if key not in s:
    sys.exit("в конфиге nginx не нашёл блок location /hls/, добавь /rec/ вручную")
open(p, "w", encoding="utf-8").write(s.replace(key, blk + key))
PY
fi
nginx -t
systemctl reload nginx

echo "== Перезапуск (текущий эфир, если он идёт, оборвётся)"
systemctl restart mediamtx
sleep 3
if ! systemctl is-active --quiet mediamtx; then
  echo "MediaMTX не запустился, возвращаю старый конфиг. Причина:"
  journalctl -u mediamtx -n 15 --no-pager
  cp /opt/mediamtx/mediamtx.yml.bak /opt/mediamtx/mediamtx.yml
  systemctl restart mediamtx
  exit 1
fi
systemctl restart streamhub
sleep 2
systemctl is-active streamhub mediamtx
echo "Сервер воспроизведения:"
curl -s -o /dev/null -w "  http %{http_code}\n" "http://127.0.0.1:9996/list?path=streamer_1" || true
echo "Готово. Свободно на диске:"; df -h / | tail -1
