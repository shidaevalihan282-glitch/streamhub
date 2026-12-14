# Выкладка StreamHub на сервер (streamonetaphub.com)

1. **DNS.** В панели домена создай A-запись `streamonetaphub.com` на IP сервера. Подожди 5-30 минут.
2. **Перенос данных (по желанию).** На своём компьютере сделай дамп базы:
   `pg_dump -U postgres --no-owner --no-privileges streaming_platform > streaming_platform.sql`
   и положи файл в корень проекта. Без него на сервере будет чистая база.
3. **Загрузи проект** на сервер (например `scp -r папка_проекта root@IP:/root/streamhub`).
   В корне должны лежать `app.py`, `translations.py`, `requirements.txt`, `static/`, `deploy/`.
4. **Запусти установку** (Ubuntu или Debian):
   `cd /root/streamhub && sudo bash deploy/setup.sh твоя@почта.com`
5. **Файрвол хостера.** Если у провайдера есть свой файрвол, открой TCP 80, 443, 1935 и TCP+UDP 8189.
6. **OBS.** Сервер `rtmp://streamonetaphub.com`, ключ потока бери в Студии. Теперь он длиннее, потому что содержит секретную часть.

**Обновление сайта (автодеплой).** После правок `app.py` или `translations.py` (переводы EN/KZ) запусти в папке проекта `.\deploy.ps1`.
Скрипт проверит синтаксис, сделает копию текущей версии в `/opt/streamhub/backups/<дата>/` (хранятся последние 10),
заменит код и статику, перезапустит сайт и проверит, что он отвечает. Если сайт не поднялся, прошлая версия вернётся сама.
`.\deploy.ps1 -NoStatic` выкладывает только код. Загрузки пользователей (`static/avatars`, `static/covers`) и база не трогаются.

Полезно: `journalctl -u streamhub -f` (логи сайта), `journalctl -u mediamtx -f` (логи видео),
`systemctl restart streamhub` (перезапуск после обновления `app.py`).
