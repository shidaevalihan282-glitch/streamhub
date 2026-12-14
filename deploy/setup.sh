#!/usr/bin/env bash
# Установка StreamHub на Ubuntu/Debian. Запуск из папки проекта:  sudo bash deploy/setup.sh твоя@почта.com
set -euo pipefail
DOMAIN=streamonetaphub.com
EMAIL=${1:?Укажи почту для сертификата: sudo bash deploy/setup.sh you@mail.com}
MTX_VERSION=${MTX_VERSION:-v1.11.3}
APP=/opt/streamhub
[ "$(id -u)" = 0 ] || { echo "Запусти от root (sudo)"; exit 1; }
cd "$(dirname "$0")/.."

echo "== Пакеты"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y nginx postgresql python3-venv python3-pip certbot python3-certbot-nginx ufw curl

echo "== Секреты (/etc/streamhub.env)"
if [ ! -f /etc/streamhub.env ]; then
  cat > /etc/streamhub.env <<ENV
DB_HOST=127.0.0.1
DB_NAME=streaming_platform
DB_USER=streamhub
DB_PASSWORD=$(openssl rand -hex 16)
SECRET_KEY=$(openssl rand -hex 32)
HTTPS=1
ENV
  chmod 600 /etc/streamhub.env
fi
set -a; . /etc/streamhub.env; set +a

echo "== База данных"
sudo -u postgres psql -tc "SELECT 1 FROM pg_roles WHERE rolname='streamhub'" | grep -q 1 || \
  sudo -u postgres psql -c "CREATE ROLE streamhub LOGIN PASSWORD '$DB_PASSWORD'"
sudo -u postgres psql -tc "SELECT 1 FROM pg_database WHERE datname='streaming_platform'" | grep -q 1 || \
  sudo -u postgres createdb -O streamhub streaming_platform
if [ -f streaming_platform.sql ] && [ ! -f $APP/.db_imported ]; then
  echo "   найден streaming_platform.sql, переношу данные"
  PGPASSWORD="$DB_PASSWORD" psql -h 127.0.0.1 -U streamhub -d streaming_platform -f streaming_platform.sql
  mkdir -p $APP && touch $APP/.db_imported
fi

echo "== Сайт"
mkdir -p $APP
cp -a app.py requirements.txt $APP/
if [ -d static ]; then cp -a static $APP/; fi
python3 -m venv $APP/venv
$APP/venv/bin/pip install -q -r $APP/requirements.txt
mkdir -p $APP/static/avatars $APP/static/covers $APP/static/categories
chown -R www-data:www-data $APP
cp deploy/streamhub.service /etc/systemd/system/

echo "== MediaMTX $MTX_VERSION"
case "$(uname -m)" in aarch64|arm64) ARCH=arm64v8 ;; *) ARCH=amd64 ;; esac
mkdir -p /opt/mediamtx
curl -fsSL "https://github.com/bluenviron/mediamtx/releases/download/$MTX_VERSION/mediamtx_${MTX_VERSION}_linux_${ARCH}.tar.gz" | tar -xz -C /opt/mediamtx mediamtx
cp deploy/mediamtx.yml /opt/mediamtx/mediamtx.yml
cp deploy/mediamtx.service /etc/systemd/system/

echo "== Запуск служб"
systemctl daemon-reload
systemctl enable --now postgresql streamhub mediamtx
systemctl restart streamhub mediamtx

echo "== nginx и HTTPS"
cp deploy/nginx-streamhub.conf /etc/nginx/sites-available/streamhub
ln -sf /etc/nginx/sites-available/streamhub /etc/nginx/sites-enabled/streamhub
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
certbot --nginx -d $DOMAIN --redirect --agree-tos -m "$EMAIL" -n

echo "== Файрвол"
SSHP=$(ss -tlnp 2>/dev/null | awk '/sshd/ {n=split($4,a,":"); print a[n]; exit}')
ufw allow "${SSHP:-22}/tcp"
ufw allow 80/tcp; ufw allow 443/tcp; ufw allow 1935/tcp; ufw allow 8189
ufw --force enable

echo
echo "Готово: https://$DOMAIN"
echo "OBS: сервер rtmp://$DOMAIN, ключ потока берётся в Студии на сайте."
