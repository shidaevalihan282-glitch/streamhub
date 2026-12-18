import hashlib
import hmac
import json
import os
import random
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import psycopg2
import psycopg2.extras
import psycopg2.pool
from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from jinja2 import DictLoader
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

# настройки берутся из переменных окружения (на сервере их задаёт /etc/streamhub.env),
# значения по умолчанию подходят для запуска на своём компьютере
DB = dict(host=os.environ.get("DB_HOST", "localhost"), port=int(os.environ.get("DB_PORT", 5432)),
          dbname=os.environ.get("DB_NAME", "streaming_platform"),
          user=os.environ.get("DB_USER", "postgres"), password=os.environ.get("DB_PASSWORD", ""))  # пароль только из окружения, в коде его нет

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "streamhub-secret-key")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # за nginx
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=os.environ.get("HTTPS") == "1")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # картинки до 5 МБ
COVERS = os.path.join(app.root_path, "static", "covers")
os.makedirs(COVERS, exist_ok=True)
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
UPLOADS = os.path.join(app.root_path, "static", "avatars")
os.makedirs(UPLOADS, exist_ok=True)
CAT_COVERS = {"IRL": "irl.jpg", "Dota 2": "dota2.jpg", "CS2": "cs2.jpg",
              "Apex Legends": "apex.jpg", "GTA V": "gta5.jpg", "Fortnite": "fortnite.jpg"}
# остальные обложки: фото с Unsplash (прямые ссылки, нужен интернет); при желании замените на файл в static/categories/
_UNS = "https://images.unsplash.com/%s?w=600&h=800&fit=crop&q=80&fm=jpg"
CAT_COVERS.update({
    "Just Chatting": _UNS % "photo-1511671782779-c97d3d27a1d4",
    "Музыка": _UNS % "photo-1470229722913-7c0e2dbbafd3",
    "Программирование": _UNS % "photo-1498050108023-c5249f4df085",
    "Мобильные игры": _UNS % "photo-1564049489314-60d154ff107d",
    "Шахматы": _UNS % "photo-1529699211952-734e80c4d42b",
    "Творчество": _UNS % "photo-1541753866388-0b3c701627d3",
    "Кулинария": _UNS % "photo-1528712306091-ed0763094c98",
    "Спорт": _UNS % "photo-1431324155629-1a6deb1dec8d",
    "Путешествия": _UNS % "photo-1500835556837-99ac94a94552",
    "Танцы": _UNS % "photo-1547153760-18fc86324498",
    "Minecraft": _UNS % "photo-1524685794168-52985e79c1f8",
    "Roblox": _UNS % "photo-1634580285846-374f22b48c7d",
    "Valorant": _UNS % "photo-1534423861386-85a16f5d13fd",
    "League of Legends": _UNS % "photo-1542751371-adc38448a05e",
})
CAT_ICONS = {"Minecraft": "⛏️", "Just Chatting": "💬", "Музыка": "🎵", "Программирование": "💻",
             "Valorant": "🎯", "League of Legends": "⚔️", "Roblox": "🧱", "Мобильные игры": "📱",
             "Шахматы": "♟️", "Творчество": "🎨", "Кулинария": "🍳", "Спорт": "⚽",
             "Путешествия": "✈️", "Танцы": "💃"}
# ---------- языки сайта: русский (исходный текст), английский, казахский ----------
# Тексты сайта написаны по-русски; перевод ищется в translations.py по русской строке.
# Нет перевода: показывается русский текст, сайт не ломается.
try:
    from translations import TR
except ImportError:
    TR = {}
LANGS = {"ru": "Русский", "en": "English", "kk": "Қазақша"}
# админы задаются номером аккаунта (viewers.id), а не ником: ник можно сменить или подделать регистром
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "2").split(",") if x.strip().isdigit()}  # 2 = alikhan


def cur_lang():
    try:
        return g.lang
    except (AttributeError, RuntimeError):
        return "ru"


def T(text, /, **kw):
    """Перевод строки на язык посетителя. kw подставляются в {имя}."""
    lang = cur_lang()
    if lang != "ru":
        text = TR.get(lang, {}).get(text, text)
    return text.format(**kw) if kw else text


# переводы для текста уведомлений, который уже лежит в базе по-русски
NOTIF_RE = [(re.compile(r"^(.+) начал стрим: (.*)$", re.S), "{0} начал стрим: {1}"),
            (re.compile(r"^(.+) задонатил (.+) ₸$", re.S), "{0} задонатил {1} ₸"),
            (re.compile(r"^(.+) теперь следит за каналом$", re.S), "{0} теперь следит за каналом"),
            (re.compile(r"^Твоё обжалование на канале (.+) принято, бан снят$", re.S), "Твоё обжалование на канале {0} принято, бан снят"),
            (re.compile(r"^Твоё обжалование на канале (.+) отклонено$", re.S), "Твоё обжалование на канале {0} отклонено"),
            (re.compile(r"^(.+) обжалует бан в твоём чате$", re.S), "{0} обжалует бан в твоём чате"),
            (re.compile(r"^Жалоба №(\d+) рассмотрена: (.+)$", re.S), "Жалоба №{0} рассмотрена: {1}")]


def notif_text(text):
    if cur_lang() == "ru" or not text:
        return text
    for rx, key in NOTIF_RE:
        m = rx.match(text)
        if m:
            parts = [T(p) for p in m.groups()] if key.startswith("Жалоба") else list(m.groups())
            return T(key).format(*parts)
    return T(text)


THEMES = {  # ключ: (название, акцент, фон) для превью-кружка
    "dark": ("Тёмная", "#9147ff", "#0e0e10"), "light": ("Светлая", "#9147ff", "#f7f7f8"),
    "amoled": ("AMOLED", "#9147ff", "#000000"), "midnight": ("Полночь", "#4c8dff", "#0b1020"),
    "forest": ("Лес", "#2fc27a", "#0d1410"), "sunset": ("Закат", "#ff6a3d", "#140f12")}


_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    """Пул соединений: на каждый запрос не открываем новое подключение к PostgreSQL."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = psycopg2.pool.ThreadedConnectionPool(1, int(os.environ.get("DB_POOL", 12)), **DB)
    return _pool


def _reset_pool():
    """Соединения умерли (например, перезапустили PostgreSQL): пересоздаём пул."""
    global _pool
    with _pool_lock:
        old, _pool = _pool, None
    try:
        if old is not None:
            old.closeall()
    except Exception:
        pass


def _checkout():
    p = _get_pool()
    try:
        return p.getconn(), p
    except psycopg2.pool.PoolError:  # все соединения заняты: открываем отдельное
        return psycopg2.connect(**DB), None


def _checkin(c, p, broken=False):
    try:
        if p is not None and not broken:
            p.putconn(c)
        else:
            c.close()
    except Exception:
        try:
            c.close()
        except Exception:
            pass


def q(sql, params=(), one=False):
    """Один запрос. Коммит при успехе, откат при ошибке. Соединение берётся из пула.
    Если соединение оборвалось, один раз повторяем запрос на новом."""
    for attempt in (1, 2):
        c = p = None
        broken = False
        try:
            c, p = _checkout()
            with c, c.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                if cur.description:
                    rows = cur.fetchall()
                    return (rows[0] if rows else None) if one else rows
                return None
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            broken = True
            if attempt == 2:
                raise
            _reset_pool()
        finally:
            if c is not None:
                _checkin(c, p, broken)


@contextmanager
def tx():
    """Несколько запросов в одной транзакции: либо всё, либо ничего."""
    c, p = _checkout()
    broken = False
    try:
        with c, c.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        broken = True
        raise
    finally:
        _checkin(c, p, broken)


# ---------- ПР9: представления (VIEW) ----------
# 1. Лента донатов: донат + кто задонатил + эфир + стример. Соединение четырёх таблиц спрятано в представлении.
V_DONATION_FEED = """
CREATE OR REPLACE VIEW v_donation_feed AS
SELECT d.id, d.created_at, d.amount, d.message,
       v.id  AS viewer_id,   v.username  AS donor,
       s.id  AS stream_id,   s.title     AS stream_title,
       st.id AS streamer_id, st.nickname AS streamer
FROM donations d
JOIN viewers   v  ON v.id  = d.viewer_id
JOIN streams   s  ON s.id  = d.stream_id
JOIN streamers st ON st.id = s.streamer_id"""

# 2. Настройки канала: одна таблица streamers без пароля и ключа потока. Через неё можно делать UPDATE.
V_CHANNEL_SETTINGS = """
CREATE OR REPLACE VIEW v_channel_settings AS
SELECT id, nickname, bio, slow_mode, followers_only
FROM streamers"""

# 3. Статистика категорий с сохранённым результатом: считается при REFRESH, а читается мгновенно.
MV_CATEGORY_STATS = """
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
GROUP BY c.id, c.name"""


# ---------- ПР10: партиционирование ----------
# Сообщения чата — самая быстрорастущая таблица: каждое сообщение каждого эфира. Делим её на части
# по месяцу отправки (sent_at). Запрос чата эфира читает только месяцы этого эфира, а старый месяц
# можно отсоединить (DETACH PARTITION) и унести в архив, не трогая остальной чат.
# Перевод старой обычной таблицы в разделённую: один раз, в одной транзакции, данные переносятся.
CHAT_PARTITIONED = """
DO $$
DECLARE
    m    date;
    stop date := (date_trunc('month', LOCALTIMESTAMP) + INTERVAL '1 month')::date;
BEGIN
    IF (SELECT relkind FROM pg_class WHERE oid = 'chat_messages'::regclass) = 'p' THEN
        RETURN;  -- таблица уже разделена на части
    END IF;
    ALTER TABLE chat_messages RENAME TO chat_messages_old;
    ALTER INDEX IF EXISTS chat_messages_pkey RENAME TO chat_messages_old_pkey;
    ALTER SEQUENCE chat_messages_id_seq OWNED BY NONE;

    CREATE TABLE chat_messages (
        id        INT          NOT NULL DEFAULT nextval('chat_messages_id_seq'),
        stream_id INT          NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
        viewer_id INT          NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
        text      VARCHAR(300) NOT NULL,
        sent_at   TIMESTAMP    NOT NULL DEFAULT NOW(),
        deleted   BOOLEAN      NOT NULL DEFAULT FALSE,
        PRIMARY KEY (id, sent_at)          -- ключ раздела обязан входить в первичный ключ
    ) PARTITION BY RANGE (sent_at);

    -- часть на каждый месяц: от первого эфира (или самого старого сообщения) до следующего месяца
    m := date_trunc('month', LEAST((SELECT MIN(started_at) FROM streams),
                                   (SELECT MIN(sent_at) FROM chat_messages_old),
                                   LOCALTIMESTAMP))::date;
    WHILE m <= stop LOOP
        EXECUTE 'CREATE TABLE chat_messages_' || to_char(m, 'YYYY_MM') || ' PARTITION OF chat_messages'
             || ' FOR VALUES FROM (' || quote_literal(m) || ') TO ('
             || quote_literal((m + INTERVAL '1 month')::date) || ')';
        m := (m + INTERVAL '1 month')::date;
    END LOOP;

    INSERT INTO chat_messages (id, stream_id, viewer_id, text, sent_at, deleted)
    SELECT id, stream_id, viewer_id, text, COALESCE(sent_at, LOCALTIMESTAMP), deleted
    FROM chat_messages_old;
    DROP TABLE chat_messages_old;
    ALTER SEQUENCE chat_messages_id_seq OWNED BY chat_messages.id;
    CREATE INDEX chat_stream_idx    ON chat_messages (stream_id, sent_at DESC);
    CREATE INDEX chat_stream_id_idx ON chat_messages (stream_id, id);
END $$"""

# Части на текущий и следующий месяц. Сайт создаёт их заранее, чтобы INSERT всегда нашёл свою часть.
# ПР11: это функция SECURITY DEFINER: она выполняется с правами владельца таблиц, поэтому роль
# приложения может создать часть, не имея права CREATE TABLE.
CHAT_PARTS_FN = """
CREATE OR REPLACE FUNCTION chat_make_parts() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE m date := date_trunc('month', LOCALTIMESTAMP)::date;
BEGIN
    FOR i IN 1..2 LOOP
        IF to_regclass('chat_messages_' || to_char(m, 'YYYY_MM')) IS NULL THEN
            EXECUTE 'CREATE TABLE chat_messages_' || to_char(m, 'YYYY_MM') || ' PARTITION OF chat_messages'
                 || ' FOR VALUES FROM (' || quote_literal(m) || ') TO ('
                 || quote_literal((m + INTERVAL '1 month')::date) || ')';
        END IF;
        m := (m + INTERVAL '1 month')::date;
    END LOOP;
END $$"""
_chat_parts_month = None


def ensure_chat_parts():
    """Раз в месяц (на каждый процесс сайта) проверяем, что части чата на этот и следующий месяц есть."""
    global _chat_parts_month
    month = datetime.now().strftime("%Y-%m")
    if _chat_parts_month == month:
        return
    try:
        q("SELECT chat_make_parts()")
        _chat_parts_month = month
    except psycopg2.Error as e:  # два процесса создали одну часть одновременно: следующий вызов проверит снова
        print("CHAT PARTITIONS WARNING:", str(e).splitlines()[0], file=sys.stderr)


# ---------- ПР11: целостность и безопасность ----------
# Ник: 3–25 символов, буквы (латиница, кириллица, казахские), цифры, точка, дефис, подчёркивание.
# Без пробелов и спецсимволов: ник стоит в адресе канала /u/<ник>.
NICK_RE = "^[A-Za-z0-9_.А-Яа-яЁёӘәҒғҚқҢңӨөҰұҮүҺһІі-]{3,25}$"
NICK_RULE = "Ник: от 3 до 25 символов — буквы, цифры, точка, дефис или _, без пробелов"
# ограничения: (таблица, имя, условие). ALTER TABLE … ADD CONSTRAINT выполняется, если такого ещё нет
CONSTRAINTS = (
    ("viewers",      "viewers_username_format",   f"CHECK (username ~ '{NICK_RE}')"),
    ("streamers",    "streamers_nickname_format", f"CHECK (nickname ~ '{NICK_RE}')"),
    ("streams",      "streams_time_order",        "CHECK (ended_at IS NULL OR ended_at >= started_at)"),
    ("streams",      "streams_counters",          "CHECK (peak_viewers >= 0 AND views >= 0)"),
    ("streamers",    "streamers_chat_modes",      "CHECK (slow_mode BETWEEN 0 AND 120 AND "
                                                  "(followers_only IS NULL OR followers_only BETWEEN 0 AND 129600))"),
    ("donations",    "donations_amount_max",      "CHECK (amount <= 1000000)"),
    ("poll_options", "poll_options_text_uq",      "UNIQUE (poll_id, text)"),
)
# столбцы, где пустого значения быть не может
NOT_NULL = (("donations", "created_at"), ("follows", "followed_at"), ("streams", "peak_viewers"), ("streams", "views"))
# эфир нельзя оставить без категории: категорию с эфирами удалить нельзя (RESTRICT)
FK_CATEGORY = """ALTER TABLE streams
    DROP CONSTRAINT IF EXISTS streams_category_id_fkey,
    ADD CONSTRAINT streams_category_id_fkey FOREIGN KEY (category_id)
        REFERENCES categories(id) ON DELETE RESTRICT"""
# пересчёт статистики категорий: REFRESH может только владелец, поэтому тоже функция SECURITY DEFINER
REFRESH_FN = """
CREATE OR REPLACE FUNCTION refresh_category_stats() RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    REFRESH MATERIALIZED VIEW CONCURRENTLY mv_category_stats
$$"""
# Роль приложения: сайт подключается ею, а не владельцем таблиц. Только нужные права на нужные
# таблицы: донаты нельзя менять и удалять, аккаунты и эфиры нельзя удалять, DDL запрещён.
APP_ROLE = os.environ.get("DB_APP_ROLE", "streamhub_app")
APP_GRANTS = """
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {r};
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {r};
REVOKE ALL ON FUNCTION chat_make_parts(), refresh_category_stats() FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO {r};
GRANT SELECT, INSERT, UPDATE         ON viewers, streamers, streams, chat_messages, polls, reports, ban_appeals TO {r};
GRANT SELECT, INSERT, UPDATE, DELETE ON watchers, chat_bans, notifications TO {r};
GRANT SELECT, INSERT, DELETE         ON follows, moderators TO {r};
GRANT SELECT, INSERT                 ON donations, poll_options, poll_votes, feedback TO {r};
GRANT SELECT                         ON categories, v_donation_feed, mv_category_stats TO {r};
GRANT SELECT, UPDATE                 ON v_channel_settings TO {r};
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {r};
GRANT EXECUTE ON FUNCTION chat_make_parts(), refresh_category_stats() TO {r}"""


def add_constraints():
    """ПР11: ограничения целостности. Каждое добавляется один раз; если старые данные его нарушают,
    сайт всё равно запускается, а в журнале остаётся предупреждение."""
    have = {r["conname"] for r in q("SELECT conname FROM pg_constraint WHERE connamespace = 'public'::regnamespace")}
    for table, name, rule in CONSTRAINTS:
        if name not in have:
            migrate(f"ALTER TABLE {table} ADD CONSTRAINT {name} {rule}")
    for table, col in NOT_NULL:
        migrate(f"ALTER TABLE {table} ALTER COLUMN {col} SET NOT NULL")
    fk = q("""SELECT confdeltype FROM pg_constraint
              WHERE conrelid = 'streams'::regclass AND conname = 'streams_category_id_fkey'""", one=True)
    if not fk or fk["confdeltype"] != "r":
        migrate(FK_CATEGORY)


def grant_app_role():
    """ПР11: права роли приложения. Саму роль (CREATE ROLE … LOGIN) создаёт администратор СУБД."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", APP_ROLE):
        return
    if q("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_ROLE,), one=True):
        migrate(APP_GRANTS.format(r=APP_ROLE))  # одна транзакция: прав нет ни на миг меньше нужного


def migrate(sql):
    """Миграция, которая не должна ронять запуск сайта: ошибку пишем в журнал и идём дальше."""
    try:
        q(sql)
    except psycopg2.Error as e:
        print("MIGRATION WARNING:", str(e).splitlines()[0], "|", sql.strip()[:80], file=sys.stderr)


def setup():
    """Таблицы, миграции и права. ПР11: всё это делает владелец таблиц (DB_ADMIN_USER из окружения),
    а сайт после запуска работает от роли приложения (DB_USER) с урезанными правами."""
    global DB
    app_db = DB
    if os.environ.get("DB_ADMIN_USER"):
        DB = dict(DB, user=os.environ["DB_ADMIN_USER"], password=os.environ.get("DB_ADMIN_PASSWORD", ""))
        _reset_pool()
    try:
        _setup()
    finally:
        if DB is not app_db:
            DB = app_db
            _reset_pool()


def _setup():
    q("CREATE TABLE IF NOT EXISTS viewers (id SERIAL PRIMARY KEY, username VARCHAR(50) UNIQUE NOT NULL)")
    q("CREATE TABLE IF NOT EXISTS streamers (id SERIAL PRIMARY KEY, nickname VARCHAR(50) UNIQUE NOT NULL, country VARCHAR(50))")
    q("CREATE TABLE IF NOT EXISTS categories (id SERIAL PRIMARY KEY, name VARCHAR(50) UNIQUE NOT NULL)")
    q("""CREATE TABLE IF NOT EXISTS streams (
            id SERIAL PRIMARY KEY,
            streamer_id INT NOT NULL REFERENCES streamers(id) ON DELETE CASCADE,
            category_id INT NOT NULL REFERENCES categories(id),
            title VARCHAR(200) NOT NULL, started_at TIMESTAMP DEFAULT NOW(),
            ended_at TIMESTAMP, peak_viewers INT DEFAULT 0)""")
    q("""CREATE TABLE IF NOT EXISTS donations (
            id SERIAL PRIMARY KEY,
            stream_id INT NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
            viewer_id INT NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
            amount NUMERIC(12, 2) NOT NULL CHECK (amount > 0), message VARCHAR(200),
            created_at TIMESTAMP DEFAULT NOW())""")
    q("""CREATE TABLE IF NOT EXISTS follows (
            viewer_id INT REFERENCES viewers(id) ON DELETE CASCADE,
            streamer_id INT REFERENCES streamers(id) ON DELETE CASCADE,
            followed_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (viewer_id, streamer_id))""")
    q("""CREATE TABLE IF NOT EXISTS chat_messages (
            id SERIAL PRIMARY KEY,
            stream_id INT NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
            viewer_id INT NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
            text VARCHAR(300) NOT NULL,
            sent_at TIMESTAMP DEFAULT NOW())""")
    # пароли: колонка в обеих таблицах, старым пользователям ставим пароль 123456
    for tbl in ("viewers", "streamers"):
        q(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255)")
        q(f"UPDATE {tbl} SET password_hash = %s WHERE password_hash IS NULL",
          (generate_password_hash("123456"),))
    q("ALTER TABLE streams ADD COLUMN IF NOT EXISTS cover VARCHAR(255)")
    q("ALTER TABLE categories ADD COLUMN IF NOT EXISTS cover VARCHAR(255)")
    q("ALTER TABLE streamers ADD COLUMN IF NOT EXISTS avatar VARCHAR(255)")
    q("ALTER TABLE streamers ADD COLUMN IF NOT EXISTS banner VARCHAR(255)")
    # почта привязывается к аккаунту (хранится в viewers), одна почта на один аккаунт
    q("ALTER TABLE viewers ADD COLUMN IF NOT EXISTS email VARCHAR(255)")
    q("CREATE UNIQUE INDEX IF NOT EXISTS viewers_email_uq ON viewers (LOWER(email))")
    # индексы под запросы сайта: столбцы внешних ключей и частые выборки
    for ddl in (
        "CREATE INDEX IF NOT EXISTS streams_live_idx ON streams (started_at DESC) WHERE ended_at IS NULL",
        "CREATE INDEX IF NOT EXISTS streams_streamer_idx ON streams (streamer_id, started_at DESC)",
        "CREATE INDEX IF NOT EXISTS streams_category_idx ON streams (category_id)",
        "CREATE INDEX IF NOT EXISTS chat_stream_idx ON chat_messages (stream_id, sent_at DESC)",
        "CREATE INDEX IF NOT EXISTS donations_viewer_idx ON donations (viewer_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS donations_stream_idx ON donations (stream_id)",
        "CREATE INDEX IF NOT EXISTS follows_streamer_idx ON follows (streamer_id)"):
        q(ddl)
    # ---------- апгрейд сайта: профиль канала, режимы чата, ключ потока, зрители ----------
    for sql in (
        "ALTER TABLE streamers ADD COLUMN IF NOT EXISTS bio VARCHAR(500)",
        "ALTER TABLE streamers ADD COLUMN IF NOT EXISTS key_nonce INT NOT NULL DEFAULT 0",
        "ALTER TABLE streamers ADD COLUMN IF NOT EXISTS slow_mode INT NOT NULL DEFAULT 0",
        "ALTER TABLE streamers ADD COLUMN IF NOT EXISTS followers_only INT",
        "ALTER TABLE streams ADD COLUMN IF NOT EXISTS views INT",
        "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS deleted BOOLEAN NOT NULL DEFAULT FALSE"):
        migrate(sql)
    # views: всего просмотров за эфир; peak_viewers теперь пик одновременных зрителей
    migrate("UPDATE streams SET views = COALESCE(peak_viewers, 0) WHERE views IS NULL")
    migrate("ALTER TABLE streams ALTER COLUMN views SET DEFAULT 0")
    # кто смотрит эфир прямо сейчас (сайт шлёт сигнал «я здесь» каждые 15 секунд)
    migrate("""CREATE TABLE IF NOT EXISTS watchers (
            stream_id INT NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
            vkey VARCHAR(40) NOT NULL,
            seen_at TIMESTAMP NOT NULL DEFAULT NOW(),
            PRIMARY KEY (stream_id, vkey))""")
    # модераторы канала и баны в чате (expires_at NULL значит бан навсегда)
    migrate("""CREATE TABLE IF NOT EXISTS moderators (
            streamer_id INT NOT NULL REFERENCES streamers(id) ON DELETE CASCADE,
            viewer_id INT NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
            added_at TIMESTAMP NOT NULL DEFAULT NOW(),
            PRIMARY KEY (streamer_id, viewer_id))""")
    migrate("""CREATE TABLE IF NOT EXISTS chat_bans (
            streamer_id INT NOT NULL REFERENCES streamers(id) ON DELETE CASCADE,
            viewer_id INT NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
            expires_at TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            PRIMARY KEY (streamer_id, viewer_id))""")
    migrate("""CREATE TABLE IF NOT EXISTS notifications (
            id SERIAL PRIMARY KEY,
            viewer_id INT NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
            kind VARCHAR(20) NOT NULL,
            text VARCHAR(300) NOT NULL,
            link VARCHAR(200),
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            is_read BOOLEAN NOT NULL DEFAULT FALSE)""")
    # опросы в чате: опрос -> варианты (1:M), голоса (M:M зритель-вариант, один голос на опрос)
    migrate("""CREATE TABLE IF NOT EXISTS polls (
            id SERIAL PRIMARY KEY,
            stream_id INT NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
            question VARCHAR(120) NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            ends_at TIMESTAMP NOT NULL)""")
    migrate("""CREATE TABLE IF NOT EXISTS poll_options (
            id SERIAL PRIMARY KEY,
            poll_id INT NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
            text VARCHAR(60) NOT NULL)""")
    migrate("""CREATE TABLE IF NOT EXISTS poll_votes (
            poll_id INT NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
            viewer_id INT NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
            option_id INT NOT NULL REFERENCES poll_options(id) ON DELETE CASCADE,
            voted_at TIMESTAMP NOT NULL DEFAULT NOW(),
            PRIMARY KEY (poll_id, viewer_id))""")
    for sql in (
        "CREATE INDEX IF NOT EXISTS watchers_seen_idx ON watchers (stream_id, seen_at DESC)",
        "CREATE INDEX IF NOT EXISTS chat_stream_id_idx ON chat_messages (stream_id, id)",
        "CREATE INDEX IF NOT EXISTS notif_viewer_idx ON notifications (viewer_id, id DESC)",
        "CREATE INDEX IF NOT EXISTS polls_stream_idx ON polls (stream_id, id DESC)",
        "CREATE INDEX IF NOT EXISTS poll_options_poll_idx ON poll_options (poll_id)",
        "CREATE INDEX IF NOT EXISTS moderators_viewer_idx ON moderators (viewer_id)",
        "CREATE INDEX IF NOT EXISTS follows_viewer_idx ON follows (viewer_id)"):
        migrate(sql)
    # жалобы (разбирает админ), обжалования банов в чате (решает стример), отзывы о сайте
    migrate("""CREATE TABLE IF NOT EXISTS reports (
            id SERIAL PRIMARY KEY,
            reporter_id INT NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
            target_kind VARCHAR(10) NOT NULL CHECK (target_kind IN ('channel', 'user', 'stream')),
            target VARCHAR(100) NOT NULL,
            reason VARCHAR(20) NOT NULL,
            details VARCHAR(1000),
            status VARCHAR(10) NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'resolved', 'rejected')),
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            decided_at TIMESTAMP)""")
    migrate("""CREATE TABLE IF NOT EXISTS ban_appeals (
            id SERIAL PRIMARY KEY,
            streamer_id INT NOT NULL REFERENCES streamers(id) ON DELETE CASCADE,
            viewer_id INT NOT NULL REFERENCES viewers(id) ON DELETE CASCADE,
            text VARCHAR(1000) NOT NULL,
            status VARCHAR(10) NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'accepted', 'rejected')),
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            decided_at TIMESTAMP)""")
    migrate("""CREATE TABLE IF NOT EXISTS feedback (
            id SERIAL PRIMARY KEY,
            viewer_id INT REFERENCES viewers(id) ON DELETE SET NULL,
            rating SMALLINT CHECK (rating BETWEEN 1 AND 5),
            text VARCHAR(2000) NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT NOW())""")
    for sql in (
        "CREATE INDEX IF NOT EXISTS reports_status_idx ON reports (status, id DESC)",
        "CREATE INDEX IF NOT EXISTS reports_reporter_idx ON reports (reporter_id, id DESC)",
        "CREATE INDEX IF NOT EXISTS appeals_streamer_idx ON ban_appeals (streamer_id, status)",
        "CREATE UNIQUE INDEX IF NOT EXISTS appeals_open_uq ON ban_appeals (streamer_id, viewer_id) WHERE status = 'new'"):
        migrate(sql)
    migrate("DELETE FROM watchers WHERE seen_at < NOW() - INTERVAL '1 day'")
    migrate("DELETE FROM notifications WHERE created_at < NOW() - INTERVAL '30 days'")
    # ПР9: представления. Сайт читает их как таблицы, а запрос с соединением хранится в базе один раз
    migrate(V_DONATION_FEED)
    migrate(V_CHANNEL_SETTINGS)
    migrate(MV_CATEGORY_STATS)
    migrate("CREATE UNIQUE INDEX IF NOT EXISTS mv_category_stats_id ON mv_category_stats (category_id)")
    # ПР10: чат разделён на части по месяцам
    migrate(CHAT_PARTITIONED)
    migrate(CHAT_PARTS_FN)
    ensure_chat_parts()
    # ПР11: ограничения целостности, функция пересчёта статистики, права роли приложения
    add_constraints()
    migrate(REFRESH_FN)
    q("""INSERT INTO categories (name) VALUES
            ('Just Chatting'), ('CS2'), ('Minecraft'), ('Dota 2'),
            ('Музыка'), ('Программирование'), ('Valorant'), ('Fortnite'), ('GTA V'),
            ('League of Legends'), ('Apex Legends'), ('Roblox'), ('Мобильные игры'), ('Шахматы'),
            ('Творчество'), ('IRL'), ('Кулинария'), ('Спорт'), ('Путешествия'), ('Танцы')
         ON CONFLICT (name) DO NOTHING""")
    # обложки категорий: файлы лежат в static/categories/, нет файла, остаётся значок
    for cname, fn in CAT_COVERS.items():
        if fn.startswith("http"):
            q("UPDATE categories SET cover = %s WHERE name = %s", (fn, cname))
            continue
        ok = os.path.exists(os.path.join(app.root_path, "static", "categories", fn))
        q("UPDATE categories SET cover = %s WHERE name = %s", ("categories/" + fn if ok else None, cname))
    grant_app_role()  # в конце: права выдаются уже на все таблицы и представления


@app.template_filter("money")
def money(x):
    return f"{(x or 0):,.0f}".replace(",", " ")


# ПР11: ограничение базы не пустило неверные данные — показываем понятный текст по имени ограничения
DB_RULES = {
    "viewers_username_format":   NICK_RULE,
    "streamers_nickname_format": NICK_RULE,
    "viewers_username_key":      "Такой ник уже занят, выбери другой",
    "streamers_nickname_key":    "Такой ник уже занят, выбери другой",
    "viewers_email_uq":          "Эта почта уже привязана к другому аккаунту",
    "poll_options_text_uq":      "Варианты ответа в опросе не должны повторяться",
    "donations_amount_check":    "Сумма должна быть больше нуля и не больше 1 000 000",
    "donations_amount_max":      "Сумма должна быть больше нуля и не больше 1 000 000",
    "feedback_rating_check":     "Оценка — от 1 до 5",
}


@app.errorhandler(psycopg2.IntegrityError)
def integrity_error(e):
    rule = e.diag.constraint_name
    print("DB RULE:", rule, "|", str(e).splitlines()[0], file=sys.stderr)
    flash(T(DB_RULES.get(rule, "Данные не сохранены: они не прошли проверку базы")), "err")
    return redirect(request.referrer or url_for("home"))


@app.errorhandler(413)
def too_big(e):
    flash(T("Файл больше 5 МБ"), "err")
    return redirect(request.referrer or url_for("settings"))


@app.errorhandler(psycopg2.Error)
def db_error(e):
    # текст ошибки СУБД (имена таблиц, права) пишем в журнал, а пользователю его не показываем
    print("DB ERROR:", type(e).__name__, "|", str(e).splitlines()[0], file=sys.stderr)
    flash(T("Ошибка базы данных, попробуй ещё раз"), "err")
    return redirect(request.referrer or url_for("home"))


@app.template_filter("ago")
def ago(sec):
    """Сколько прошло времени: «5 мин назад»."""
    sec = max(int(sec or 0), 0)
    if sec < 60:
        return T("только что")
    if sec < 3600:
        return T("{n} мин назад", n=sec // 60)
    if sec < 86400:
        return T("{n} ч назад", n=sec // 3600)
    return T("{n} дн назад", n=sec // 86400)


@app.template_filter("dur")
def dur(sec):
    """Секунды в вид 1:23:45."""
    sec = max(int(sec or 0), 0)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


@app.template_filter("dt")
def dt(x, fmt="%d.%m.%Y"):
    if not x:
        return ""
    if isinstance(x, str):
        try:
            x = datetime.fromisoformat(x)
        except ValueError:
            return x
    return x.strftime(fmt)


# сколько зрителей смотрит эфир прямо сейчас: страница каждые 15 секунд шлёт сигнал «я здесь»
VNOW = ("(SELECT COUNT(*) FROM watchers w WHERE w.stream_id = s.id "
        "AND w.seen_at > NOW() - INTERVAL '40 seconds')")
STREAMS_SQL = ("SELECT s.id, s.title, s.peak_viewers, COALESCE(s.views, 0) AS views, s.cover, s.started_at, s.ended_at, " + VNOW + " AS viewers, "
               "CAST(EXTRACT(EPOCH FROM (NOW() - s.started_at)) AS INTEGER) AS age, "
               "st.id AS streamer_id, st.nickname, st.avatar, c.id AS cat_id, c.name AS category "
               "FROM streams s JOIN streamers st ON st.id = s.streamer_id "
               "JOIN categories c ON c.id = s.category_id WHERE ")
SIDE_SQL = ("SELECT st.id, st.nickname, st.avatar, s.id AS live_id, " + VNOW + " AS viewers, c.name AS category "
            "FROM {src} LEFT JOIN streams s ON s.streamer_id = st.id AND s.ended_at IS NULL "
            "LEFT JOIN categories c ON c.id = s.category_id ")


def cat_rows(shuffle=False):
    rows = q("""SELECT c.id, c.name, c.cover, CAST(COALESCE(SUM(l.v), 0) AS INTEGER) AS viewers, COUNT(l.id) AS live
                FROM categories c LEFT JOIN
                  (SELECT s.id, s.category_id, """ + VNOW + """ AS v FROM streams s WHERE s.ended_at IS NULL) l
                  ON l.category_id = c.id
                GROUP BY c.id, c.name, c.cover ORDER BY """ + ("RANDOM()" if shuffle else "viewers DESC, c.name")) or []
    for r in rows:
        r["icon"] = CAT_ICONS.get(r["name"], "🎮")
    return rows


@app.context_processor
def inject():
    u = session.get("user")
    me = dict(u, avatar=(q("SELECT avatar FROM streamers WHERE id = %s", (u["sid"],), one=True) or {}).get("avatar")) \
        if u and "vid" in u else None
    theme = request.cookies.get("theme")
    fol = q(SIDE_SQL.format(src="follows f JOIN streamers st ON st.id = f.streamer_id") +
            "WHERE f.viewer_id = %s ORDER BY (s.id IS NULL), viewers DESC, st.nickname", (me["vid"],)) if me else []
    rec = q("SELECT st.id, st.nickname, st.avatar, s.id AS live_id, " + VNOW + " AS viewers, c.name AS category "
            "FROM streams s JOIN streamers st ON st.id = s.streamer_id JOIN categories c ON c.id = s.category_id "
            "WHERE s.ended_at IS NULL ORDER BY viewers DESC LIMIT 6")
    notif = None
    if me:
        items = q("""SELECT n.id, n.kind, n.text, n.is_read,
                            CAST(EXTRACT(EPOCH FROM (NOW() - n.created_at)) AS INTEGER) AS age,
                            (SELECT COUNT(*) FROM notifications x WHERE x.viewer_id = n.viewer_id AND NOT x.is_read) AS unread
                     FROM notifications n WHERE n.viewer_id = %s ORDER BY n.id DESC LIMIT 8""", (me["vid"],))
        notif = dict(rows=items, unread=items[0]["unread"] if items else 0)
    return dict(me=me, side=dict(fol=fol, rec=rec), theme=theme if theme in THEMES else "dark", notif=notif,
                lang=cur_lang(), langs=LANGS, is_admin=is_admin(),
                appeals_new=q("SELECT COUNT(*) AS n FROM ban_appeals WHERE streamer_id = %s AND status = 'new'",
                              (me["sid"],), one=True)["n"] if me else 0)


@app.before_request
def pick_lang():
    """Язык: ?lang= в ссылке (алерты для OBS), иначе cookie, иначе русский."""
    lang = request.args.get("lang") or request.cookies.get("lang")
    g.lang = lang if lang in LANGS else "ru"


app.jinja_env.globals.update(_=T, notif_text=notif_text)


def is_admin():
    u = session.get("user")
    return bool(u and u.get("vid") in ADMIN_IDS)


def need(role):
    """Один аккаунт: зритель и стример в одном человеке. role выбирает нужный id."""
    u = session.get("user")
    if not u or "vid" not in u:
        return None
    return dict(id=u["vid"] if role == "viewer" else u["sid"], name=u["name"])


def viewer_key():
    """Случайный ключ браузера: по нему считаем, сколько людей смотрит эфир."""
    k = session.get("vk")
    if not k:
        k = session["vk"] = uuid.uuid4().hex
    return k


def notify_streamer(stid, kind, text, link, dedupe=False):
    """Уведомление владельцу канала (это аккаунт зрителя с тем же ником). Ошибка не ломает основное действие."""
    try:
        extra, params = "", [kind, text[:300], link, stid]
        if dedupe:
            extra = (" AND NOT EXISTS (SELECT 1 FROM notifications n WHERE n.viewer_id = v.id AND n.kind = %s "
                     "AND n.text = %s AND n.created_at > NOW() - INTERVAL '1 day')")
            params += [kind, text[:300]]
        q("INSERT INTO notifications (viewer_id, kind, text, link) "
          "SELECT v.id, %s, %s, %s FROM viewers v JOIN streamers st ON LOWER(v.username) = LOWER(st.nickname) "
          "WHERE st.id = %s" + extra, params)
    except psycopg2.Error:
        pass


def chat_role(s, a):
    """Роль в чате: streamer, mod, viewer или guest."""
    if not a:
        return "guest"
    if a["sid"] == s["streamer_id"]:
        return "streamer"
    if q("SELECT 1 FROM moderators WHERE streamer_id = %s AND viewer_id = %s", (s["streamer_id"], a["vid"]), one=True):
        return "mod"
    return "viewer"


# ---------- общие страницы ----------

@app.route("/")
def home():
    top = q("""SELECT st.nickname, COALESCE(SUM(d.amount), 0) AS total
               FROM streamers st LEFT JOIN streams s ON s.streamer_id = st.id
               LEFT JOIN donations d ON d.stream_id = s.id
               GROUP BY st.id, st.nickname HAVING COALESCE(SUM(d.amount), 0) > 0
               ORDER BY total DESC LIMIT 5""")
    live = q(STREAMS_SQL + "s.ended_at IS NULL ORDER BY viewers DESC, s.id")
    return render_template("home.html", top=top, cl=cat_rows(shuffle=True)[:6], live=live,
                           hero=live[0] if live else None,
                           recent=q(STREAMS_SQL + "s.ended_at IS NOT NULL ORDER BY s.ended_at DESC LIMIT 8"))


@app.route("/browse")
def browse():
    sort = request.args.get("sort", "viewers")
    cl = cat_rows()
    if sort == "name":
        cl.sort(key=lambda c: c["name"].lower())
    return render_template("list.html", head=T("Обзор"), cl=cl, browse=True, sort=sort)


@app.route("/category/<int:cid>")
def category(cid):
    c = q("SELECT id, name, cover FROM categories WHERE id = %s", (cid,), one=True)
    if not c:
        abort(404)
    sort = request.args.get("sort", "viewers")
    order = "s.started_at DESC" if sort == "new" else "viewers DESC, s.id"
    live = q(STREAMS_SQL + "c.id = %s AND s.ended_at IS NULL ORDER BY " + order, (cid,))
    past = q(STREAMS_SQL + "c.id = %s AND s.ended_at IS NOT NULL ORDER BY s.ended_at DESC LIMIT 12", (cid,))
    icon = CAT_ICONS.get(c["name"], "🎮")
    return render_template("list.html", head=T(c["name"]), cat=c, icon=icon, live=live, past=past, sort=sort,
                           total=sum(x["viewers"] for x in live))


@app.route("/search")
def search():
    t = request.args.get("q", "").strip()
    like = f"%{t}%"
    people = q(SIDE_SQL.format(src="streamers st") + "WHERE st.nickname ILIKE %s ORDER BY (s.id IS NULL), st.nickname LIMIT 20",
               (like,)) if t else []
    return render_template("list.html", head=T("Результаты по запросу «{t}»", t=t) if t else T("Поиск"), people=people,
                           cl=[c for c in cat_rows() if t.lower() in c["name"].lower()] if t else [],
                           live=q(STREAMS_SQL + "s.ended_at IS NULL AND s.title ILIKE %s ORDER BY viewers DESC", (like,)) if t else [],
                           past=q(STREAMS_SQL + "s.ended_at IS NOT NULL AND s.title ILIKE %s ORDER BY s.ended_at DESC LIMIT 12", (like,)) if t else [],
                           empty=T("Ничего не найдено. Попробуй другой запрос.") if t else T("Введи название канала, категории или стрима."))


@app.route("/following")
def following():
    a = account()
    if not a:
        flash(T("Войди в аккаунт, чтобы увидеть подписки"), "err")
        return redirect(url_for("login"))
    live = q(STREAMS_SQL + "s.ended_at IS NULL AND st.id IN (SELECT streamer_id FROM follows WHERE viewer_id = %s) "
             "ORDER BY viewers DESC", (a["vid"],))
    chans = q("""SELECT st.id, st.nickname, st.avatar, f.followed_at,
                        (SELECT MAX(s.ended_at) FROM streams s WHERE s.streamer_id = st.id) AS last_end,
                        (SELECT COUNT(*) FROM streams s WHERE s.streamer_id = st.id AND s.ended_at IS NULL) AS is_live
                 FROM follows f JOIN streamers st ON st.id = f.streamer_id
                 WHERE f.viewer_id = %s ORDER BY st.nickname""", (a["vid"],))
    return render_template("following.html", live=live, chans=chans)


def channel_data(name):
    st = q("""SELECT st.id, st.nickname, st.avatar, st.banner, st.bio,
                     (SELECT MIN(s.started_at) FROM streams s WHERE s.streamer_id = st.id) AS first_stream,
                     (SELECT COUNT(*) FROM follows f WHERE f.streamer_id = st.id) AS followers,
                     (SELECT COALESCE(SUM(s.views), 0) FROM streams s WHERE s.streamer_id = st.id) AS total_views,
                     (SELECT COUNT(*) FROM streams s WHERE s.streamer_id = st.id) AS streams_n
              FROM streamers st WHERE LOWER(st.nickname) = LOWER(%s)""", (name,), one=True)
    if not st:
        abort(404)
    u = need("viewer")
    following = bool(u and q("SELECT 1 FROM follows WHERE viewer_id = %s AND streamer_id = %s",
                             (u["id"], st["id"]), one=True))
    live = q(STREAMS_SQL + "st.id = %s AND s.ended_at IS NULL", (st["id"],))
    return st, following, live


@app.route("/u/<name>")
def channel(name):
    st, following, live = channel_data(name)
    past = q(STREAMS_SQL + "st.id = %s AND s.ended_at IS NOT NULL ORDER BY s.ended_at DESC LIMIT 4", (st["id"],))
    return render_template("channel.html", tab="home", st=st, following=following, live=live, past=past)


@app.route("/u/<name>/videos")
def channel_videos(name):
    st, following, live = channel_data(name)
    past = q(STREAMS_SQL + "st.id = %s AND s.ended_at IS NOT NULL ORDER BY s.ended_at DESC LIMIT 48", (st["id"],))
    return render_template("channel.html", tab="videos", st=st, following=following, live=live, past=past)


@app.route("/u/<name>/about")
def channel_about(name):
    st, following, live = channel_data(name)
    # ПР9: топ донатеров берётся из представления v_donation_feed (соединение таблиц внутри него)
    top = q("""SELECT donor AS username, SUM(amount) AS total
               FROM v_donation_feed
               WHERE streamer_id = %s GROUP BY viewer_id, donor ORDER BY total DESC LIMIT 5""", (st["id"],))
    return render_template("channel.html", tab="about", st=st, following=following, live=live, past=[], top=top)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        pw = request.form.get("password", "")
        if not name:
            flash(T("Введи логин"), "err")
            return redirect(url_for("register"))
        if len(pw) < 4:
            flash(T("Пароль должен быть не короче 4 символов"), "err")
            return redirect(url_for("register"))
        if pw != request.form.get("password2", ""):
            flash(T("Пароли не совпадают"), "err")
            return redirect(url_for("register"))
        if len(name) > 50:  # остальное (длина 3–25, символы) проверяет ограничение в базе
            flash(T(NICK_RULE), "err")
            return redirect(url_for("register"))
        # ник не должен отличаться от чужого только регистром букв (alikhan и ALIKHAN)
        if q("""SELECT 1 FROM viewers WHERE LOWER(username) = LOWER(%s)
                UNION ALL SELECT 1 FROM streamers WHERE LOWER(nickname) = LOWER(%s)""", (name, name), one=True):
            flash(T("Такой ник уже занят, выбери другой"), "err")
            return redirect(url_for("register"))
        h = generate_password_hash(pw)
        # один запрос: аккаунт сразу и зритель, и стример (всё или ничего)
        r = q("""WITH v AS (INSERT INTO viewers (username, password_hash)
                            VALUES (%s, %s) RETURNING id),
                      s AS (INSERT INTO streamers (nickname, password_hash)
                            VALUES (%s, %s) RETURNING id)
                 SELECT v.id AS vid, s.id AS sid FROM v, s""",
              (name, h, name, h), one=True)
        session["user"] = dict(name=name, vid=r["vid"], sid=r["sid"])
        return redirect(url_for("home"))
    return render_template("auth.html", title=T("Регистрация"), reg=True,
                           hint=T('Уже есть аккаунт?') + ' <a href="/login" style="color:var(--accent)">' + T('Войти') + '</a>')


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        pw = request.form.get("password", "")
        v = q("SELECT id, username AS name, password_hash FROM viewers WHERE LOWER(username) = LOWER(%s)",
              (name,), one=True)
        st = q("SELECT id, nickname AS name, password_hash FROM streamers WHERE LOWER(nickname) = LOWER(%s)",
               (name,), one=True)
        rows = [r for r in (v, st) if r]
        ok = next((r for r in rows if check_password_hash(r["password_hash"], pw)), None)
        if not ok:
            flash(T("Неверный логин или пароль"), "err")
            return redirect(url_for("login"))
        # старые аккаунты, где есть только одна роль, дополняем второй
        if not v:
            v = q("INSERT INTO viewers (username, password_hash) VALUES (%s, %s) RETURNING id",
                  (ok["name"], ok["password_hash"]), one=True)
        if not st:
            st = q("INSERT INTO streamers (nickname, password_hash) VALUES (%s, %s) RETURNING id",
                   (ok["name"], ok["password_hash"]), one=True)
        session["user"] = dict(name=ok["name"], vid=v["id"], sid=st["id"])
        return redirect(url_for("home"))
    return render_template("auth.html", title=T("Войти"), reg=False,
                           hint=T('Нет аккаунта?') + ' <a href="/register" style="color:var(--accent)">' + T('Зарегистрируйся') + '</a>')


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


# ---------- стрим, чат, донаты, подписки ----------

STREAM_ROW = ("SELECT s.id, s.title, s.started_at, s.ended_at, s.peak_viewers, COALESCE(s.views, 0) AS views, s.cover, "
              + VNOW + " AS viewers, "
              "CAST(EXTRACT(EPOCH FROM (COALESCE(s.ended_at, NOW()) - s.started_at)) AS INTEGER) AS elapsed, "
              "st.id AS streamer_id, st.nickname, st.avatar, c.id AS cat_id, c.name AS category, "
              "(SELECT COUNT(*) FROM follows f WHERE f.streamer_id = st.id) AS followers "
              "FROM streams s JOIN streamers st ON st.id = s.streamer_id "
              "JOIN categories c ON c.id = s.category_id WHERE s.id = %s")


@app.route("/stream/<int:sid>")
def stream(sid):
    s = q(STREAM_ROW, (sid,), one=True)
    if not s:
        abort(404)
    live = s["ended_at"] is None
    seen = session.setdefault("seen", [])
    if live and sid not in seen:
        q("UPDATE streams SET views = COALESCE(views, 0) + 1 WHERE id = %s", (sid,))
        seen.append(sid)
        if len(seen) > 200:
            del seen[:100]
        session.modified = True
    following = False
    u = need("viewer")
    if u:
        following = bool(q("SELECT 1 FROM follows WHERE viewer_id = %s AND streamer_id = %s",
                           (u["id"], s["streamer_id"]), one=True))
    return render_template("stream.html", s=s, live=live, following=following, role=chat_role(s, account()),
                           rec=[] if live else rec_parts(s))


# ---------- запись эфиров (MediaMTX пишет файлы, сервер воспроизведения на 127.0.0.1:9996) ----------

PLAYBACK = "http://127.0.0.1:9996"


def _rfc(ts):
    """Время из ответа MediaMTX (RFC 3339, до наносекунд) в datetime с поясом."""
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", ts).replace("Z", "+00:00"))


def rec_parts(s):
    """Куски записи этого эфира. Пусто, если запись не велась или уже удалена (хранится 3 дня)."""
    if not s["ended_at"]:
        return []
    try:
        segs = json.loads(urllib.request.urlopen(
            PLAYBACK + "/list?path=streamer_%d" % s["streamer_id"], timeout=3).read())
    except Exception:
        return []
    a = s["started_at"].astimezone(timezone.utc)
    b = s["ended_at"].astimezone(timezone.utc) + timedelta(seconds=10)
    parts = []
    for g in segs:
        st = _rfc(g["start"])
        en = st + timedelta(seconds=float(g["duration"]))
        cs, ce = max(st, a), min(en, b)
        if (ce - cs).total_seconds() >= 3:
            parts.append(dict(start=cs.isoformat(), duration=round((ce - cs).total_seconds(), 3)))
    return sorted(parts, key=lambda x: x["start"])


@app.route("/rec/<int:sid>/<int:n>.mp4")
def rec_video(sid, n):
    s = q(STREAM_ROW, (sid,), one=True)
    if not s:
        abort(404)
    parts = rec_parts(s)
    if n >= len(parts):
        abort(404)
    p = parts[n]
    url = "%s/get?path=streamer_%d&start=%s&duration=%s&format=mp4" % (
        PLAYBACK, s["streamer_id"], urllib.parse.quote(p["start"]), p["duration"])
    try:
        r = urllib.request.urlopen(url, timeout=30)
    except Exception:
        return T("Запись недоступна"), 502

    def gen():
        try:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            r.close()
    return Response(gen(), content_type="video/mp4", headers={"Cache-Control": "no-store"})


@app.route("/stream/<int:sid>/popout")
def popout(sid):
    s = q(CHAT_STATE, (sid,), one=True)
    if not s:
        abort(404)
    return render_template("popout.html", s=s, live=bool(s["live"]), role=chat_role(s, account()), popout=True)


@app.post("/api/ping/<int:sid>")
def api_ping(sid):
    """Зритель на странице эфира: раз в 15 секунд отмечается, так считаем «смотрят сейчас»."""
    s = q("SELECT ended_at FROM streams WHERE id = %s", (sid,), one=True)
    if not s or s["ended_at"] is not None:
        return jsonify(live=False, viewers=0)
    q("""INSERT INTO watchers (stream_id, vkey, seen_at) VALUES (%s, %s, NOW())
         ON CONFLICT (stream_id, vkey) DO UPDATE SET seen_at = NOW()""", (sid, viewer_key()))
    n = q("SELECT COUNT(*) AS n FROM watchers WHERE stream_id = %s AND seen_at > NOW() - INTERVAL '40 seconds'",
          (sid,), one=True)["n"]
    q("UPDATE streams SET peak_viewers = %s WHERE id = %s AND peak_viewers < %s", (n, sid, n))
    if random.random() < 0.05:
        q("DELETE FROM watchers WHERE seen_at < NOW() - INTERVAL '10 minutes'")
    return jsonify(live=True, viewers=n)


@app.route("/api/state/<int:sid>")
def api_state(sid):
    s = q("SELECT s.title, s.ended_at, s.peak_viewers, COALESCE(s.views, 0) AS views, " + VNOW + " AS viewers, "
          "(SELECT COUNT(*) FROM follows f WHERE f.streamer_id = s.streamer_id) AS followers "
          "FROM streams s WHERE s.id = %s", (sid,), one=True)
    if not s:
        abort(404)
    return jsonify(live=s["ended_at"] is None, title=s["title"], viewers=s["viewers"], peak=s["peak_viewers"],
                   views=s["views"], followers=s["followers"])


CHAT_STATE = ("SELECT s.id, s.streamer_id, (s.ended_at IS NULL) AS live, s.started_at, s.ended_at, "
              "st.nickname, st.slow_mode, st.followers_only, "
              + VNOW + " AS viewers FROM streams s JOIN streamers st ON st.id = s.streamer_id WHERE s.id = %s")
MSG_SQL = ("SELECT m.id, m.sent_at, m.text, v.username, "
           "(LOWER(v.username) = LOWER(%s)) AS is_owner, "
           "EXISTS(SELECT 1 FROM moderators md WHERE md.streamer_id = %s AND md.viewer_id = m.viewer_id) AS is_mod, "
           "EXISTS(SELECT 1 FROM donations d WHERE d.stream_id = m.stream_id AND d.viewer_id = m.viewer_id) AS is_donor "
           "FROM chat_messages m JOIN viewers v ON v.id = m.viewer_id "
           # ПР10: границы эфира по дате — база читает только части чата за месяцы этого эфира
           "WHERE m.stream_id = %s AND m.sent_at BETWEEN %s AND %s AND NOT m.deleted AND ")
DON_SQL = ("SELECT d.id, d.created_at, d.amount, d.message, v.username FROM donations d "
           "JOIN viewers v ON v.id = d.viewer_id WHERE d.stream_id = %s AND ")
CHAT_HELP = ("Команды: /me текст, /help. Модераторам: /timeout ник [сек], /ban ник, /unban ник, /delete номер, "
             "/clear, /slow [сек], /slowoff, /followers [мин], /followersoff. Стримеру: /mod ник, /unmod ник.")


def poll_state(sid, viewer_id):
    """Последний опрос эфира: активный или завершённый меньше 90 секунд назад."""
    p = q("""SELECT p.id, p.question, (p.ends_at > NOW()) AS active,
                    CAST(EXTRACT(EPOCH FROM (p.ends_at - NOW())) AS INTEGER) AS left_s
             FROM polls p WHERE p.stream_id = %s ORDER BY p.id DESC LIMIT 1""", (sid,), one=True)
    if not p or (not p["active"] and p["left_s"] < -90):
        return None
    opts = q("""SELECT o.id, o.text, COUNT(v.viewer_id) AS n FROM poll_options o
                LEFT JOIN poll_votes v ON v.option_id = o.id WHERE o.poll_id = %s
                GROUP BY o.id, o.text ORDER BY o.id""", (p["id"],))
    voted = q("SELECT option_id FROM poll_votes WHERE poll_id = %s AND viewer_id = %s",
              (p["id"], viewer_id), one=True) if viewer_id else None
    return dict(id=p["id"], q=p["question"], active=bool(p["active"]), left=max(p["left_s"], 0),
                opts=[dict(id=o["id"], t=o["text"], n=o["n"]) for o in opts],
                voted=voted["option_id"] if voted else None)


@app.route("/api/chat/<int:sid>")
def api_chat(sid):
    s = q(CHAT_STATE, (sid,), one=True)
    if not s:
        abort(404)
    a = account()
    lm, ld = request.args.get("m", type=int), request.args.get("d", type=int)
    # чат открыт только в прямом эфире, поэтому все сообщения лежат между началом и концом эфира
    span = (s["started_at"], s["ended_at"] or datetime.max)
    head = (s["nickname"], s["streamer_id"], sid) + span
    if lm is None:  # первая загрузка: последние сообщения (у записи эфира их больше)
        msgs = q(MSG_SQL + "m.id > 0 ORDER BY m.id DESC LIMIT %s", head + (60 if s["live"] else 300,))[::-1]
        dons = q(DON_SQL + "d.id > 0 ORDER BY d.id DESC LIMIT 15", (sid,))[::-1]
        dels = []
    else:  # дальше только новое
        msgs = q(MSG_SQL + "m.id > %s ORDER BY m.id LIMIT 100", head + (lm,))
        dons = q(DON_SQL + "d.id > %s ORDER BY d.id LIMIT 30", (sid, ld or 0))
        dels = [r["id"] for r in q("SELECT id FROM chat_messages WHERE stream_id = %s "
                                    "AND sent_at BETWEEN %s AND %s AND deleted AND id > %s",
                                    (sid,) + span + (max(lm - 300, 0),))]

    def badges(r):
        return [c for c, on in (("b", r["is_owner"]), ("m", r["is_mod"]), ("d", r["is_donor"])) if on]

    return jsonify(
        live=bool(s["live"]), viewers=s["viewers"], slow=s["slow_mode"], fo=s["followers_only"], role=chat_role(s, a),
        mm=max([lm or 0] + [r["id"] for r in msgs]), dm=max([ld or 0] + [r["id"] for r in dons]), dels=dels,
        msgs=[dict(id=r["id"], t=r["sent_at"].strftime("%H:%M"), ts=r["sent_at"].timestamp(), u=r["username"],
                   x=r["text"], b=badges(r)) for r in msgs],
        dons=[dict(id=r["id"], t=r["created_at"].strftime("%H:%M"), ts=r["created_at"].timestamp(), u=r["username"],
                   a=money(r["amount"]), x=r["message"] or "") for r in dons],
        poll=poll_state(sid, a["vid"] if a else None) if s["live"] else None)


def find_viewer(name):
    name = name.lstrip("@").strip()
    return q("SELECT id, username FROM viewers WHERE LOWER(username) = LOWER(%s)", (name,), one=True) if name else None


def chat_command(s, role, text):
    """Команды чата. Возвращает JSON: sys это служебная строка, которую увидит только автор команды."""
    mod, boss = role in ("streamer", "mod"), role == "streamer"
    parts = text.split()
    cmd, args = parts[0].lower(), parts[1:]
    sid, stid = s["id"], s["streamer_id"]

    def ok(msg):
        return jsonify(ok=True, sys=msg)

    def no(msg, code=400):
        return jsonify(ok=False, error=msg), code

    if cmd == "/help":
        return ok(T(CHAT_HELP))
    if not mod:
        return no(T("Эта команда доступна только модераторам"), 403)
    if cmd in ("/timeout", "/ban", "/unban", "/mod", "/unmod"):
        if cmd in ("/mod", "/unmod") and not boss:
            return no(T("Назначать модераторов может только стример"), 403)
        t = find_viewer(args[0]) if args else None
        if not t:
            return no(T("Не нашёл такого пользователя. Пример: ") + cmd + T(" ник"))
        is_owner = t["username"].lower() == s["nickname"].lower()
        is_mod = bool(q("SELECT 1 FROM moderators WHERE streamer_id = %s AND viewer_id = %s", (stid, t["id"]), one=True))
        if cmd in ("/timeout", "/ban") and (is_owner or (is_mod and not boss)):
            return no(T("Этого пользователя нельзя наказать"))
        if cmd == "/timeout":
            try:
                sec = int(args[1]) if len(args) > 1 else 600
            except ValueError:
                return no(T("Время указывается в секундах, например: /timeout ник 600"))
            sec = min(max(sec, 1), 1209600)
            q(f"""INSERT INTO chat_bans (streamer_id, viewer_id, expires_at)
                  VALUES (%s, %s, NOW() + INTERVAL '{sec} seconds')
                  ON CONFLICT (streamer_id, viewer_id) DO UPDATE SET expires_at = EXCLUDED.expires_at, created_at = NOW()""",
              (stid, t["id"]))
            q("UPDATE chat_messages SET deleted = TRUE WHERE stream_id = %s AND viewer_id = %s", (sid, t["id"]))
            return ok(T("{name} не сможет писать в чат {sec} сек.", name=t["username"], sec=sec))
        if cmd == "/ban":
            q("""INSERT INTO chat_bans (streamer_id, viewer_id, expires_at) VALUES (%s, %s, NULL)
                 ON CONFLICT (streamer_id, viewer_id) DO UPDATE SET expires_at = NULL, created_at = NOW()""",
              (stid, t["id"]))
            q("UPDATE chat_messages SET deleted = TRUE WHERE stream_id = %s AND viewer_id = %s", (sid, t["id"]))
            return ok(T("{name} заблокирован в чате этого канала.", name=t["username"]))
        if cmd == "/unban":
            q("DELETE FROM chat_bans WHERE streamer_id = %s AND viewer_id = %s", (stid, t["id"]))
            return ok(T("{name} разблокирован.", name=t["username"]))
        if cmd == "/mod":
            if is_owner:
                return no(T("Стример и так главный в чате"))
            q("""INSERT INTO moderators (streamer_id, viewer_id) VALUES (%s, %s)
                 ON CONFLICT (streamer_id, viewer_id) DO NOTHING""", (stid, t["id"]))
            return ok(T("{name} теперь модератор.", name=t["username"]))
        q("DELETE FROM moderators WHERE streamer_id = %s AND viewer_id = %s", (stid, t["id"]))
        return ok(T("{name} больше не модератор.", name=t["username"]))
    if cmd == "/delete":
        q("UPDATE chat_messages SET deleted = TRUE WHERE id = %s AND stream_id = %s",
          (int(args[0]) if args and args[0].isdigit() else 0, sid))
        return ok(T("Сообщение удалено."))
    if cmd == "/clear":
        q("UPDATE chat_messages SET deleted = TRUE WHERE stream_id = %s", (sid,))
        return ok(T("Чат очищен."))
    if cmd in ("/slow", "/slowoff"):
        sec = 0
        if cmd == "/slow":
            sec = int(args[0]) if args and args[0].isdigit() else 30
            sec = min(max(sec, 1), 120)
        q("UPDATE v_channel_settings SET slow_mode = %s WHERE id = %s", (sec, stid))
        return ok(T("Медленный режим: {sec} сек.", sec=sec) if sec else T("Медленный режим выключен."))
    if cmd in ("/followers", "/followersoff"):
        mins = None
        if cmd == "/followers":
            mins = int(args[0]) if args and args[0].isdigit() else 0
            mins = min(mins, 129600)
        q("UPDATE v_channel_settings SET followers_only = %s WHERE id = %s", (mins, stid))
        return ok(T("Чат только для подписчиков.") if mins is not None else T("Чат открыт для всех."))
    return no(T("Неизвестная команда. Напиши /help"))


@app.post("/stream/<int:sid>/chat")
def chat(sid):
    a = account()
    text = request.form.get("text", "").strip()[:300]
    if not a:
        return jsonify(ok=False, error=T("Войди в аккаунт, чтобы писать в чат")), 401
    if not text:
        return jsonify(ok=False), 400
    s = q(CHAT_STATE, (sid,), one=True)
    if not s or not s["live"]:
        return jsonify(ok=False, error=T("Эфир завершён, чат закрыт")), 400
    role = chat_role(s, a)
    if text.startswith("/") and not text.lower().startswith("/me "):
        return chat_command(s, role, text)
    if role not in ("streamer", "mod"):
        ban = q("""SELECT expires_at FROM chat_bans
                   WHERE streamer_id = %s AND viewer_id = %s AND (expires_at IS NULL OR expires_at > NOW())""",
                (s["streamer_id"], a["vid"]), one=True)
        if ban:
            return jsonify(ok=False, error=T("Ты заблокирован в чате этого канала") +
                           (T(" навсегда") if ban["expires_at"] is None else T(", попробуй позже"))), 403
        fo = s["followers_only"]
        if fo is not None and not q(
                f"""SELECT 1 FROM follows WHERE viewer_id = %s AND streamer_id = %s
                    AND followed_at <= NOW() - INTERVAL '{int(fo)} minutes'""", (a["vid"], s["streamer_id"]), one=True):
            return jsonify(ok=False, error=T("Чат только для подписчиков") +
                           (T(" (подписка от {fo} мин)", fo=fo) if fo else "") + T(". Нажми «Подписаться».")), 403
        gap = max(int(s["slow_mode"] or 0), 1)
        if q(f"""SELECT 1 FROM chat_messages WHERE stream_id = %s AND viewer_id = %s
                 AND sent_at > NOW() - INTERVAL '{gap} seconds' LIMIT 1""", (sid, a["vid"]), one=True):
            return jsonify(ok=False, error=T("Медленный режим: одно сообщение в {gap} сек.", gap=gap) if gap > 1
                           else T("Не так быстро, подожди секунду")), 429
    ensure_chat_parts()  # первое сообщение нового месяца: часть на этот месяц уже должна быть
    r = q("INSERT INTO chat_messages (stream_id, viewer_id, text) VALUES (%s, %s, %s) RETURNING id",
          (sid, a["vid"], text), one=True)
    return jsonify(ok=True, id=r["id"])


@app.post("/poll/<int:pid>/vote")
def poll_vote(pid):
    a = account()
    if not a:
        return jsonify(ok=False, error=T("Войди в аккаунт, чтобы голосовать")), 401
    try:
        oid = int(request.form.get("option", ""))
    except ValueError:
        return jsonify(ok=False, error=T("Выбери вариант")), 400
    if not q("SELECT 1 FROM polls WHERE id = %s AND ends_at > NOW()", (pid,), one=True):
        return jsonify(ok=False, error=T("Опрос уже завершён")), 400
    if not q("SELECT 1 FROM poll_options WHERE id = %s AND poll_id = %s", (oid, pid), one=True):
        return jsonify(ok=False, error=T("Нет такого варианта")), 400
    q("""INSERT INTO poll_votes (poll_id, viewer_id, option_id) VALUES (%s, %s, %s)
         ON CONFLICT (poll_id, viewer_id) DO NOTHING""", (pid, a["vid"], oid))
    return jsonify(ok=True)


@app.post("/stream/<int:sid>/donate")
def donate(sid):
    ajax = request.headers.get("X-Requested-With") == "fetch"

    def reply(ok, msg, code=200):
        if ajax:
            return jsonify(ok=ok, msg=msg), code
        flash(msg, "ok" if ok else "err")
        return redirect(url_for("stream", sid=sid))

    u = need("viewer")
    if not u:
        if ajax:
            return jsonify(ok=False, msg=T("Чтобы донатить, войди в аккаунт"), login=True), 401
        flash(T("Чтобы донатить, войди в аккаунт"), "err")
        return redirect(url_for("login"))
    s = q("SELECT streamer_id FROM streams WHERE id = %s AND ended_at IS NULL", (sid,), one=True)
    if not s:
        return reply(False, T("Эфир уже завершён, донат не отправлен"), 400)
    try:
        amount = Decimal(request.form.get("amount", "").replace(",", ".").replace(" ", "")).quantize(Decimal("0.01"))
        good = amount.is_finite() and 0 < amount <= 1000000
    except InvalidOperation:
        good = False
    if not good:
        return reply(False, T("Сумма должна быть больше нуля и не больше 1 000 000"), 400)
    q("INSERT INTO donations (stream_id, viewer_id, amount, message) VALUES (%s, %s, %s, %s)",
      (sid, u["id"], amount, request.form.get("message", "").strip()[:200] or None))
    notify_streamer(s["streamer_id"], "donate", f"{u['name']} задонатил {money(amount)} ₸", f"/stream/{sid}")
    return reply(True, T("Донат отправлен"))


@app.post("/follow/<int:stid>")
def follow(stid):
    ajax = request.headers.get("X-Requested-With") == "fetch"
    u = need("viewer")
    if not u:
        if ajax:
            return jsonify(ok=False, msg=T("Чтобы подписаться, войди в аккаунт"), login=True), 401
        flash(T("Чтобы подписаться, войди в аккаунт"), "err")
        return redirect(url_for("login"))
    if not q("SELECT 1 FROM streamers WHERE id = %s", (stid,), one=True):
        abort(404)
    if stid == session["user"].get("sid"):
        if ajax:
            return jsonify(ok=False, msg=T("Нельзя подписаться на самого себя")), 400
        flash(T("Нельзя подписаться на самого себя"), "err")
        return redirect(request.referrer or url_for("home"))
    if q("SELECT 1 FROM follows WHERE viewer_id = %s AND streamer_id = %s", (u["id"], stid), one=True):
        q("DELETE FROM follows WHERE viewer_id = %s AND streamer_id = %s", (u["id"], stid))
        now_following, msg = False, T("Ты отписался")
    else:
        q("INSERT INTO follows (viewer_id, streamer_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (u["id"], stid))
        notify_streamer(stid, "follow", f"{u['name']} теперь следит за каналом", f"/u/{u['name']}", dedupe=True)
        now_following, msg = True, T("Ты подписался")
    if ajax:
        n = q("SELECT COUNT(*) AS n FROM follows WHERE streamer_id = %s", (stid,), one=True)["n"]
        return jsonify(ok=True, following=now_following, followers=n, msg=msg)
    flash(msg, "ok")
    return redirect(request.referrer or url_for("home"))


@app.route("/me")
def profile():
    u = need("viewer")
    if not u:
        return redirect(url_for("login"))
    follows = q("""SELECT st.nickname, f.followed_at,
                     (SELECT s.id FROM streams s WHERE s.streamer_id = st.id AND s.ended_at IS NULL LIMIT 1) AS live_id
                   FROM follows f JOIN streamers st ON st.id = f.streamer_id
                   WHERE f.viewer_id = %s ORDER BY f.followed_at DESC""", (u["id"],))
    dons = q("""SELECT st.nickname, s.title, d.amount, d.created_at
                FROM donations d JOIN streams s ON s.id = d.stream_id
                JOIN streamers st ON st.id = s.streamer_id
                WHERE d.viewer_id = %s ORDER BY d.created_at DESC""", (u["id"],))
    return render_template("profile.html", follows=follows, dons=dons, total=sum(d["amount"] for d in dons))


# ---------- уведомления ----------

@app.route("/notifications")
def notifications():
    a = account()
    if not a:
        return redirect(url_for("login"))
    items = q("""SELECT id, kind, text, is_read, CAST(EXTRACT(EPOCH FROM (NOW() - created_at)) AS INTEGER) AS age
                 FROM notifications WHERE viewer_id = %s ORDER BY id DESC LIMIT 100""", (a["vid"],))
    return render_template("notifications.html", items=items)


@app.post("/notifications/read")
def notifications_read():
    a = account()
    if a:
        q("UPDATE notifications SET is_read = TRUE WHERE viewer_id = %s AND NOT is_read", (a["vid"],))
    return redirect(request.referrer or url_for("notifications"))


@app.route("/n/<int:nid>")
def notification_go(nid):
    a = account()
    if not a:
        return redirect(url_for("login"))
    r = q("UPDATE notifications SET is_read = TRUE WHERE id = %s AND viewer_id = %s RETURNING link",
          (nid, a["vid"]), one=True)
    return redirect((r or {}).get("link") or url_for("notifications"))


# ---------- настройки аккаунта ----------

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def account():
    """Текущий аккаунт: id зрителя, id стримера, имя. None, если не вошёл."""
    u = session.get("user")
    if not u or "vid" not in u:
        return None
    return dict(vid=u["vid"], sid=u["sid"], name=u["name"])


@app.route("/settings")
def settings():
    a = account()
    if not a:
        return redirect(url_for("login"))
    row = q("SELECT username, email FROM viewers WHERE id = %s", (a["vid"],), one=True)
    img = q("SELECT avatar, banner, bio FROM streamers WHERE id = %s", (a["sid"],), one=True)
    return render_template("settings.html", acc=row, img=img, a=a, themes=THEMES)


@app.post("/settings/nick")
def settings_nick():
    a = account()
    if not a:
        return redirect(url_for("login"))
    name = request.form.get("name", "").strip()
    if not name or len(name) > 50:  # остальное (длина 3–25, символы) проверяет ограничение в базе
        flash(T(NICK_RULE), "err")
        return redirect(url_for("settings"))
    if name == a["name"]:
        flash(T("Это и есть твой текущий ник"), "err")
        return redirect(url_for("settings"))
    busy = q("""SELECT 1 FROM viewers WHERE LOWER(username) = LOWER(%s) AND id <> %s
                UNION ALL
                SELECT 1 FROM streamers WHERE LOWER(nickname) = LOWER(%s) AND id <> %s""",
             (name, a["vid"], name, a["sid"]), one=True)
    if busy:
        flash(T("Такой ник уже занят, выбери другой"), "err")
        return redirect(url_for("settings"))
    # аккаунт состоит из двух строк (зритель и стример), меняем обе в одной транзакции
    q("""WITH v AS (UPDATE viewers SET username = %s WHERE id = %s),
              s AS (UPDATE streamers SET nickname = %s WHERE id = %s)
         SELECT 1""", (name, a["vid"], name, a["sid"]))
    session["user"] = dict(session["user"], name=name)
    flash(T("Ник изменён"), "ok")
    return redirect(url_for("settings"))


@app.post("/settings/password")
def settings_password():
    a = account()
    if not a:
        return redirect(url_for("login"))
    old = request.form.get("old", "")
    new = request.form.get("new", "")
    row = q("SELECT password_hash FROM viewers WHERE id = %s", (a["vid"],), one=True)
    if not row or not check_password_hash(row["password_hash"], old):
        flash(T("Текущий пароль неверный"), "err")
    elif len(new) < 4:
        flash(T("Новый пароль должен быть не короче 4 символов"), "err")
    elif new != request.form.get("new2", ""):
        flash(T("Новые пароли не совпадают"), "err")
    elif check_password_hash(row["password_hash"], new):
        flash(T("Новый пароль совпадает с текущим"), "err")
    else:
        h = generate_password_hash(new)
        q("""WITH v AS (UPDATE viewers SET password_hash = %s WHERE id = %s),
                  s AS (UPDATE streamers SET password_hash = %s WHERE id = %s)
             SELECT 1""", (h, a["vid"], h, a["sid"]))
        flash(T("Пароль изменён"), "ok")
    return redirect(url_for("settings"))


@app.post("/settings/email")
def settings_email():
    a = account()
    if not a:
        return redirect(url_for("login"))
    if request.form.get("action") == "unlink":
        q("UPDATE viewers SET email = NULL WHERE id = %s", (a["vid"],))
        flash(T("Почта отвязана"), "ok")
        return redirect(url_for("settings"))
    email = request.form.get("email", "").strip().lower()
    if len(email) > 255 or not EMAIL_RE.match(email):
        flash(T("Введи корректную почту, например name@mail.com"), "err")
    elif q("SELECT 1 FROM viewers WHERE LOWER(email) = %s AND id <> %s", (email, a["vid"]), one=True):
        flash(T("Эта почта уже привязана к другому аккаунту"), "err")
    else:
        q("UPDATE viewers SET email = %s WHERE id = %s", (email, a["vid"]))
        flash(T("Почта привязана"), "ok")
    return redirect(url_for("settings"))


def drop_file(path):
    """Удаляет старую загруженную картинку (только из папки static/avatars)."""
    if path and path.startswith("avatars/"):
        try:
            os.remove(os.path.join(app.root_path, "static", path))
        except OSError:
            pass


@app.post("/settings/image/<kind>")
def settings_image(kind):
    a = account()
    if not a or kind not in ("avatar", "banner"):
        return redirect(url_for("settings"))
    old = q(f"SELECT {kind} AS p FROM streamers WHERE id = %s", (a["sid"],), one=True)["p"]
    if request.form.get("action") == "reset":
        new, msg = None, T("Картинка сброшена")
    else:
        f = request.files.get("file")
        if not f or not f.filename:
            flash(T("Выбери файл"), "err")
            return redirect(url_for("settings"))
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in IMG_EXT:
            flash(T("Нужна картинка: png, jpg, webp или gif"), "err")
            return redirect(url_for("settings"))
        name = uuid.uuid4().hex + ext
        f.save(os.path.join(UPLOADS, name))
        new, msg = "avatars/" + name, T("Аватарка обновлена") if kind == "avatar" else T("Баннер обновлён")
    q(f"UPDATE streamers SET {kind} = %s WHERE id = %s", (new, a["sid"]))
    drop_file(old)
    flash(msg, "ok")
    return redirect(url_for("settings"))


@app.post("/settings/theme")
def settings_theme():
    t = request.form.get("t")
    resp = redirect(url_for("settings"))
    if t in THEMES:
        resp.set_cookie("theme", t, max_age=365 * 24 * 3600)
    return resp


# ---------- видео: прокси к MediaMTX (HLS), чтобы всё шло через порт сайта ----------

@app.route("/hls/<path:p>")
def hls_proxy(p):
    url = "http://127.0.0.1:8888/" + p
    if request.query_string:
        url += "?" + request.query_string.decode()
    try:
        r = urllib.request.urlopen(url, timeout=30)
        body, code, ctype = r.read(), r.status, r.headers.get("Content-Type", "application/octet-stream")
    except urllib.error.HTTPError as e:
        body, code, ctype = e.read(), e.code, e.headers.get("Content-Type", "text/plain")
    except Exception:
        return T("MediaMTX недоступен"), 502
    return Response(body, status=code, content_type=ctype, headers={"Cache-Control": "no-store"})


@app.post("/whep/<path:p>")
def whep_proxy(p):
    """WebRTC-приём видео идёт через сайт (HTTPS), а не напрямую на порт 8889."""
    if not re.fullmatch(r"streamer_\d+(_opus)?/whep", p):
        abort(404)
    req = urllib.request.Request("http://127.0.0.1:8889/" + p, data=request.get_data(), method="POST",
                                 headers={"Content-Type": request.content_type or "application/sdp"})
    try:
        r = urllib.request.urlopen(req, timeout=15)
        body, code, ctype = r.read(), r.status, r.headers.get("Content-Type", "application/sdp")
    except urllib.error.HTTPError as e:
        body, code, ctype = e.read(), e.code, e.headers.get("Content-Type", "text/plain")
    except Exception:
        return T("MediaMTX недоступен"), 502
    return Response(body, status=code, content_type=ctype)


def pub_key(sid, nonce=None):
    """Секретная часть ключа потока: без неё нельзя вещать на чужой канал. Сброс ключа меняет nonce."""
    if nonce is None:
        nonce = (q("SELECT key_nonce FROM streamers WHERE id = %s", (sid,), one=True) or {}).get("key_nonce") or 0
    msg = f"publish:{sid}" if not nonce else f"publish:{sid}:{nonce}"
    return hmac.new(app.secret_key.encode(), msg.encode(), hashlib.sha256).hexdigest()[:20]


app.jinja_env.globals["pub_key"] = pub_key


@app.post("/mtx-auth")
def mtx_auth():
    """MediaMTX спрашивает здесь, можно ли публиковать поток (смотреть можно всем)."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        abort(404)
    d = request.get_json(silent=True) or {}
    if d.get("action") != "publish":
        return "", 200
    if re.fullmatch(r"streamer_\d+_opus", d.get("path", "")):  # перекодированный звук от ffmpeg на сервере
        return "", (200 if d.get("ip") in ("127.0.0.1", "::1") else 401)
    m = re.fullmatch(r"streamer_(\d+)", d.get("path", ""))
    ok = bool(m) and hmac.compare_digest(str(d.get("password") or ""), pub_key(int(m.group(1))))
    return "", (200 if ok else 401)


# ---------- студия стримера ----------

def overlay_key(sid):
    """Секретная часть ссылки на алерты для OBS."""
    return hmac.new(app.secret_key.encode(), f"overlay:{sid}".encode(), hashlib.sha256).hexdigest()[:20]


def week_chart(rows, days):
    """Данные для столбиков за 7 дней: пропущенные дни получают ноль."""
    m = {str(r["day"])[:10]: float(r["v"] or 0) for r in rows}
    vals = [m.get(d.strftime("%Y-%m-%d"), 0) for d in days]
    top = max(vals) or 1
    return [dict(label=d.strftime("%d.%m"), v=v, h=round(v / top * 100) if v else 0) for d, v in zip(days, vals)]


@app.route("/studio")
def studio():
    u = need("streamer")
    if not u:
        flash(T("Чтобы открыть студию, войди в аккаунт"), "err")
        return redirect(url_for("login"))
    i = dict(i=u["id"])
    cur = q("SELECT s.id, s.title, s.category_id, s.peak_viewers, COALESCE(s.views, 0) AS views, " + VNOW + " AS viewers, "
            "CAST(EXTRACT(EPOCH FROM (NOW() - s.started_at)) AS INTEGER) AS elapsed "
            "FROM streams s WHERE s.streamer_id = %s AND s.ended_at IS NULL", (u["id"],), one=True)
    cfg = q("SELECT slow_mode, followers_only, key_nonce FROM streamers WHERE id = %s", (u["id"],), one=True)
    today = datetime.strptime(str(q("SELECT DATE(NOW()) AS d", one=True)["d"])[:10], "%Y-%m-%d")
    days = [today - timedelta(days=k) for k in range(6, -1, -1)]
    dons_week = week_chart(q("""SELECT DATE(d.created_at) AS day, SUM(d.amount) AS v
                                FROM donations d JOIN streams s ON s.id = d.stream_id
                                WHERE s.streamer_id = %s AND DATE(d.created_at) >= DATE(NOW() - INTERVAL '6 days')
                                GROUP BY DATE(d.created_at)""", (u["id"],)), days)
    fol_week = week_chart(q("""SELECT DATE(followed_at) AS day, COUNT(*) AS v FROM follows
                               WHERE streamer_id = %s AND DATE(followed_at) >= DATE(NOW() - INTERVAL '6 days')
                               GROUP BY DATE(followed_at)""", (u["id"],)), days)
    return render_template(
        "studio.html", cur=cur, cfg=cfg, dons_week=dons_week, fol_week=fol_week,
        cats=q("SELECT id, name FROM categories ORDER BY name"),
        streams=q("""SELECT s.id, s.title, c.name AS category, s.started_at, s.ended_at, s.peak_viewers,
                            COALESCE(s.views, 0) AS views
                     FROM streams s JOIN categories c ON c.id = s.category_id
                     WHERE s.streamer_id = %s ORDER BY s.started_at DESC LIMIT 30""", (u["id"],)),
        dons=q("""SELECT donor AS username, amount, message, stream_title AS title, created_at
                  FROM v_donation_feed
                  WHERE streamer_id = %s ORDER BY created_at DESC LIMIT 15""", (u["id"],)),
        fol=q("""SELECT v.username, f.followed_at FROM follows f JOIN viewers v ON v.id = f.viewer_id
                 WHERE f.streamer_id = %s ORDER BY f.followed_at DESC LIMIT 50""", (u["id"],)),
        stats=q("""SELECT (SELECT COUNT(*) FROM streams WHERE streamer_id = %(i)s) AS streams,
                          (SELECT COALESCE(SUM(d.amount), 0) FROM donations d
                             JOIN streams s ON s.id = d.stream_id WHERE s.streamer_id = %(i)s) AS total,
                          (SELECT COUNT(*) FROM follows WHERE streamer_id = %(i)s) AS followers,
                          (SELECT COALESCE(SUM(views), 0) FROM streams WHERE streamer_id = %(i)s) AS views""",
                i, one=True),
        mods=q("""SELECT v.id, v.username FROM moderators m JOIN viewers v ON v.id = m.viewer_id
                  WHERE m.streamer_id = %s ORDER BY v.username""", (u["id"],)),
        appeals=q("""SELECT ap.id, ap.text, ap.created_at, v.username FROM ban_appeals ap
                     JOIN viewers v ON v.id = ap.viewer_id
                     WHERE ap.streamer_id = %s AND ap.status = 'new' ORDER BY ap.id""", (u["id"],)),
        bans=q("""SELECT v.id, v.username, b.expires_at FROM chat_bans b JOIN viewers v ON v.id = b.viewer_id
                  WHERE b.streamer_id = %s AND (b.expires_at IS NULL OR b.expires_at > NOW())
                  ORDER BY b.created_at DESC""", (u["id"],)),
        poll=poll_state(cur["id"], None) if cur else None,
        key=pub_key(u["id"], cfg["key_nonce"]),
        overlay=url_for("overlay", sid=u["id"], key=overlay_key(u["id"]), lang=cur_lang(), _external=True))


STATS_SQL = """
SELECT s.id, s.title, c.name AS category, s.started_at, s.peak_viewers,
       COUNT(d.id)                         AS donations,
       COALESCE(SUM(d.amount), 0)          AS total,
       STRING_AGG(DISTINCT v.username, ', ') AS donors
FROM streams s
JOIN categories c   ON c.id = s.category_id
{join} donations d  ON d.stream_id = s.id AND d.amount >= %(min)s
{join} viewers v    ON v.id = d.viewer_id
WHERE s.streamer_id = %(sid)s
  AND (%(cat)s = 0 OR s.category_id = %(cat)s)
GROUP BY s.id, c.name
ORDER BY s.started_at DESC"""


@app.route("/studio/stats")
def studio_stats():
    """Статистика по эфирам: streams + categories + donations + viewers в одном запросе.
    Галочка «все эфиры» выбирает LEFT JOIN (эфиры без донатов тоже видны) или INNER JOIN (только с донатами)."""
    u = need("streamer")
    if not u:
        return redirect(url_for("login"))
    f = dict(sid=u["id"], cat=request.args.get("cat", 0, type=int),
             min=max(0, request.args.get("min", 0, type=float)))
    show_all = "1" in request.args.getlist("all") or "all" not in request.args  # по умолчанию все эфиры
    rows = q(STATS_SQL.format(join="LEFT JOIN" if show_all else "JOIN"), f)
    return render_template("stats.html", rows=rows, f=f, show_all=show_all,
                           cats=q("SELECT id, name FROM categories ORDER BY name"),
                           sum_total=sum(r["total"] for r in rows), sum_cnt=sum(r["donations"] for r in rows))


BEST_SQL = """
SELECT s.id, s.title, c.name AS category, s.started_at, s.peak_viewers,
       (SELECT COUNT(*) FROM chat_messages m
         WHERE m.stream_id = s.id AND NOT m.deleted)          AS messages,
       ROUND(ca.avg_peak, 1)                                  AS cat_avg
FROM streams s
JOIN categories c ON c.id = s.category_id
JOIN (SELECT category_id, AVG(peak_viewers) AS avg_peak
        FROM streams
       WHERE streamer_id = %(sid)s
       GROUP BY category_id) ca ON ca.category_id = s.category_id
WHERE s.streamer_id = %(sid)s
  AND (NOT %(above)s OR s.peak_viewers >
        (SELECT AVG(peak_viewers) FROM streams WHERE streamer_id = %(sid)s))
  AND (%(who)s = '' OR s.id IN (
        SELECT m.stream_id FROM chat_messages m JOIN viewers v ON v.id = m.viewer_id
         WHERE v.username ILIKE %(who)s
        UNION
        SELECT d.stream_id FROM donations d JOIN viewers v ON v.id = d.viewer_id
         WHERE v.username ILIKE %(who)s))
ORDER BY s.peak_viewers DESC, s.started_at DESC"""


@app.route("/studio/best")
def studio_best():
    """Лучшие эфиры: сравнение со средним пиком, средний пик по категории, число сообщений,
    поиск эфиров, где был зритель (писал в чат или донатил)."""
    u = need("streamer")
    if not u:
        return redirect(url_for("login"))
    who = request.args.get("who", "").strip()[:50]
    like = who.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")  # ищем текст как есть
    f = dict(sid=u["id"], above=request.args.get("above") == "1", who=f"%{like}%" if who else "")
    rows = q(BEST_SQL, f)
    avg = q("SELECT ROUND(AVG(peak_viewers), 1) AS a FROM streams WHERE streamer_id = %s", (u["id"],), one=True)["a"]
    return render_template("best.html", rows=rows, who=who, above=f["above"], avg=avg)


@app.post("/studio/start")
def start_stream():
    u = need("streamer")
    title = request.form.get("title", "").strip()[:100]
    cat = request.form.get("category", type=int)
    if not u or not title or not cat:
        flash(T("Введи название стрима"), "err")
        return redirect(url_for("studio"))
    if q("SELECT 1 FROM streams WHERE streamer_id = %s AND ended_at IS NULL", (u["id"],), one=True):
        flash(T("Эфир уже идёт, сначала заверши его"), "err")
        return redirect(url_for("studio"))
    cover = None
    f = request.files.get("cover")
    if f and f.filename:
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in IMG_EXT:
            flash(T("Нужна картинка: png, jpg, webp или gif"), "err")
            return redirect(url_for("studio"))
        name = uuid.uuid4().hex + ext
        f.save(os.path.join(COVERS, name))
        cover = "covers/" + name
    r = q("""INSERT INTO streams (streamer_id, category_id, title, started_at, cover)
             VALUES (%s, %s, %s, NOW(), %s) RETURNING id""",
          (u["id"], cat, title, cover), one=True)
    try:  # подписчики получают уведомление, что канал в эфире
        q("""INSERT INTO notifications (viewer_id, kind, text, link)
             SELECT f.viewer_id, 'live', %s, %s FROM follows f WHERE f.streamer_id = %s""",
          (f"{u['name']} начал стрим: {title}"[:300], f"/stream/{r['id']}", u["id"]))
    except psycopg2.Error:
        pass
    return redirect(url_for("stream", sid=r["id"]))


@app.post("/studio/end")
def end_stream():
    u = need("streamer")
    if u:
        for r in q("UPDATE streams SET ended_at = NOW() WHERE streamer_id = %s AND ended_at IS NULL RETURNING id", (u["id"],)):
            q("DELETE FROM watchers WHERE stream_id = %s", (r["id"],))
            q("UPDATE polls SET ends_at = NOW() WHERE stream_id = %s AND ends_at > NOW()", (r["id"],))
        flash(T("Эфир завершён"), "ok")
    return redirect(url_for("studio"))


@app.post("/studio/update")
def studio_update():
    u = need("streamer")
    title = request.form.get("title", "").strip()[:100]
    cat = request.form.get("category", type=int)
    if not u:
        return redirect(url_for("login"))
    if not title or not cat:
        flash(T("Название не может быть пустым"), "err")
    else:
        q("UPDATE streams SET title = %s, category_id = %s WHERE streamer_id = %s AND ended_at IS NULL",
          (title, cat, u["id"]))
        flash(T("Название и категория обновлены прямо во время эфира"), "ok")
    return redirect(url_for("studio"))


@app.post("/studio/chat")
def studio_chat():
    u = need("streamer")
    if not u:
        return redirect(url_for("login"))
    slow = request.form.get("slow", type=int)
    if slow not in (0, 3, 5, 10, 30, 60):
        slow = 0
    fo = request.form.get("fo", "off")
    fo_val = int(fo) if fo.isdigit() and int(fo) in (0, 10, 60, 1440, 10080) else None
    # ПР9: изменение данных через представление по одной таблице (в нём нет пароля и ключа потока)
    q("UPDATE v_channel_settings SET slow_mode = %s, followers_only = %s WHERE id = %s", (slow, fo_val, u["id"]))
    flash(T("Настройки чата сохранены"), "ok")
    return redirect(url_for("studio"))


@app.post("/studio/mod/add")
def studio_mod_add():
    u = need("streamer")
    if not u:
        return redirect(url_for("login"))
    t = find_viewer(request.form.get("name", ""))
    if not t:
        flash(T("Пользователя с таким ником нет"), "err")
    elif t["id"] == session["user"]["vid"]:
        flash(T("Ты и так хозяин канала"), "err")
    else:
        q("""INSERT INTO moderators (streamer_id, viewer_id) VALUES (%s, %s)
             ON CONFLICT (streamer_id, viewer_id) DO NOTHING""", (u["id"], t["id"]))
        flash(T("{name} теперь модератор твоего чата", name=t["username"]), "ok")
    return redirect(url_for("studio"))


@app.post("/studio/mod/remove/<int:vid>")
def studio_mod_remove(vid):
    u = need("streamer")
    if u:
        q("DELETE FROM moderators WHERE streamer_id = %s AND viewer_id = %s", (u["id"], vid))
        flash(T("Модератор убран"), "ok")
    return redirect(url_for("studio"))


@app.post("/studio/unban/<int:vid>")
def studio_unban(vid):
    u = need("streamer")
    if u:
        q("DELETE FROM chat_bans WHERE streamer_id = %s AND viewer_id = %s", (u["id"], vid))
        flash(T("Пользователь разблокирован"), "ok")
    return redirect(url_for("studio"))


@app.post("/studio/key/reset")
def studio_key_reset():
    u = need("streamer")
    if u:
        q("UPDATE streamers SET key_nonce = key_nonce + 1 WHERE id = %s", (u["id"],))
        flash(T("Ключ потока сброшен. Старый больше не работает, вставь новый ключ в OBS."), "ok")
    return redirect(url_for("studio"))


@app.post("/studio/poll")
def studio_poll():
    u = need("streamer")
    if not u:
        return redirect(url_for("login"))
    cur = q("SELECT id FROM streams WHERE streamer_id = %s AND ended_at IS NULL", (u["id"],), one=True)
    question = request.form.get("question", "").strip()[:120]
    options = [o.strip()[:60] for o in request.form.getlist("opt") if o.strip()][:4]
    mins = request.form.get("minutes", type=int)
    if mins not in (1, 2, 5, 10):
        mins = 2
    if not cur:
        flash(T("Опрос можно запустить только во время эфира"), "err")
    elif len(question) < 3 or len(options) < 2:
        flash(T("Нужен вопрос и минимум два варианта ответа"), "err")
    elif q("SELECT 1 FROM polls WHERE stream_id = %s AND ends_at > NOW()", (cur["id"],), one=True):
        flash(T("Сначала заверши текущий опрос"), "err")
    else:
        with tx() as c:  # опрос и его варианты создаются вместе
            c.execute(f"""INSERT INTO polls (stream_id, question, ends_at)
                          VALUES (%s, %s, NOW() + INTERVAL '{mins} minutes') RETURNING id""", (cur["id"], question))
            pid = c.fetchone()["id"]
            for o in options:
                c.execute("INSERT INTO poll_options (poll_id, text) VALUES (%s, %s)", (pid, o))
        flash(T("Опрос запущен, зрители видят его над чатом"), "ok")
    return redirect(url_for("studio"))


@app.post("/studio/poll/end")
def studio_poll_end():
    u = need("streamer")
    if u:
        q("""UPDATE polls SET ends_at = NOW() WHERE ends_at > NOW()
             AND stream_id IN (SELECT id FROM streams WHERE streamer_id = %s)""", (u["id"],))
        flash(T("Опрос завершён"), "ok")
    return redirect(url_for("studio"))


# ---------- алерты для OBS: донаты и новые подписчики ----------

@app.route("/overlay/<int:sid>")
def overlay(sid):
    key = request.args.get("key", "")
    if not hmac.compare_digest(key, overlay_key(sid)):
        abort(404)
    return render_template("overlay.html", sid=sid, key=key)


@app.route("/api/overlay/<int:sid>")
def api_overlay(sid):
    if not hmac.compare_digest(request.args.get("key", ""), overlay_key(sid)):
        abort(404)
    d, f = request.args.get("d", type=int), request.args.get("f")
    if d is None:  # первая загрузка: запоминаем, что уже было, старые алерты не показываем
        r = q("""SELECT COALESCE(MAX(d.id), 0) AS m FROM donations d JOIN streams s ON s.id = d.stream_id
                 WHERE s.streamer_id = %s""", (sid,), one=True)
        fr = q("SELECT MAX(followed_at) AS m FROM follows WHERE streamer_id = %s", (sid,), one=True)
        return jsonify(d=r["m"], f=str(fr["m"] or "1970-01-01 00:00:00"), alerts=[])
    dons = q("""SELECT d.id, d.amount, d.message, v.username FROM donations d
                JOIN streams s ON s.id = d.stream_id JOIN viewers v ON v.id = d.viewer_id
                WHERE s.streamer_id = %s AND d.id > %s ORDER BY d.id LIMIT 10""", (sid, d))
    fl = q("""SELECT v.username, f.followed_at FROM follows f JOIN viewers v ON v.id = f.viewer_id
              WHERE f.streamer_id = %s AND f.followed_at > %s ORDER BY f.followed_at LIMIT 10""",
           (sid, f or "1970-01-01 00:00:00"))
    alerts = [dict(k="f", u=r["username"]) for r in fl] + \
             [dict(k="d", u=r["username"], a=money(r["amount"]), x=r["message"] or "") for r in dons]
    return jsonify(d=dons[-1]["id"] if dons else d, f=str(fl[-1]["followed_at"]) if fl else (f or ""), alerts=alerts)


# ---------- описание канала и страницы ошибок ----------

@app.post("/settings/bio")
def settings_bio():
    a = account()
    if not a:
        return redirect(url_for("login"))
    q("UPDATE v_channel_settings SET bio = %s WHERE id = %s", (request.form.get("bio", "").strip()[:500] or None, a["sid"]))
    flash(T("Описание канала сохранено"), "ok")
    return redirect(url_for("settings"))


@app.errorhandler(404)
def not_found(e):
    try:
        return render_template("error.html", code=404, title=T("Здесь ничего нет"),
                               text=T("Такой страницы не существует, или её уже удалили.")), 404
    except Exception:
        return T("404: страница не найдена"), 404


@app.errorhandler(500)
def server_error(e):
    return (f"<!doctype html><meta charset=utf-8><title>{T('Ошибка')}</title>"
            "<body style='font-family:sans-serif;background:#0e0e10;color:#efeff1;text-align:center;padding:80px'>"
            f"<h1>{T('Что-то сломалось на сервере')}</h1><p>{T('Попробуй обновить страницу через минуту.')}</p>"
            f"<a href='/' style='color:#9147ff'>{T('На главную')}</a>"), 500


# ---------- язык, конфиденциальность, жалобы, обжалования, отзывы, админка ----------

@app.route("/lang/<code>")
def set_lang(code):
    nxt = request.args.get("next", "/")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    resp = redirect(nxt)
    if code in LANGS:
        resp.set_cookie("lang", code, max_age=365 * 24 * 3600, samesite="Lax")
    return resp


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


REASONS = {"spam": "Спам или реклама", "abuse": "Оскорбления и травля", "hate": "Разжигание ненависти",
           "violence": "Насилие или угрозы", "adult": "Контент 18+", "scam": "Мошенничество",
           "other": "Другое"}
KINDS = {"channel": "Канал", "user": "Зритель в чате", "stream": "Эфир"}
REPORT_STATUS = {"new": "на рассмотрении", "resolved": "решена", "rejected": "отклонена"}
APPEAL_STATUS = {"new": "на рассмотрении", "accepted": "принято", "rejected": "отклонено"}
app.jinja_env.globals.update(REASONS=REASONS, KINDS=KINDS, REPORT_STATUS=REPORT_STATUS, APPEAL_STATUS=APPEAL_STATUS)


@app.route("/reports", methods=["GET", "POST"])
def reports():
    a = account()
    if not a:
        flash(T("Войди в аккаунт, чтобы отправить жалобу"), "err")
        return redirect(url_for("login"))
    if request.method == "POST":
        kind = request.form.get("kind", "")
        target = request.form.get("target", "").strip()[:100]
        reason = request.form.get("reason", "")
        details = request.form.get("details", "").strip()[:1000] or None
        if kind not in KINDS or reason not in REASONS or not target:
            flash(T("Выбери, на что жалоба, укажи ник или ссылку и причину"), "err")
        elif q("""SELECT 1 FROM reports WHERE reporter_id = %s AND created_at > NOW() - INTERVAL '1 hour'
                  HAVING COUNT(*) >= 10""", (a["vid"],), one=True):
            flash(T("Слишком много жалоб за час, попробуй позже"), "err")
        else:
            m = re.search(r"/stream/(\d+)", target)
            if kind == "stream" and m:
                target = m.group(1)
            r = q("""INSERT INTO reports (reporter_id, target_kind, target, reason, details)
                     VALUES (%s, %s, %s, %s, %s) RETURNING id""", (a["vid"], kind, target, reason, details), one=True)
            flash(T("Жалоба №{n} отправлена. Мы сообщим, когда её рассмотрят.", n=r["id"]), "ok")
        return redirect(url_for("reports"))
    mine = q("""SELECT id, target_kind, target, reason, status, created_at FROM reports
                WHERE reporter_id = %s ORDER BY id DESC LIMIT 30""", (a["vid"],))
    bans = q("""SELECT b.streamer_id, st.nickname, b.expires_at,
                       (SELECT status FROM ban_appeals ap WHERE ap.streamer_id = b.streamer_id
                         AND ap.viewer_id = b.viewer_id ORDER BY ap.id DESC LIMIT 1) AS appeal
                FROM chat_bans b JOIN streamers st ON st.id = b.streamer_id
                WHERE b.viewer_id = %s AND (b.expires_at IS NULL OR b.expires_at > NOW())
                ORDER BY b.created_at DESC""", (a["vid"],))
    appeals = q("""SELECT ap.id, st.nickname, ap.status, ap.created_at FROM ban_appeals ap
                   JOIN streamers st ON st.id = ap.streamer_id WHERE ap.viewer_id = %s
                   ORDER BY ap.id DESC LIMIT 20""", (a["vid"],))
    pre = dict(kind=request.args.get("kind", "channel"), target=request.args.get("target", "")[:100])
    return render_template("reports.html", mine=mine, bans=bans, appeals=appeals, pre=pre)


@app.post("/reports/appeal/<int:stid>")
def appeal(stid):
    a = account()
    if not a:
        return redirect(url_for("login"))
    text = request.form.get("text", "").strip()[:1000]
    ban = q("""SELECT st.nickname FROM chat_bans b JOIN streamers st ON st.id = b.streamer_id
               WHERE b.streamer_id = %s AND b.viewer_id = %s AND (b.expires_at IS NULL OR b.expires_at > NOW())""",
            (stid, a["vid"]), one=True)
    if not ban:
        flash(T("Бана на этом канале нет, обжаловать нечего"), "err")
    elif len(text) < 10:
        flash(T("Напиши хотя бы пару предложений: почему бан стоит снять"), "err")
    elif q("SELECT 1 FROM ban_appeals WHERE streamer_id = %s AND viewer_id = %s AND status = 'new'", (stid, a["vid"]), one=True):
        flash(T("Обжалование уже отправлено, дождись решения стримера"), "err")
    else:
        q("INSERT INTO ban_appeals (streamer_id, viewer_id, text) VALUES (%s, %s, %s)", (stid, a["vid"], text))
        notify_streamer(stid, "appeal", f"{a['name']} обжалует бан в твоём чате", "/studio#appeals")
        flash(T("Обжалование отправлено стримеру {name}", name=ban["nickname"]), "ok")
    return redirect(url_for("reports"))


@app.post("/studio/appeal/<int:aid>/<act>")
def studio_appeal(aid, act):
    u = need("streamer")
    if not u or act not in ("accept", "reject"):
        return redirect(url_for("studio"))
    ap = q("""UPDATE ban_appeals SET status = %s, decided_at = NOW()
              WHERE id = %s AND streamer_id = %s AND status = 'new' RETURNING viewer_id""",
           ("accepted" if act == "accept" else "rejected", aid, u["id"]), one=True)
    if ap:
        if act == "accept":
            q("DELETE FROM chat_bans WHERE streamer_id = %s AND viewer_id = %s", (u["id"], ap["viewer_id"]))
            text = f"Твоё обжалование на канале {u['name']} принято, бан снят"
        else:
            text = f"Твоё обжалование на канале {u['name']} отклонено"
        q("INSERT INTO notifications (viewer_id, kind, text, link) VALUES (%s, 'appeal', %s, '/reports')",
          (ap["viewer_id"], text[:300]))
        flash(T("Бан снят") if act == "accept" else T("Обжалование отклонено"), "ok")
    return redirect(url_for("studio") + "#appeals")


@app.route("/feedback", methods=["GET", "POST"])
def feedback():
    a = account()
    if request.method == "POST":
        if not a:
            return redirect(url_for("login"))
        text = request.form.get("text", "").strip()[:2000]
        rating = request.form.get("rating", type=int)
        if rating not in (1, 2, 3, 4, 5):
            rating = None
        if len(text) < 5:
            flash(T("Напиши хотя бы пару слов"), "err")
        elif q("""SELECT 1 FROM feedback WHERE viewer_id = %s AND created_at > NOW() - INTERVAL '1 hour'
                  HAVING COUNT(*) >= 5""", (a["vid"],), one=True):
            flash(T("Слишком много отзывов за час, попробуй позже"), "err")
        else:
            q("INSERT INTO feedback (viewer_id, rating, text) VALUES (%s, %s, %s)", (a["vid"], rating, text))
            flash(T("Спасибо! Отзыв отправлен."), "ok")
        return redirect(url_for("feedback"))
    return render_template("feedback.html")


@app.route("/admin")
def admin():
    if not is_admin():
        abort(404)
    st = request.args.get("status", "new")
    if st not in REPORT_STATUS:
        st = "new"
    rows = q("""SELECT r.id, r.target_kind, r.target, r.reason, r.details, r.status, r.created_at, v.username AS reporter
                FROM reports r JOIN viewers v ON v.id = r.reporter_id
                WHERE r.status = %s ORDER BY r.id DESC LIMIT 100""", (st,))
    fb = q("""SELECT f.rating, f.text, f.created_at, v.username FROM feedback f
              LEFT JOIN viewers v ON v.id = f.viewer_id ORDER BY f.id DESC LIMIT 50""")
    counts = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) AS n FROM reports GROUP BY status")}
    # ПР9: материализованное представление читается мгновенно, данные на момент последнего REFRESH
    cstats = q("""SELECT category, streams, streamers, views, best_peak, donations, refreshed_at
                  FROM mv_category_stats ORDER BY views DESC, streams DESC, category""")
    return render_template("admin.html", rows=rows, fb=fb, st=st, counts=counts, cstats=cstats)


@app.post("/admin/refresh-stats")
def admin_refresh_stats():
    if not is_admin():
        abort(404)
    # CONCURRENTLY: пока идёт пересчёт, сайт продолжает читать старый результат (нужен уникальный индекс)
    q("SELECT refresh_category_stats()")  # REFRESH MATERIALIZED VIEW CONCURRENTLY от имени владельца
    flash(T("Статистика категорий обновлена"), "ok")
    return redirect(url_for("admin") + "#cstats")


@app.post("/admin/report/<int:rid>/<act>")
def admin_report(rid, act):
    if not is_admin() or act not in ("resolved", "rejected"):
        abort(404)
    r = q("""UPDATE reports SET status = %s, decided_at = NOW() WHERE id = %s AND status = 'new'
             RETURNING reporter_id""", (act, rid), one=True)
    if r:
        q("INSERT INTO notifications (viewer_id, kind, text, link) VALUES (%s, 'report', %s, '/reports')",
          (r["reporter_id"], f"Жалоба №{rid} рассмотрена: {REPORT_STATUS[act]}"))
        flash(T("Жалоба №{n}: {s}", n=rid, s=T(REPORT_STATUS[act])), "ok")
    return redirect(url_for("admin"))


# ---------- шаблоны ----------

BASE = r"""<!doctype html>
<html lang="{{ lang }}" data-theme="{{ theme }}"><head><meta charset="utf-8"><script>window.TRJS={{ js_tr()|tojson }};function L(s){return TRJS[s]||s}</script>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% block title %}StreamHub{% endblock %}</title>
<meta name="theme-color" content="#9147ff">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%239147ff'/%3E%3Cpath d='M9 10h14v9h-5l-3 3v-3H9z' fill='%23fff'/%3E%3C/svg%3E">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;800&family=Manrope:wght@400;600;700&family=Unbounded:wght@600;800&display=swap" rel="stylesheet">
<style>
:root{--bg:#17141f;--panel:#211d2e;--line:#352f49;--text:#ede9f8;--muted:#9b94b3;--live:#ff3d6e;--accent:#8c6bff;--ok:#38d6a6}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 Manrope,system-ui,sans-serif}
a{color:inherit;text-decoration:none}
header{display:flex;align-items:center;gap:20px;padding:14px 28px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:5}
.logo{font:800 20px Unbounded,sans-serif;letter-spacing:-.5px}
.logo i{font-style:normal;color:var(--live)}
header nav{margin-left:auto;display:flex;gap:10px;align-items:center}
.btn{display:inline-block;border:0;border-radius:8px;padding:9px 16px;font:600 14px Manrope,sans-serif;background:var(--accent);color:#fff;cursor:pointer}
.btn.ghost{background:transparent;border:1px solid var(--line);color:var(--text)}
.btn.live{background:var(--live)}
.btn.ok{background:var(--ok);color:#10261f}
.wrap{max-width:1180px;margin:0 auto;padding:24px 28px}
h1,h2{font-family:Unbounded,sans-serif;font-weight:600;margin:0 0 16px}
h1{font-size:24px}h2{font-size:16px}
.cols{display:grid;grid-template-columns:minmax(0,1fr) 280px;gap:28px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:16px;margin-bottom:32px}
.card{display:block;background:var(--panel);border-radius:10px;overflow:hidden;border:1px solid var(--line)}
.thumb,.player{background:#2390ff url('/static/default_cover.png') center/cover no-repeat;position:relative;display:flex;align-items:flex-end;padding:12px;font:800 22px Unbounded,sans-serif}
.thumb,.player{text-shadow:0 2px 10px #000b}
.thumb{aspect-ratio:16/9;overflow:hidden}
.thumb .cat{position:relative;z-index:1}
.player{aspect-ratio:16/9;font-size:34px;border-radius:10px}
.badge{z-index:2;position:absolute;top:10px;left:10px;background:var(--live);font:700 12px Manrope,sans-serif;padding:2px 8px;border-radius:5px}
.badge.off{background:#000a;color:var(--muted)}
.card .info{padding:12px}
.card .info b{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.muted{color:var(--muted);font-size:13px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:20px}
.row{display:flex;justify-content:space-between;padding:7px 0;border-bottom:1px solid var(--line)}
.row:last-child{border:0}
input,select{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--text);font:inherit;margin:4px 0 12px}
label{font-size:13px;color:var(--muted)}
.flash{padding:10px 28px;font-weight:600}
.flash.err{background:#4a1626;color:#ffb3c6}.flash.ok{background:#12372d;color:var(--ok)}
.watch{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:20px}
#chat{height:430px;overflow-y:auto;font-size:14px}
.msg{padding:4px 0;word-break:break-word}.msg b{color:var(--accent)}
.msg.don{background:#8c6bff22;border-left:3px solid var(--live);padding:6px 8px;margin:4px 0;border-radius:4px}
.msg.don b{color:var(--live)}
table{width:100%;border-collapse:collapse;font-size:14px}
td,th{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line)}th{color:var(--muted);font-weight:600}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-bottom:20px}
.stats b{font:800 26px Unbounded,sans-serif;display:block}
.narrow{max-width:420px;margin:40px auto}
.player{overflow:hidden;user-select:none;-webkit-user-select:none}
.player video{object-fit:contain}
.big{position:absolute;z-index:4;left:50%;top:50%;transform:translate(-50%,-50%);background:#000c;color:#fff;border:1px solid #fff4;border-radius:999px;padding:12px 20px;font:700 15px Manrope,sans-serif;cursor:pointer;text-shadow:none}
.ctl{position:absolute;left:0;right:0;bottom:0;z-index:3;display:flex;align-items:center;gap:4px;padding:30px 10px 8px;background:linear-gradient(transparent,#000d);opacity:0;pointer-events:none;transition:opacity .2s;font:600 13px Manrope,sans-serif;text-shadow:none}
.player:not(.seen) .ctl{display:none}
.player.show .ctl,.player.paused .ctl{opacity:1;pointer-events:auto}
@media(hover:hover){.player:hover .ctl{opacity:1;pointer-events:auto}}
.ctl button{background:none;border:0;color:#fff;cursor:pointer;width:40px;height:40px;border-radius:8px;display:grid;place-items:center;padding:0;margin:0}
.ctl button:hover{background:#fff2}
.ctl svg{width:24px;height:24px;fill:#fff}
.ctl .sp{flex:1}
.ctl input[type=range]{width:90px;margin:0 6px;padding:0;border:0;background:none;accent-color:var(--accent)}
.ctl .livebtn{width:auto;padding:0 12px;margin-left:6px;font:700 13px Manrope,sans-serif;background:var(--live);border-radius:999px;height:30px}
.ctl .livebtn:hover{background:var(--live);filter:brightness(1.15)}
.ctl .livebtn.off{background:#fff3}
.player:fullscreen{border-radius:0;aspect-ratio:auto;width:100%;height:100%}
.player:-webkit-full-screen{border-radius:0;aspect-ratio:auto;width:100%;height:100%}
.player:fullscreen video{border-radius:0!important}
.btn{min-height:38px}
@media(hover:none){.ctl input[type=range]{display:none}}
@media(max-width:850px){
.cols,.watch{grid-template-columns:minmax(0,1fr)}
.stats{grid-template-columns:repeat(3,1fr);gap:8px}
.stats b{font-size:18px}
.stats .panel{padding:12px;margin-bottom:0}
header{padding:10px 14px;gap:10px;flex-wrap:wrap}
.logo{font-size:17px}
header nav{gap:6px}
header nav .muted{display:none}
header .btn{padding:8px 11px;font-size:13px}
.wrap{padding:14px}
.flash{padding:10px 14px}
h1{font-size:19px}
.grid{grid-template-columns:repeat(auto-fill,minmax(155px,1fr));gap:10px}
.card .info{padding:10px}
.narrow{margin:16px auto}
input,select{font-size:16px}
#chat{height:300px}
.watch .player{margin:0 -14px;border-radius:0}
.watch .player video{border-radius:0!important}
table{display:block;overflow-x:auto;white-space:nowrap}
.row{gap:10px}
.row b{word-break:break-all;text-align:right}
.player{font-size:22px}
}

/* ---- Twitch-стиль ---- */
:root{--bg:#0e0e10;--panel:#18181b;--line:#2f2f35;--text:#efeff1;--muted:#adadb8;--live:#eb0400;--accent:#9147ff;--ok:#00f593}
body{font-family:Inter,system-ui,sans-serif}
header{min-height:50px;padding:0 16px;gap:16px;background:#18181b;border-bottom:0;box-shadow:0 1px 2px #0008}
.logo{font:800 20px Inter,sans-serif;color:var(--accent)}.logo i{color:#fff}
.nl{font-weight:700;padding:6px 8px;border-radius:4px}.nl:hover{background:#ffffff1a}
.search{display:flex;flex:0 1 400px;margin:0 auto}
.search input{margin:0;border-radius:6px 0 0 6px;border:2px solid var(--line);background:#0e0e10;padding:6px 10px}
.search input:focus{outline:0;border-color:var(--accent)}
.search button{border:0;background:#2f2f35;color:#fff;padding:0 12px;border-radius:0 6px 6px 0;cursor:pointer}
header nav{margin-left:0}
.btn{border-radius:4px}.btn:hover{background:#772ce8}.btn.ghost{background:#ffffff1a;border:0}.btn.ghost:hover{background:#ffffff33}
.btn.live{background:var(--live)}.btn.live:hover{background:#c40300}
.menu{position:relative}.menu summary{list-style:none;cursor:pointer;display:block}.menu summary::-webkit-details-marker{display:none}
.dd{position:absolute;right:0;top:46px;background:#1f1f23;border:1px solid var(--line);border-radius:6px;min-width:210px;padding:6px;z-index:9;box-shadow:0 8px 24px #000a}
.dd hr{border:0;border-top:1px solid var(--line);margin:4px 0}
.lgs{display:flex;align-items:center;gap:4px;padding:6px 10px}.lgs span{flex:1}.lgs a{display:inline-block!important;padding:3px 8px!important;font-size:12px;font-weight:700}.lgs a.on,.sfoot a.on{background:var(--accent);color:#fff}
.sfoot{margin:18px 12px 12px;display:flex;flex-wrap:wrap;gap:4px 12px;font-size:12px;color:var(--muted)}.sfoot a{color:var(--muted)}.sfoot a:hover{color:var(--text)}
.sfoot span{display:flex;gap:4px;width:100%;margin-top:4px}.sfoot span a{padding:2px 7px;border-radius:4px;font-weight:700;background:var(--ov)}
.sc .sfoot{display:none}
.stars{display:flex;flex-direction:row-reverse;justify-content:flex-end;gap:4px;margin:4px 0 12px}.stars input{display:none}
.stars label{font-size:30px;line-height:1;color:var(--line);cursor:pointer;margin:0}.stars input:checked~label,.stars label:hover,.stars label:hover~label{color:#f5c518}
.dd a{display:block;padding:8px 10px;border-radius:4px}.dd a:hover{background:#ffffff14}.dd .hd{padding:8px 10px;font-weight:700;border-bottom:1px solid var(--line);margin-bottom:4px}
.av{width:34px;height:34px;border-radius:50%;background:hsl(var(--h),55%,42%);display:grid;place-items:center;font:700 15px Inter,sans-serif;font-style:normal;flex:none}
.av.lg{width:64px;height:64px;font-size:26px}.av.xl{width:88px;height:88px;font-size:36px;border:4px solid var(--bg)}
.shell{display:grid;grid-template-columns:240px minmax(0,1fr)}
.side{background:#1f1f23;height:calc(100vh - 50px);position:sticky;top:50px;overflow-y:auto;padding:8px 0}
.side h3{font:700 12px Inter,sans-serif;text-transform:uppercase;margin:10px 12px 6px}
.sch{display:flex;gap:10px;align-items:center;padding:5px 12px}.sch:hover{background:#ffffff14}
.sch span{flex:1;min-width:0}.sch b,.sch small{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sch small{color:var(--muted);font-size:12px}.sch:not(.on) .av{filter:grayscale(1);opacity:.55}.sch:not(.on) b{color:var(--muted)}
.sch em,.lv{font-style:normal;font-size:13px;display:flex;align-items:center;gap:6px}
.sch u,.lv u{width:8px;height:8px;border-radius:50%;background:var(--live);display:inline-block}
.wrap{max-width:none;padding:24px 30px}h1,h2{font-family:Inter,sans-serif;font-weight:700}
.card{background:none;border:0;border-radius:0;overflow:visible}
.thumb{border-radius:4px;transition:transform .1s,box-shadow .1s}.thumb .cat{display:none}
.card:hover .thumb,.cc:hover .art{transform:translate(4px,-4px);box-shadow:-4px 4px 0 var(--accent)}
.badge{background:var(--live);border-radius:4px;text-transform:uppercase;font-size:11px;padding:1px 6px}
.vw{position:absolute;left:10px;bottom:10px;z-index:2;background:#000b;border-radius:4px;padding:1px 6px;font:600 12px Inter,sans-serif;text-shadow:none}
.card .info{padding:10px 0 0;display:flex;gap:10px}.card .info div{min-width:0}.card .info small{display:block;color:var(--muted);font-size:13px}
.card .info a:hover{color:var(--accent)}.card .info small a:hover{text-decoration:underline}
.tag{display:inline-block;background:#ffffff1a;border-radius:999px;padding:1px 10px;font-size:12px;font-weight:600;color:var(--muted)}.tag:hover{color:#fff}
.cats{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:16px;margin-bottom:32px}
.art{aspect-ratio:3/4;border-radius:4px;display:flex;align-items:flex-end;padding:10px;font:800 17px Inter,sans-serif;transition:transform .1s,box-shadow .1s;background:linear-gradient(160deg,hsl(var(--h),70%,48%),hsl(calc(var(--h) + 50),70%,18%))}
.cc b,.cc span{display:block}.cc b{margin-top:6px}
.panel{background:#18181b}
.ch{display:flex;gap:14px;align-items:flex-start}.chi{flex:1;min-width:0}.chi b{font-size:18px;display:block}.chi .t{display:block;margin:2px 0 8px}
.chr{display:flex;flex-direction:column;align-items:flex-end;gap:8px}.lv{color:#ff6b68;font-weight:700}
.chath{text-align:center;font:700 13px Inter,sans-serif;text-transform:uppercase;letter-spacing:.5px;padding-bottom:10px;border-bottom:1px solid var(--line)}
.badge2{background:var(--live);color:#fff;font:700 10px Inter,sans-serif;padding:1px 5px;border-radius:3px;margin-right:6px;vertical-align:1px}
.banner{height:170px;border-radius:6px;background:linear-gradient(120deg,hsl(var(--h),60%,35%),#0e0e10)}
.chead{display:flex;gap:16px;align-items:flex-end;margin:-44px 20px 24px}
@media(max-width:1000px){.shell{display:block}.side{display:none}}
@media(max-width:850px){header{padding:8px 14px;flex-wrap:wrap}.search{order:5;flex:1 0 100%}.wrap{padding:14px}}

/* ---- темы ---- */
:root{--bar:#18181b;--side:#1f1f23;--ov:#ffffff1a;--ov2:#2f2f35}
html[data-theme=light]{--bg:#f7f7f8;--panel:#fff;--line:#dcdce1;--text:#0e0e10;--muted:#5b5b66;--bar:#fff;--side:#efeff1;--ov:#0000000d;--ov2:#e3e3e8}
html[data-theme=amoled]{--bg:#000;--panel:#0b0b0d;--line:#222;--bar:#000;--side:#0a0a0a;--ov2:#222}
html[data-theme=midnight]{--bg:#0b1020;--panel:#121a30;--line:#25304f;--accent:#4c8dff;--bar:#0f1730;--side:#0f1730;--ov2:#25304f}
html[data-theme=forest]{--bg:#0d1410;--panel:#15201a;--line:#243a2e;--accent:#2fc27a;--bar:#101a14;--side:#101a14;--ov2:#243a2e}
html[data-theme=sunset]{--bg:#140f12;--panel:#201619;--line:#3b2a2e;--accent:#ff6a3d;--bar:#1a1215;--side:#1a1215;--ov2:#3b2a2e}
header{background:var(--bar)}.side,.dd{background:var(--side)}.panel{background:var(--panel)}
.btn:hover{background:var(--accent);filter:brightness(1.15)}.btn.ghost,.tag{background:var(--ov)}
.btn.ghost:hover{background:var(--ov2)}.nl:hover,.sch:hover,.dd a:hover{background:var(--ov)}
.search input{background:var(--bg);color:var(--text)}.search button{background:var(--ov2);color:var(--text)}
.logo i{color:var(--text)}html[data-theme=light] .msg b{filter:brightness(.6)}
.chead{align-items:flex-start}.chead .nm{padding-top:48px}
.themes{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.th{display:flex;align-items:center;gap:10px;width:100%;padding:8px 10px;border:2px solid var(--line);border-radius:8px;background:var(--bg);color:var(--text);font:600 14px Inter,sans-serif;cursor:pointer}
.th i{width:26px;height:26px;border-radius:50%;border:1px solid var(--line);background:linear-gradient(135deg,var(--a) 50%,var(--b) 50%)}
.th.on{border-color:var(--accent)}
.pop{display:none;position:fixed;z-index:20;width:320px;aspect-ratio:16/9;background:#000;border:2px solid var(--accent);border-radius:6px;overflow:hidden;box-shadow:0 8px 24px #000a;pointer-events:none}
.pop video{width:100%;height:100%;object-fit:cover}
.art{position:relative}.art .ic{position:absolute;top:28%;left:0;right:0;text-align:center;font-size:58px;line-height:1}

/* ---- апгрейд: общее ---- */
[hidden]{display:none!important}
textarea{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--text);font:inherit;margin:4px 0 12px;resize:vertical}
.lv u,.sch u{animation:pulse 1.6s infinite}
@keyframes pulse{50%{opacity:.35}}
.toasts{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:60;display:flex;flex-direction:column;gap:8px;align-items:center;pointer-events:none}
.toast{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--accent);padding:10px 16px;border-radius:6px;box-shadow:0 8px 24px #0009;font-weight:600;animation:tin .2s}
.toast.ok{border-left-color:var(--ok)}.toast.err{border-left-color:var(--live)}
@keyframes tin{from{opacity:0;transform:translateY(8px)}}
.bell summary{position:relative;width:34px;height:34px;display:grid;place-items:center;border-radius:6px}
.bell summary:hover{background:var(--ov)}
.bell svg{width:22px;height:22px;fill:var(--text)}
.nb{position:absolute;top:0;right:0;background:var(--live);color:#fff;font:700 10px Inter,sans-serif;min-width:16px;height:16px;border-radius:8px;display:grid;place-items:center;padding:0 4px}
.nd{width:340px;max-height:70vh;overflow-y:auto;padding:0}
.nd .hd{padding:10px 14px;margin:0}
.nt{display:flex!important;flex-direction:column;gap:2px;padding:10px 14px!important;border-radius:0!important;border-bottom:1px solid var(--line)}
.nt.new{box-shadow:inset 3px 0 0 var(--accent)}
.nt small{color:var(--muted);font-size:12px}
.nf{display:flex;justify-content:space-between;padding:10px 14px;font-size:13px}
.nf a{color:var(--accent);padding:0!important;display:inline!important}
.lnk{background:none;border:0;color:var(--accent);cursor:pointer;font:inherit;padding:0}
.sidebtn{position:absolute;top:6px;right:6px;width:26px;height:26px;border:0;border-radius:4px;background:none;color:var(--muted);cursor:pointer;font-size:20px;line-height:1;padding:0}
.sidebtn:hover{background:var(--ov);color:var(--text)}
.sc .shell{grid-template-columns:56px minmax(0,1fr)}
.sc .side span,.sc .side h3,.sc .side em,.sc .side p{display:none}
.sc .sidebtn{position:static;display:block;margin:4px auto;transform:rotate(180deg)}
.sc .sch{justify-content:center;padding:5px 0}
.side h3{padding-right:34px}

/* ---- главная, каталог, канал ---- */
.hero{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(240px,1fr);background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden;margin-bottom:28px}
.hero .thumb{border-radius:0;font-size:0}
.hero-i{padding:22px;display:flex;flex-direction:column;gap:12px;justify-content:center;min-width:0}
.hero-i h2{font-size:22px;margin:0;word-break:break-word}
.hero-i .who{display:flex;gap:12px;align-items:center}
.hero-i .who b{font-size:16px}
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);margin:0 0 20px;overflow-x:auto}
.tabs a{padding:10px 16px;font-weight:700;color:var(--muted);border-bottom:3px solid transparent;margin-bottom:-1px;white-space:nowrap}
.tabs a:hover{color:var(--text)}.tabs a.on{color:var(--text);border-bottom-color:var(--accent)}
.tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0 0 18px}
.tools .grow{margin-right:auto}
.chip{display:inline-block;padding:5px 12px;border:0;border-radius:999px;background:var(--ov);color:var(--text);font:600 13px Inter,sans-serif;cursor:pointer}
.chip:hover{background:var(--ov2)}.chip.on{background:var(--accent);color:#fff}
.finput{max-width:260px;margin:0}
.cathead{display:flex;gap:18px;align-items:flex-end;margin-bottom:20px}
.cathead .art{width:110px;flex:none}
.cathead .art .ic{font-size:44px}
.stats.s4{grid-template-columns:repeat(4,1fr)}
.about p{white-space:pre-wrap;margin:0;word-break:break-word}
.ec{text-align:center;padding:50px 16px}
.ec .n{font:800 96px Inter,sans-serif;color:var(--accent);line-height:1}

/* ---- страница эфира ---- */
.watch{align-items:start}
.wl{min-width:0}
.alertbox{position:absolute;top:14px;left:50%;transform:translateX(-50%);z-index:6;pointer-events:none;width:min(92%,460px);display:flex;flex-direction:column;gap:8px}
.al{background:linear-gradient(135deg,var(--accent),#ff3d6e);color:#fff;border-radius:10px;padding:12px 16px;font:700 15px Inter,sans-serif;text-shadow:none;box-shadow:0 8px 28px #000a;text-align:center;animation:alin .35s,alout .4s 6.6s forwards}
.al small{display:block;font-weight:500;opacity:.92;margin-top:2px;font-size:13px;word-break:break-word}
@keyframes alin{from{opacity:0;transform:translateY(-14px) scale(.96)}}
@keyframes alout{to{opacity:0;transform:translateY(-10px)}}
.acts{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.ch{flex-wrap:wrap}.chi{flex:1 1 220px}
.acts form{margin:0}
.stat{display:flex;gap:16px;align-items:center;flex-wrap:wrap;color:var(--muted);font-size:13px;margin-top:6px}
.stat b,.chi .stat b{color:var(--text);font-size:inherit;display:inline;font-weight:700}
.stat>span{display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
.quick{display:flex;gap:6px;margin:0 0 10px;flex-wrap:wrap}
.quick button{border:0;background:var(--ov);color:var(--text);padding:5px 12px;border-radius:999px;font:600 13px Inter,sans-serif;cursor:pointer}
.quick button:hover{background:var(--ov2)}
.theatre .side{display:none}.theatre .shell{display:block}
.theatre .watch{grid-template-columns:minmax(0,1fr) 340px}
.theatre .wrap{padding:0 0 24px}
.theatre .player{border-radius:0;max-height:78vh}
.theatre .wl>.panel{margin-left:16px;margin-right:16px}

/* ---- чат ---- */
.chatcol{position:sticky;top:60px;height:calc(100vh - 76px);min-height:420px;display:flex;flex-direction:column;padding:0;margin:0;overflow:hidden}
.chath{display:flex;align-items:center;justify-content:center;position:relative;margin:0;padding:12px;font:700 13px Inter,sans-serif;text-transform:uppercase;letter-spacing:.5px;border-bottom:1px solid var(--line)}
.chbtns{position:absolute;right:6px;display:flex;gap:2px}
.chbtns button,.chbtns a{width:30px;height:30px;border:0;border-radius:4px;background:none;color:var(--muted);cursor:pointer;font-size:16px;display:grid;place-items:center;padding:0}
.chbtns button:hover,.chbtns a:hover{background:var(--ov);color:var(--text)}
#chat{flex:1;height:auto;overflow-y:auto;padding:8px 12px;font-size:14px;line-height:1.45}
.msg{padding:3px 0;word-break:break-word}
.msg .tm{color:var(--muted);font-size:11px}
#chat.nots .tm{display:none}
.msg .un{cursor:pointer}
.msg.sys{color:var(--muted);font-style:italic;font-size:13px}
.msg.act .body{font-style:italic}
.msg.mention{background:#ff3d6e22;box-shadow:inset 3px 0 0 var(--live);padding-left:6px}
.msg.don{background:#9147ff22;border-left:3px solid var(--live);padding:6px 8px;margin:4px 0;border-radius:4px}
.msg a{color:var(--accent);text-decoration:underline}
.at{font-weight:700}
.bdg{display:inline-block;width:16px;height:16px;border-radius:3px;font-size:10px;line-height:16px;text-align:center;margin-right:4px;vertical-align:-2px;font-weight:800;color:#fff;font-style:normal}
.bdg.b{background:#eb0400}.bdg.m{background:#00ad03}.bdg.d{background:#9147ff}
.emo{font-size:1.25em;line-height:1;vertical-align:-2px}
.mt{display:none;float:right;gap:2px;margin-left:6px}
.modmode .msg:hover .mt{display:inline-flex}
.mt button{border:0;background:var(--ov2);color:var(--text);width:22px;height:22px;border-radius:4px;cursor:pointer;font-size:12px;padding:0;display:grid;place-items:center}
.mt button:hover{background:var(--accent);color:#fff}
.more{position:absolute;left:50%;transform:translateX(-50%);bottom:74px;z-index:3;background:var(--accent);color:#fff;border:0;border-radius:999px;padding:7px 16px;font:700 13px Inter,sans-serif;cursor:pointer;box-shadow:0 4px 14px #0008}
.cmode{background:var(--ov);padding:6px 12px;font-size:12px;color:var(--muted);text-align:center;border-bottom:1px solid var(--line)}
.cerr{background:#4a1626;color:#ffb3c6;padding:7px 12px;font-size:13px}
.sendrow{display:flex;gap:8px;padding:10px 12px;border-top:1px solid var(--line);align-items:center}
.sendrow .inp{flex:1;position:relative}
.sendrow input{margin:0;padding-right:38px}
#emobtn{position:absolute;right:4px;top:50%;transform:translateY(-50%);border:0;background:none;font-size:18px;cursor:pointer;width:30px;height:30px;border-radius:4px;padding:0}
#emobtn:hover{background:var(--ov)}
.emop{position:absolute;left:12px;right:12px;bottom:60px;background:var(--side);border:1px solid var(--line);border-radius:8px;padding:8px;display:grid;grid-template-columns:repeat(8,1fr);gap:2px;z-index:8;box-shadow:0 8px 24px #000a}
.emop button{border:0;background:none;font-size:20px;cursor:pointer;border-radius:4px;padding:3px}
.emop button:hover{background:var(--ov)}
.cfgp{padding:10px 14px;border-bottom:1px solid var(--line);font-size:13px;display:grid;gap:8px;background:var(--bg)}
.cfgp label{display:flex;gap:8px;align-items:center;color:var(--text);font-size:13px;margin:0}
.cfgp input[type=checkbox]{width:auto;margin:0}
.poll{margin:8px 12px;padding:10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);font-size:13px}
.poll .pq{font-weight:700;margin-bottom:6px;display:flex;justify-content:space-between;gap:8px}
.po{display:block;width:100%;text-align:left;position:relative;margin:4px 0;padding:7px 10px;border-radius:6px;border:1px solid var(--line);background:var(--panel);color:var(--text);font:600 13px Inter,sans-serif;overflow:hidden}
button.po{cursor:pointer}button.po:hover{border-color:var(--accent)}
.po i{position:absolute;left:0;top:0;bottom:0;background:var(--accent);opacity:.3}
.po span,.po em{position:relative;font-style:normal}
.po em{float:right;color:var(--muted)}
.po.me{border-color:var(--accent)}
.popout header,.popout .side{display:none}
.popout .shell{display:block}
.popout .wrap{padding:0}
.popout .chatcol{position:relative;top:0;height:100vh;border:0;border-radius:0}

/* ---- студия ---- */
.bars{display:flex;gap:8px;align-items:flex-end;height:130px;margin-top:8px}
.bars div{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;height:100%;font-size:11px;color:var(--muted);gap:4px}
.bars i{display:block;width:100%;background:var(--accent);border-radius:3px 3px 0 0;min-height:2px}
.bars b{font-size:11px;color:var(--text);font-weight:600}
.two{display:grid;grid-template-columns:1fr 1fr;gap:20px}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chipx{display:inline-flex;align-items:center;gap:6px;background:var(--ov);border-radius:999px;padding:4px 6px 4px 12px;font-weight:600;font-size:13px}
.chipx form{display:inline;margin:0}
.chipx button{border:0;background:var(--ov2);color:var(--text);width:20px;height:20px;border-radius:50%;cursor:pointer;font-size:13px;padding:0;line-height:1}
.copy{display:flex;gap:8px}
.copy input{margin:0;font-family:ui-monospace,Consolas,monospace;font-size:13px}
@media(max-width:850px){
.hero{grid-template-columns:1fr}
.ch .acts{width:100%}
.stats.s4{grid-template-columns:repeat(2,1fr)}
.two{grid-template-columns:1fr}
.chatcol{position:relative;top:0;height:480px}
.nd{width:min(340px,92vw)}
.cathead .art{width:80px}
.hero-i{padding:14px}
.theatre .watch{grid-template-columns:minmax(0,1fr)}
}
</style>{% block head %}{% endblock %}</head><body class="{% block bodyclass %}{% endblock %}">
{% from "cards.html" import av %}{% macro ch(c) %}<a class="sch {{ 'on' if c.live_id }}" href="/u/{{ c.nickname }}"{% if c.live_id %} data-streamer="{{ c.id }}"{% endif %}>{{ av(c.nickname, c.id, c.avatar) }}<span><b>{{ c.nickname }}</b><small>{{ (_(c.category) if c.category else _('Не в сети')) if c.live_id or not me else _('Не в сети') }}</small></span>{% if c.live_id %}<em><u></u>{{ c.viewers }}</em>{% endif %}</a>{% endmacro %}
<header>
  <a class="logo" href="/">stream<i>hub</i></a>
  <a class="nl" href="/browse">{{ _('Обзор') }}</a>{% if me %}<a class="nl" href="/following">{{ _('Подписки') }}</a>{% endif %}
  <form class="search" action="/search"><input name="q" value="{{ request.args.get('q', '') }}" placeholder="{{ _('Поиск') }}" autocomplete="off"><button aria-label="{{ _('Найти') }}">&#128269;</button></form>
  <nav>
    {% if me %}
      <details class="menu bell"><summary aria-label="{{ _('Уведомления') }}"><svg viewBox="0 0 24 24"><path d="M12 22a2 2 0 0 0 2-2h-4a2 2 0 0 0 2 2zm6-6v-5a6 6 0 0 0-5-5.9V4a1 1 0 0 0-2 0v1.1A6 6 0 0 0 6 11v5l-2 2v1h16v-1z"/></svg>{% if notif.unread %}<b class="nb">{{ notif.unread if notif.unread < 10 else '9+' }}</b>{% endif %}</summary>
        <div class="dd nd"><div class="hd">{{ _('Уведомления') }}</div>
          {% for n in notif.rows %}<a class="nt {{ '' if n.is_read else 'new' }}" href="/n/{{ n.id }}"><span>{{ notif_text(n.text) }}</span><small>{{ n.age|ago }}</small></a>
          {% else %}<p class="muted" style="padding:12px 14px;margin:0">{{ _('Пока тихо. Здесь появятся эфиры твоих подписок.') }}</p>{% endfor %}
          <div class="nf"><a href="/notifications">{{ _('Все уведомления') }}</a>{% if notif.unread %}<form method="post" action="/notifications/read" style="margin:0"><button class="lnk">{{ _('Прочитать все') }}</button></form>{% endif %}</div></div></details>
      <a class="btn" href="/studio">{{ _('Студия') }}</a>
      <details class="menu"><summary>{{ av(me.name, me.sid, me.avatar) }}</summary>
        <div class="dd"><div class="hd">{{ me.name }}</div>
          <a href="/u/{{ me.name }}">{{ _('Мой канал') }}</a><a href="/me">{{ _('Мой профиль') }}</a><a href="/following">{{ _('Подписки') }}</a><a href="/notifications">{{ _('Уведомления') }}</a><a href="/studio">{{ _('Студия') }}</a>{% if is_admin %}<a href="/admin">{{ _('Админка') }}</a>{% endif %}
          <hr><a href="/privacy">{{ _('Центр конфиденциальности') }}</a><a href="/reports">{{ _('Жалобы и обжалования') }}</a><a href="/feedback">{{ _('Отправить отзыв') }}</a>
          <hr><a href="/settings">{{ _('Настройки') }}</a>
          <div class="lgs"><span>{{ _('Язык') }}</span>{% for k, n in langs.items() %}<a class="{{ 'on' if k == lang }}" href="/lang/{{ k }}?next={{ request.full_path|urlencode }}" title="{{ n }}">{{ 'KZ' if k == 'kk' else k|upper }}</a>{% endfor %}</div>
          <hr><a href="/logout">{{ _('Выйти') }}</a></div></details>
    {% else %}
      <details class="menu"><summary class="btn ghost" style="padding:8px 12px">{{ 'KZ' if lang == 'kk' else lang|upper }}</summary>
        <div class="dd">{% for k, n in langs.items() %}<a href="/lang/{{ k }}?next={{ request.full_path|urlencode }}">{{ n }}</a>{% endfor %}</div></details>
      <a class="btn ghost" href="/login">{{ _('Войти') }}</a><a class="btn" href="/register">{{ _('Регистрация') }}</a>
    {% endif %}
  </nav>
</header>
<div class="shell"><aside class="side"><button class="sidebtn" id="sidebtn" type="button" aria-label="{{ _('Свернуть боковую панель') }}" title="{{ _('Свернуть боковую панель') }}">&#8249;</button>
  {% if me and side.fol %}<h3>{{ _('Отслеживаемые каналы') }}</h3>{% for c in side.fol %}{{ ch(c) }}{% endfor %}{% endif %}
  <h3>{{ _('Рекомендуемые каналы') }}</h3>{% for c in side.rec %}{{ ch(c) }}{% else %}<p class="muted" style="margin:6px 12px">{{ _('Сейчас никто не стримит') }}</p>{% endfor %}
  <div class="sfoot"><a href="/privacy">{{ _('Конфиденциальность') }}</a><a href="/reports">{{ _('Жалобы') }}</a><a href="/feedback">{{ _('Отзыв') }}</a>
    <span>{% for k, n in langs.items() %}<a class="{{ 'on' if k == lang }}" href="/lang/{{ k }}?next={{ request.full_path|urlencode }}" title="{{ n }}">{{ 'KZ' if k == 'kk' else k|upper }}</a>{% endfor %}</span></div>
</aside><main>
{% for cat, msg in get_flashed_messages(with_categories=true) %}<div class="flash {{ cat }}">{{ msg }}</div>{% endfor %}
<div class="wrap">{% block body %}{% endblock %}</div></main></div>
<script>
(function () {
const previews = [];
function preview(th) {
  const key = 'streamer_' + th.dataset.streamer;
  const v = document.createElement('video');
  v.muted = true; v.defaultMuted = true; v.autoplay = true; v.playsInline = true;
  v.setAttribute('muted', ''); v.setAttribute('playsinline', '');
  v.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;object-fit:cover;opacity:0;transition:opacity .3s;pointer-events:none';
  v.addEventListener('playing', () => { v.style.opacity = 1; });
  th.insertBefore(v, th.firstChild);
  let pc = null, dead = false;
  function stop() {
    if (pc) { pc.onconnectionstatechange = null; pc.close(); pc = null; }
    v.srcObject = null; v.style.opacity = 0;
  }
  function retry() { stop(); if (!dead) { setTimeout(run, 6000); } }
  async function run() {
    if (dead || !document.body.contains(th)) { return; }
    try {
      const mine = pc = new RTCPeerConnection();
      mine.addTransceiver('video', {direction: 'recvonly'});
      mine.ontrack = e => { if (pc === mine) { v.srcObject = e.streams[0]; v.play().catch(() => {}); } };
      await mine.setLocalDescription(await mine.createOffer());
      await new Promise(r => {
        if (mine.iceGatheringState === 'complete') { r(); return; }
        mine.onicegatheringstatechange = () => { if (mine.iceGatheringState === 'complete') r(); };
        setTimeout(r, 1500);
      });
      const ac = new AbortController(), to = setTimeout(() => ac.abort(), 5000);
      const res = await fetch('/whep/' + key + '/whep', {
        method: 'POST', headers: {'Content-Type': 'application/sdp'}, body: mine.localDescription.sdp, signal: ac.signal
      });
      clearTimeout(to);
      if (!res.ok) { throw new Error('whep ' + res.status); }
      await mine.setRemoteDescription({type: 'answer', sdp: await res.text()});
      mine.onconnectionstatechange = () => {
        if (pc === mine && (mine.connectionState === 'failed' || mine.connectionState === 'closed')) { retry(); }
      };
    } catch (e) { retry(); }
  }
  previews.push(() => { dead = true; stop(); });
  run();
}
if (window.RTCPeerConnection) { document.querySelectorAll('.thumb[data-streamer]').forEach(preview); }
window.addEventListener('pagehide', () => previews.forEach(f => f()));

async function connect(v, key) {
  const c = new RTCPeerConnection();
  c.addTransceiver('video', {direction: 'recvonly'});
  c.ontrack = e => { v.srcObject = e.streams[0]; v.play().catch(() => {}); };
  await c.setLocalDescription(await c.createOffer());
  await new Promise(r => {
    if (c.iceGatheringState === 'complete') { r(); return; }
    c.onicegatheringstatechange = () => { if (c.iceGatheringState === 'complete') r(); };
    setTimeout(r, 1500);
  });
  const res = await fetch('/whep/' + key + '/whep', {
    method: 'POST', headers: {'Content-Type': 'application/sdp'}, body: c.localDescription.sdp
  });
  if (!res.ok) { c.close(); throw new Error('whep ' + res.status); }
  await c.setRemoteDescription({type: 'answer', sdp: await res.text()});
  return c;
}
if (window.RTCPeerConnection && matchMedia('(hover:hover)').matches) {
  const pop = document.createElement('div'); pop.className = 'pop';
  const pv = document.createElement('video'); pv.muted = true; pv.autoplay = true; pv.playsInline = true;
  pop.appendChild(pv); document.body.appendChild(pop);
  let ppc = null, tm = null, cur = null;
  function pstop() {
    clearTimeout(tm); cur = null; pop.style.display = 'none';
    if (ppc) { ppc.close(); ppc = null; }
    pv.srcObject = null;
  }
  document.querySelectorAll('.sch[data-streamer]').forEach(el => {
    el.addEventListener('mouseenter', () => {
      tm = setTimeout(async () => {
        cur = el;
        const r = el.getBoundingClientRect();
        pop.style.top = Math.max(60, Math.min(r.top, innerHeight - 190)) + 'px';
        pop.style.left = (r.right + 8) + 'px';
        pop.style.display = 'block';
        try { const c = await connect(pv, 'streamer_' + el.dataset.streamer); if (cur === el) { ppc = c; } else { c.close(); } }
        catch (e) {}
      }, 250);
    });
    el.addEventListener('mouseleave', pstop);
  });
  window.addEventListener('pagehide', pstop);
}
})();
</script>
<script>
(function () {
  const tbox = document.createElement('div'); tbox.className = 'toasts'; document.body.appendChild(tbox);
  window.toast = function (msg, kind) {
    if (!msg) return;
    const t = document.createElement('div'); t.className = 'toast ' + (kind || ''); t.textContent = msg;
    tbox.appendChild(t); setTimeout(() => t.remove(), 3500);
  };
  function copyText(val) {
    const ok = () => toast(L('Скопировано'), 'ok'), bad = () => toast(L('Не получилось скопировать, выдели и скопируй вручную'), 'err');
    if (navigator.clipboard) navigator.clipboard.writeText(val).then(ok, bad); else bad();
  }
  document.addEventListener('click', e => {
    document.querySelectorAll('details.menu[open]').forEach(d => { if (!d.contains(e.target)) d.removeAttribute('open'); });
    const c = e.target.closest('[data-copy],[data-copy-from]');
    if (c) {
      if (c.dataset.copy === 'url') copyText(location.href);
      else { const el = document.getElementById(c.dataset.copyFrom); if (el) { el.select(); copyText(el.value); } }
    }
  });
  document.addEventListener('submit', async e => {
    const f = e.target;
    if (f.dataset.confirm && !confirm(f.dataset.confirm)) { e.preventDefault(); return; }
    if (!f.classList.contains('fol')) return;
    e.preventDefault();
    const b = f.querySelector('button'); b.disabled = true;
    try {
      const r = await fetch(f.action, {method: 'POST', headers: {'X-Requested-With': 'fetch'}});
      const d = await r.json();
      if (d.login) { location.href = '/login'; return; }
      toast(d.msg, d.ok ? 'ok' : 'err');
      if (d.ok) {
        b.className = 'btn' + (d.following ? ' ghost' : '');
        b.innerHTML = '&#9829; ' + (d.following ? L('Отписаться') : L('Подписаться'));
        document.querySelectorAll('[data-followers]').forEach(el => { el.textContent = d.followers; });
      }
    } catch (err) { f.submit(); return; }
    b.disabled = false;
  });
  document.addEventListener('keydown', e => {
    if (e.key === '/' && !/INPUT|TEXTAREA|SELECT/.test(e.target.tagName) && !e.ctrlKey && !e.metaKey) {
      const s = document.querySelector('.search input'); if (s) { e.preventDefault(); s.focus(); }
    }
  });
  try { if (localStorage.getItem('sc') === '1') document.body.classList.add('sc'); } catch (e) {}
  const sb = document.getElementById('sidebtn');
  if (sb) sb.onclick = () => {
    const on = document.body.classList.toggle('sc');
    try { localStorage.setItem('sc', on ? '1' : '0'); } catch (e) {}
  };
})();
</script>
</body></html>"""

CARDS = r"""{% macro av(n, i, img='', c='') %}<i class="av {{ c }}" style="--h:{{ (i * 47) % 360 }}{% if img %};background:url('/static/{{ img }}') center/cover{% endif %}">{% if not img %}{{ n[:1]|upper }}{% endif %}</i>{% endmacro %}
{% macro cards(items, live) %}
<div class="grid">{% for s in items %}
  <div class="card">
    <a class="thumb" href="/stream/{{ s.id }}"{% if live %} data-streamer="{{ s.streamer_id }}"{% endif %} style="--h:{{ (s.id * 47) % 360 }}{% if s.cover %};background:url('/static/{{ s.cover }}') center/cover{% endif %}">
      <span class="badge {{ '' if live else 'off' }}">{{ _('В эфире') if live else _('Запись') }}</span><span class="vw">{% if live %}{{ s.viewers }} {{ _('зрителей') }}{% else %}{{ s.views }} {{ _('просмотров') }}{% endif %}</span></a>
    <div class="info"><a href="/u/{{ s.nickname }}">{{ av(s.nickname, s.streamer_id, s.avatar) }}</a>
      <div><b><a href="/stream/{{ s.id }}">{{ s.title }}</a></b>
        <small><a href="/u/{{ s.nickname }}">{{ s.nickname }}</a></small>
        <small><a href="/category/{{ s.cat_id }}">{{ _(s.category) }}</a></small>{% if not live %}<small>{{ s.age|ago }}</small>{% endif %}</div></div>
  </div>{% endfor %}
</div>{% endmacro %}
{% macro cats(items) %}<div class="cats">{% for c in items %}
  <a class="cc" href="/category/{{ c.id }}"><div class="art" style="--h:{{ (c.id * 67) % 360 }}{% if c.cover %};background:url('{{ c.cover if c.cover.startswith('http') else '/static/' ~ c.cover }}') center/cover{% endif %}">{% if not c.cover %}<span class="ic">{{ c.icon }}</span>{{ _(c.name) }}{% endif %}</div>
    <b>{{ _(c.name) }}</b><span class="muted">{{ (c.viewers ~ _(' зрителей')) if c.live else _('Нет эфиров') }}</span></a>{% endfor %}
</div>{% endmacro %}"""

HOME = r"""{% extends "base.html" %}{% from "cards.html" import cards, cats, av %}
{% block body %}<div class="cols"><div>
  {% if hero %}<section class="hero">
    <a class="thumb" href="/stream/{{ hero.id }}" data-streamer="{{ hero.streamer_id }}" style="--h:{{ (hero.id * 47) % 360 }}{% if hero.cover %};background:url('/static/{{ hero.cover }}') center/cover{% endif %}"><span class="badge">{{ _('В эфире') }}</span><span class="vw">{{ hero.viewers }} {{ _('зрителей') }}</span></a>
    <div class="hero-i">
      <div class="who"><a href="/u/{{ hero.nickname }}">{{ av(hero.nickname, hero.streamer_id, hero.avatar, "lg") }}</a>
        <div><b>{{ hero.nickname }}</b><br><a class="tag" href="/category/{{ hero.cat_id }}">{{ _(hero.category) }}</a></div></div>
      <h2>{{ hero.title }}</h2>
      <span class="lv"><u></u>{{ hero.viewers }} {{ _('зрителей смотрят сейчас') }}</span>
      <div><a class="btn live" href="/stream/{{ hero.id }}">{{ _('Смотреть') }}</a></div>
    </div>
  </section>{% endif %}
  <h1 style="font-size:20px">{{ _('Каналы в прямом эфире, которые могут вам понравиться') }}</h1>
  {% if live %}{{ cards(live, true) }}
  {% else %}<div class="panel">{{ _('Сейчас никто не стримит. Войди как стример и запусти первый эфир в студии.') }}</div>{% endif %}
  <h2>{{ _('Категории, которые могут вам понравиться') }}</h2>{{ cats(cl) }}
  {% if recent %}<h2>{{ _('Недавние трансляции') }}</h2>{{ cards(recent, false) }}{% endif %}
</div><aside>
  <div class="panel"><h2>{{ _('Топ по донатам') }}</h2>
    {% for t in top %}<div class="row"><span>{{ loop.index }}. {{ t.nickname }}</span><b>{{ t.total|money }} ₸</b></div>{% else %}<div class="row"><span>{{ _('Пока нет донатов') }}</span></div>{% endfor %}
  </div></aside></div>{% endblock %}
"""

AUTH = r"""{% extends "base.html" %}{% block body %}
<form class="panel narrow" method="post">
  <h1>{{ title }}</h1>
  <label>{{ _('Логин') }}</label><input name="name" required maxlength="50" autocomplete="username">
  <label>{{ _('Пароль') }}</label><input name="password" type="password" required autocomplete="{{ 'new-password' if reg else 'current-password' }}">
  {% if reg %}<label>{{ _('Повтори пароль') }}</label><input name="password2" type="password" required autocomplete="new-password">{% endif %}
  <button class="btn" style="width:100%">{{ title }}</button>
  <p class="muted">{{ hint|safe }}</p>
</form>{% endblock %}"""

STREAM = r"""{% extends "base.html" %}{% from "cards.html" import av %}
{% block title %}{{ s.title }} - {{ s.nickname }} - StreamHub{% endblock %}
{% block head %}<meta property="og:type" content="video.other"><meta property="og:title" content="{{ s.nickname }}: {{ s.title }}"><meta property="og:description" content="{{ _('{c} на StreamHub', c=_(s.category)) }}"><meta property="og:image" content="{{ url_for('static', filename=(s.cover or 'default_cover.png'), _external=True) }}">{% endblock %}
{% block body %}
<div class="watch" id="watch"><div class="wl">
  <div class="player" id="player" style="--h:{{ (s.id * 47) % 360 }}{% if s.cover %};background:url('/static/{{ s.cover }}') center/cover{% endif %}">
    <span class="badge {{ '' if live else 'off' }}">{{ _('В эфире') if live else _('Эфир завершён') }}</span>{{ _(s.category) }}
    <div class="alertbox" id="alertbox"></div>
    {% if live %}<video id="v" autoplay muted playsinline style="opacity:0;position:absolute;inset:0;width:100%;height:100%;background:#000;border-radius:10px"></video>
    <button id="big" class="big" type="button" style="display:none">{{ _('Включить звук') }}</button>
    <div class="ctl" id="ctl">
      <button id="bPlay" type="button" aria-label="{{ _('Пауза или воспроизведение') }}"></button>
      <button id="bMute" type="button" aria-label="{{ _('Звук') }}"></button>
      <input id="vol" type="range" min="0" max="1" step="0.05" value="1" aria-label="{{ _('Громкость') }}">
      <button id="bLive" type="button" class="livebtn">{{ _('В эфире') }}</button>
      <span class="sp"></span>
      <button id="bTheatre" type="button" aria-label="{{ _('Театральный режим (клавиша T)') }}"></button>
      <button id="bFs" type="button" aria-label="{{ _('На весь экран') }}"></button>
    </div>{% elif rec %}<video id="rv" controls playsinline preload="metadata" src="/rec/{{ s.id }}/0.mp4" style="position:absolute;inset:0;width:100%;height:100%;background:#000;border-radius:10px"></video>
    <script>(function(){var v=document.getElementById('rv'),n=0,t={{ rec|length }};v.addEventListener('ended',function(){if(n+1<t){n++;v.src='/rec/{{ s.id }}/'+n+'.mp4';v.play();}});})();</script>{% endif %}</div>
  {% if live %}<div id="sig" class="muted" style="margin-top:8px">{{ _('Нет сигнала. Стример ещё не начал вещание.') }}</div>{% endif %}
  <div class="panel" style="margin-top:16px"><div class="ch">
      <a href="/u/{{ s.nickname }}">{{ av(s.nickname, s.streamer_id, s.avatar, "lg") }}</a>
      <div class="chi"><a href="/u/{{ s.nickname }}"><b>{{ s.nickname }}</b></a><span class="t">{{ s.title }}</span>
        <a class="tag" href="/category/{{ s.cat_id }}">{{ _(s.category) }}</a>
        <div class="stat">
          {% if live %}<span class="lv"><u></u><b id="vn">{{ s.viewers }}</b>&nbsp;{{ _('зрителей') }}</span><span title="{{ _('Время в эфире') }}">&#9202; <b id="up">{{ s.elapsed|dur }}</b></span>
          {% else %}<span><b>{{ s.views }}</b> {{ _('просмотров') }}</span><span>{{ _('Длительность') }} <b>{{ s.elapsed|dur }}</b></span>{% endif %}
          <span><b data-followers>{{ s.followers }}</b> {{ _('подписчиков') }}</span>
          <span>{{ s.started_at.strftime('%d.%m.%Y %H:%M') }}</span></div></div>
      <div class="acts">
        {% if not me or me.sid != s.streamer_id %}<form class="fol" method="post" action="/follow/{{ s.streamer_id }}"><button class="btn {{ 'ghost' if following else '' }}">&#9829; {{ _('Отписаться') if following else _('Подписаться') }}</button></form>{% endif %}
        <button class="btn ghost" type="button" data-copy="url">{{ _('Поделиться') }}</button>
        {% if not me or me.sid != s.streamer_id %}<a class="btn ghost" href="/reports?kind=stream&amp;target={{ s.id }}" title="{{ _('Пожаловаться на эфир') }}">&#9873;</a>{% endif %}
      </div>
    </div></div>
  {% if live %}<form class="panel" id="donate" method="post" action="/stream/{{ s.id }}/donate">
    <h2>{{ _('Поддержать стримера') }}</h2>
    <div class="quick">{% for a in (200, 500, 1000, 5000) %}<button type="button" data-a="{{ a }}">{{ a|money }} ₸</button>{% endfor %}</div>
    <label>{{ _('Сумма, ₸') }}</label><input name="amount" required inputmode="decimal" autocomplete="off">
    <label>{{ _('Сообщение') }}</label><input name="message" maxlength="200" autocomplete="off">
    <button class="btn live">{{ _('Отправить донат') }}</button></form>{% endif %}
</div>
{% include "chatbox.html" %}
</div>
{% if live %}<script src="/static/hls.min.js"></script>
<script>
const v = document.getElementById('v'), sig = document.getElementById('sig');
const src = '/hls/streamer_{{ s.streamer_id }}/index.m3u8';
const key = 'streamer_{{ s.streamer_id }}';
function msg(t) { sig.textContent = t; sig.style.display = 'block'; }
let pc = null;
function killRtc() {
  if (pc) { pc.onconnectionstatechange = null; pc.close(); pc = null; }
  v.srcObject = null;
}
async function whep(path) {
  const mine = pc = new RTCPeerConnection();
  mine.addTransceiver('video', {direction: 'recvonly'});
  mine.addTransceiver('audio', {direction: 'recvonly'});
  mine.ontrack = e => { if (pc === mine) { v.srcObject = e.streams[0]; v.play().catch(() => {}); } };
  await mine.setLocalDescription(await mine.createOffer());
  await new Promise(r => {
    if (mine.iceGatheringState === 'complete') { r(); return; }
    mine.onicegatheringstatechange = () => { if (mine.iceGatheringState === 'complete') r(); };
    setTimeout(r, 1500);
  });
  const ac = new AbortController(), to = setTimeout(() => ac.abort(), 5000);
  const res = await fetch('/whep/' + path + '/whep', {
    method: 'POST', headers: {'Content-Type': 'application/sdp'}, body: mine.localDescription.sdp, signal: ac.signal
  });
  clearTimeout(to);
  if (!res.ok) throw new Error('whep ' + res.status);
  const ans = await res.text();
  // WebRTC не умеет AAC из OBS: если звука в ответе нет, играем через HLS, там звук работает
  if (!/^m=audio [1-9]/m.test(ans)) { throw new Error('no audio in webrtc'); }
  await mine.setRemoteDescription({type: 'answer', sdp: ans});
  mine.onconnectionstatechange = () => {
    const st = mine.connectionState;
    if (pc === mine && (st === 'failed' || st === 'closed')) {
      seen = false; v.style.opacity = 0; killRtc(); sync(); setTimeout(start, 3000);
    }
  };
  for (let i = 0; i < 40 && !seen; i++) { await new Promise(r => setTimeout(r, 200)); }
  if (!seen) { throw new Error('no media'); }
}
async function start() {
  v.onerror = null; seen = false; killRtc();
  if (window.RTCPeerConnection) {
    try { await whep(key + '_opus'); return; } catch (e) { killRtc(); }
  }
  hlsPlay();
}
function hlsPlay() {
  if (window.Hls && Hls.isSupported()) {
    const h = hls = new Hls({lowLatencyMode: false, manifestLoadingMaxRetry: 6, manifestLoadingRetryDelay: 1000});
    h.loadSource(src); h.attachMedia(v);
    h.on(Hls.Events.MANIFEST_PARSED, () => v.play().catch(() => {}));
    h.on(Hls.Events.ERROR, (e, d) => {
      if (d.fatal) { h.destroy(); hls = null; seen = false; v.style.opacity = 0; msg(L('Нет сигнала (') + d.details + L(', код ') + (d.response ? d.response.code : L('нет ответа')) + ').'); setTimeout(start, 4000); }
    });
  } else if (v.canPlayType('application/vnd.apple.mpegurl')) {
    v.src = src;
    v.onerror = () => { v.onerror = null; seen = false; v.style.opacity = 0; msg(L('Нет сигнала.')); setTimeout(start, 4000); };
  }
  else { msg(L('Плеер hls.js не загрузился, проверь файл static/hls.min.js.')); }
}
let hls = null, seen = false, tmr = null;
const P = document.getElementById('player'), big = document.getElementById('big');
const bPlay = document.getElementById('bPlay'), bMute = document.getElementById('bMute');
const bLive = document.getElementById('bLive'), bFs = document.getElementById('bFs'), vol = document.getElementById('vol');
const I = {
  play: '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>',
  pause: '<svg viewBox="0 0 24 24"><path d="M6 5h4v14H6zM14 5h4v14h-4z"/></svg>',
  vol: '<svg viewBox="0 0 24 24"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3A4.5 4.5 0 0 0 14 8v8a4.5 4.5 0 0 0 2.5-4zM14 3.2v2.1a7 7 0 0 1 0 13.4v2.1a9 9 0 0 0 0-17.6z"/></svg>',
  mute: '<svg viewBox="0 0 24 24"><path d="M3 9v6h4l5 5V4L7 9H3zm13.6 3 2.7-2.7-1.4-1.4-2.7 2.7-2.7-2.7-1.4 1.4 2.7 2.7-2.7 2.7 1.4 1.4 2.7-2.7 2.7 2.7 1.4-1.4z"/></svg>',
  fs: '<svg viewBox="0 0 24 24"><path d="M5 5h5v2H7v3H5zm9 0h5v5h-2V7h-3zM5 14h2v3h3v2H5zm12 0h2v5h-5v-2h3z"/></svg>'
};
bFs.innerHTML = I.fs;
try { const sv = parseFloat(localStorage.getItem('vol')); if (sv >= 0 && sv <= 1) v.volume = sv; } catch (e) {}

function edge() {
  if (hls && hls.liveSyncPosition) return hls.liveSyncPosition;
  return v.seekable.length ? v.seekable.end(v.seekable.length - 1) : v.currentTime;
}
function atLive() { return !v.paused && edge() - v.currentTime < 10; }
function toLive() { if (!v.srcObject) { v.currentTime = edge(); } v.play().catch(() => {}); }
function toggle() { if (v.paused) { v.play().catch(() => {}); } else { v.pause(); } }
function sync() {
  bPlay.innerHTML = v.paused ? I.play : I.pause;
  const m = v.muted || v.volume === 0;
  bMute.innerHTML = m ? I.mute : I.vol;
  vol.value = m ? 0 : v.volume;
  const live = atLive();
  bLive.classList.toggle('off', !live);
  bLive.textContent = live ? L('В эфире') : L('К эфиру');
  P.classList.toggle('seen', seen);
  P.classList.toggle('paused', v.paused && seen);
  big.style.display = (seen && v.muted && !v.paused) ? 'block' : 'none';
}
function poke() {
  P.classList.add('show');
  clearTimeout(tmr);
  tmr = setTimeout(() => P.classList.remove('show'), 3000);
}
function fs() {
  const d = document;
  if (d.fullscreenElement || d.webkitFullscreenElement) { (d.exitFullscreen || d.webkitExitFullscreen).call(d); }
  else if (P.requestFullscreen) { P.requestFullscreen(); }
  else if (P.webkitRequestFullscreen) { P.webkitRequestFullscreen(); }
  else if (v.webkitEnterFullscreen) { v.webkitEnterFullscreen(); }
}

bPlay.onclick = () => { toggle(); poke(); };
bMute.onclick = () => { v.muted = !v.muted; if (!v.muted && v.volume === 0) v.volume = 0.5; poke(); };
vol.oninput = () => { v.volume = +vol.value; v.muted = v.volume === 0; poke(); };
bLive.onclick = () => { toLive(); poke(); };
bFs.onclick = fs;
big.onclick = () => { v.muted = false; v.play().catch(() => {}); };
v.addEventListener('pointerup', e => {
  if (e.pointerType === 'mouse') { if (e.button === 0) toggle(); }
  else if (P.classList.contains('show')) { P.classList.remove('show'); }
  else { poke(); }
});
v.addEventListener('dblclick', fs);
P.addEventListener('pointermove', e => { if (e.pointerType === 'mouse') poke(); });
['play', 'pause', 'volumechange', 'timeupdate'].forEach(n => v.addEventListener(n, sync));
v.addEventListener('volumechange', () => { try { localStorage.setItem('vol', v.volume); } catch (e) {} });
document.addEventListener('keydown', e => {
  const t = e.target.tagName;
  if (/INPUT|TEXTAREA|SELECT/.test(t) || e.ctrlKey || e.metaKey || e.altKey) return;
  if ((e.code === 'Space' && t !== 'BUTTON') || e.key === 'k') { e.preventDefault(); toggle(); }
  else if (e.key === 'm') { bMute.click(); }
  else if (e.key === 'f') { fs(); }
  else if (e.key === 'l') { toLive(); }
});
v.addEventListener('playing', () => { seen = true; v.style.opacity = 1; sig.style.display = 'none'; sync(); });
sync();
start();
</script>{% endif %}
<script>
(function () {
  const sid = {{ s.id }};
  const pad = n => String(n).padStart(2, '0');
  {% if live %}
  const vn = document.getElementById('vn'), up = document.getElementById('up'), t0 = Date.now() - {{ s.elapsed }} * 1000;
  async function ping() {
    try { const r = await fetch('/api/ping/' + sid, {method: 'POST'}); const d = await r.json(); if (vn && d.live) vn.textContent = d.viewers; } catch (e) {}
  }
  ping(); setInterval(ping, 15000);
  setInterval(() => { const s = Math.max(0, Math.floor((Date.now() - t0) / 1000)); up.textContent = Math.floor(s / 3600) + ':' + pad(Math.floor(s % 3600 / 60)) + ':' + pad(s % 60); }, 1000);
  const bT = document.getElementById('bTheatre');
  function theatre(on) { document.body.classList.toggle('theatre', on); try { localStorage.setItem('theatre', on ? '1' : '0'); } catch (e) {} }
  bT.innerHTML = '<svg viewBox="0 0 24 24"><path d="M19 7H5a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2zm0 8H5V9h14v6z"/></svg>';
  bT.onclick = () => theatre(!document.body.classList.contains('theatre'));
  try { if (localStorage.getItem('theatre') === '1') theatre(true); } catch (e) {}
  document.addEventListener('keydown', e => {
    if (/INPUT|TEXTAREA|SELECT/.test(e.target.tagName) || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === 't') theatre(!document.body.classList.contains('theatre'));
  });
  const ab = document.getElementById('alertbox');
  window.onDonation = d => {
    const el = document.createElement('div'); el.className = 'al'; el.textContent = d.u + L(' задонатил ') + d.a + ' ₸';
    if (d.x) { const s = document.createElement('small'); s.textContent = d.x; el.append(s); }
    ab.append(el); setTimeout(() => el.remove(), 7200);
  };
  const df = document.getElementById('donate');
  df.querySelectorAll('.quick button').forEach(b => { b.onclick = () => { df.amount.value = b.dataset.a; }; });
  df.onsubmit = async e => {
    e.preventDefault();
    try {
      const r = await fetch(df.action, {method: 'POST', headers: {'X-Requested-With': 'fetch'}, body: new URLSearchParams(new FormData(df))});
      const d = await r.json();
      if (d.login) { location.href = '/login'; return; }
      toast(d.msg, d.ok ? 'ok' : 'err');
      if (d.ok) df.reset();
    } catch (err) { toast(L('Нет связи с сервером'), 'err'); }
  };
  {% endif %}
})();
</script>{% endblock %}
"""

PROFILE = r"""{% extends "base.html" %}{% block body %}
<h1>{{ _('Мой профиль') }}</h1><div class="cols"><div class="panel"><h2>{{ _('Мои донаты') }}</h2>{% if dons %}<p class="muted">{{ _('Всего отправлено:') }} <b>{{ total|money }} ₸</b></p>{% endif %}
  {% if dons %}<table><tr><th>{{ _('Стример') }}</th><th>{{ _('Стрим') }}</th><th>{{ _('Сумма') }}</th></tr>
  {% for d in dons %}<tr><td>{{ d.nickname }}</td><td>{{ d.title }}</td><td>{{ d.amount|money }} ₸</td></tr>{% endfor %}</table>
  {% else %}<p class="muted">{{ _('Ты пока никого не поддержал. Открой любой эфир и отправь донат.') }}</p>{% endif %}</div>
<div class="panel"><h2>{{ _('Подписки') }}</h2>
  {% for f in follows %}<div class="row"><span>{{ f.nickname }}</span>
    {% if f.live_id %}<a class="btn live" href="/stream/{{ f.live_id }}">{{ _('В эфире') }}</a>{% endif %}</div>
  {% else %}<p class="muted">{{ _('Подписок пока нет.') }}</p>{% endfor %}</div></div>{% endblock %}"""

STUDIO = r"""{% extends "base.html" %}{% block title %}{{ _('Студия - StreamHub') }}{% endblock %}{% block body %}
<h1>{{ _('Студия') }} <a class="btn ghost" href="/studio/stats" style="font-size:14px;vertical-align:middle">{{ _('Статистика по эфирам') }}</a>
  <a class="btn ghost" href="/studio/best" style="font-size:14px;vertical-align:middle">{{ _('Лучшие эфиры') }}</a></h1>
<div class="stats s4">
  <div class="panel"><b>{{ stats.streams }}</b><span class="muted">{{ _('стримов') }}</span></div>
  <div class="panel"><b>{{ stats.views }}</b><span class="muted">{{ _('просмотров') }}</span></div>
  <div class="panel"><b>{{ stats.followers }}</b><span class="muted">{{ _('подписчиков') }}</span></div>
  <div class="panel"><b>{{ stats.total|money }} ₸</b><span class="muted">{{ _('донатов всего') }}</span></div>
</div>
{% if cur %}<div class="panel"><h2>{{ _('Сейчас в эфире') }}</h2>
  <div class="stat" style="margin:0 0 14px"><span class="lv"><u></u><b id="sv">{{ cur.viewers }}</b>&nbsp;{{ _('зрителей сейчас') }}</span><span>{{ _('пик') }} <b id="sp">{{ cur.peak_viewers }}</b></span><span>{{ _('просмотров') }} <b id="sw">{{ cur.views }}</b></span><span>{{ _('идёт') }} <b id="su">{{ cur.elapsed|dur }}</b></span></div>
  <form method="post" action="/studio/update"><div class="two">
    <div><label>{{ _('Название стрима') }}</label><input name="title" value="{{ cur.title }}" required maxlength="100"></div>
    <div><label>{{ _('Категория') }}</label><select name="category">{% for c in cats %}<option value="{{ c.id }}" {{ 'selected' if c.id == cur.category_id }}>{{ _(c.name) }}</option>{% endfor %}</select></div></div>
    <button class="btn ghost">{{ _('Обновить название и категорию') }}</button></form>
  <div class="acts" style="margin-top:14px"><a class="btn" href="/stream/{{ cur.id }}">{{ _('Открыть эфир') }}</a>
  <form method="post" action="/studio/end" data-confirm="{{ _('Завершить эфир?') }}"><button class="btn live">{{ _('Завершить эфир') }}</button></form></div></div>
{% else %}<form class="panel" method="post" action="/studio/start" enctype="multipart/form-data"><h2>{{ _('Начать эфир') }}</h2>
  <label>{{ _('Категория') }}</label><select name="category">{% for c in cats %}<option value="{{ c.id }}">{{ _(c.name) }}</option>{% endfor %}</select>
  <label>{{ _('Название') }}</label><input name="title" required maxlength="100">
  <label>{{ _('Обложка стрима (необязательно)') }}</label><input name="cover" type="file" accept="image/*">
  <button class="btn live">{{ _('Начать стрим') }}</button><p class="muted" style="margin-bottom:0">{{ _('Подписчики получат уведомление, что ты в эфире.') }}</p></form>{% endif %}
<div class="two">
  <div class="panel"><h2>{{ _('Донаты за 7 дней, ₸') }}</h2><div class="bars">{% for b in dons_week %}<div><b>{{ b.v|money if b.v else '' }}</b><i style="height:{{ b.h }}%"></i>{{ b.label }}</div>{% endfor %}</div></div>
  <div class="panel"><h2>{{ _('Новые подписчики за 7 дней') }}</h2><div class="bars">{% for b in fol_week %}<div><b>{{ b.v|int if b.v else '' }}</b><i style="height:{{ b.h }}%"></i>{{ b.label }}</div>{% endfor %}</div></div>
</div>
<div class="two">
  <form class="panel" method="post" action="/studio/chat"><h2>{{ _('Режимы чата') }}</h2>
    <label>{{ _('Медленный режим') }}</label><select name="slow">{% for v, t in ((0, _('Выключен')), (3, _('3 секунды')), (5, _('5 секунд')), (10, _('10 секунд')), (30, _('30 секунд')), (60, _('1 минута'))) %}<option value="{{ v }}" {{ 'selected' if cfg.slow_mode == v }}>{{ t }}</option>{% endfor %}</select>
    <label>{{ _('Кто может писать') }}</label><select name="fo">{% for v, t in (('off', _('Все')), ('0', _('Только подписчики')), ('10', _('Подписчики от 10 минут')), ('60', _('Подписчики от 1 часа')), ('1440', _('Подписчики от 1 дня')), ('10080', _('Подписчики от 1 недели'))) %}<option value="{{ v }}" {{ 'selected' if (cfg.followers_only is none and v == 'off') or (cfg.followers_only is not none and v == cfg.followers_only|string) }}>{{ t }}</option>{% endfor %}</select>
    <button class="btn">{{ _('Сохранить') }}</button>
    <p class="muted" style="margin-bottom:0">{{ _('То же можно делать командами в чате: /slow, /followers, /clear. Список команд: /help.') }}</p></form>
  <div class="panel"><h2>{{ _('Модераторы чата') }}</h2>
    <div class="chips">{% for m in mods %}<span class="chipx">{{ m.username }}<form method="post" action="/studio/mod/remove/{{ m.id }}"><button title="{{ _('Убрать из модераторов') }}">&times;</button></form></span>{% else %}<span class="muted">{{ _('Пока никого. Модератор удаляет сообщения и банит нарушителей.') }}</span>{% endfor %}</div>
    <form method="post" action="/studio/mod/add" style="display:flex;gap:8px;margin-top:12px"><input name="name" placeholder="{{ _('Ник зрителя') }}" required style="margin:0"><button class="btn">{{ _('Добавить') }}</button></form>
    {% if appeals %}<h2 style="margin-top:18px" id="appeals">{{ _('Обжалования банов') }}</h2>
      {% for ap in appeals %}<div style="border-bottom:1px solid var(--line);padding:8px 0"><b>{{ ap.username }}</b> <span class="muted">{{ ap.created_at|dt('%d.%m %H:%M') }}</span>
        <p style="margin:4px 0 8px;white-space:pre-wrap">{{ ap.text }}</p>
        <div class="acts"><form method="post" action="/studio/appeal/{{ ap.id }}/accept"><button class="btn">{{ _('Снять бан') }}</button></form>
          <form method="post" action="/studio/appeal/{{ ap.id }}/reject"><button class="btn ghost">{{ _('Отклонить') }}</button></form></div></div>{% endfor %}{% endif %}
    {% if bans %}<h2 style="margin-top:18px">{{ _('Заблокированные в чате') }}</h2><div class="chips">{% for b in bans %}<span class="chipx">{{ b.username }}{% if b.expires_at %} {{ _('(таймаут)') }}{% endif %}<form method="post" action="/studio/unban/{{ b.id }}"><button title="{{ _('Разблокировать') }}">&times;</button></form></span>{% endfor %}</div>{% endif %}</div>
</div>
{% if cur %}{% if poll and poll.active %}<div class="panel"><h2>{{ _('Опрос идёт:') }} {{ poll.q }}</h2>
  {% for o in poll.opts %}<div class="row"><span>{{ o.t }}</span><b>{{ o.n }} {{ _('гол.') }}</b></div>{% endfor %}
  <form method="post" action="/studio/poll/end" style="margin-top:12px"><button class="btn ghost">{{ _('Завершить опрос') }}</button></form></div>
{% else %}<form class="panel" method="post" action="/studio/poll"><h2>{{ _('Опрос в чате') }}</h2>
  <label>{{ _('Вопрос') }}</label><input name="question" required maxlength="120" placeholder="{{ _('Во что играем дальше?') }}">
  <label>{{ _('Варианты ответа (минимум два)') }}</label>
  <input name="opt" required maxlength="60" placeholder="{{ _('Вариант 1') }}"><input name="opt" required maxlength="60" placeholder="{{ _('Вариант 2') }}">
  <input name="opt" maxlength="60" placeholder="{{ _('Вариант 3 (необязательно)') }}"><input name="opt" maxlength="60" placeholder="{{ _('Вариант 4 (необязательно)') }}">
  <label>{{ _('Длительность') }}</label><select name="minutes"><option value="1">{{ _('1 минута') }}</option><option value="2" selected>{{ _('2 минуты') }}</option><option value="5">{{ _('5 минут') }}</option><option value="10">{{ _('10 минут') }}</option></select>
  <button class="btn">{{ _('Запустить опрос') }}</button></form>{% endif %}{% endif %}
<div class="panel"><h2>{{ _('Как транслировать в OBS') }}</h2>
  <div class="row"><span>{{ _('Сервер') }}</span><b>rtmp://{{ request.host.split(':')[0] }}</b></div>
  <div class="row"><span>{{ _('Ключ потока') }}</span><b style="word-break:break-all">streamer_{{ me.sid }}?user=s&amp;pass={{ key }}</b></div>
  <p class="muted">{{ _('В OBS: Настройки, Вещание, Сервис: Свой. Сначала должен работать mediamtx, затем начни эфир здесь и нажми «Запустить трансляцию» в OBS.') }}</p>
  <form method="post" action="/studio/key/reset" data-confirm="{{ _('Сбросить ключ потока? Старый ключ перестанет работать, и его нужно будет заменить в OBS.') }}"><button class="btn ghost">{{ _('Сбросить ключ потока') }}</button></form></div>
<div class="panel"><h2>{{ _('Алерты в OBS') }}</h2>
  <p class="muted">{{ _('В OBS добавь источник «Браузер», вставь эту ссылку и поставь размер 800 на 300. Когда кто-то задонатит или подпишется, на стриме появится анимация. Ссылка секретная, не показывай её никому.') }}</p>
  <div class="copy"><input id="ovl" readonly value="{{ overlay }}"><button class="btn" type="button" data-copy-from="ovl">{{ _('Копировать') }}</button></div></div>
<div class="cols"><div>
  <div class="panel"><h2>{{ _('Мои стримы') }}</h2>
    <table><tr><th>{{ _('Название') }}</th><th>{{ _('Категория') }}</th><th>{{ _('Начало') }}</th><th>{{ _('Статус') }}</th><th>{{ _('Пик') }}</th><th>{{ _('Просмотров') }}</th></tr>
    {% for s in streams %}<tr><td><a href="/stream/{{ s.id }}">{{ s.title }}</a></td><td>{{ _(s.category) }}</td>
      <td>{{ s.started_at.strftime('%d.%m %H:%M') }}</td><td>{{ _('в эфире') if not s.ended_at else _('завершён') }}</td><td>{{ s.peak_viewers }}</td><td>{{ s.views }}</td></tr>
    {% else %}<tr><td colspan="6" class="muted">{{ _('Стримов пока нет, запусти первый.') }}</td></tr>{% endfor %}</table></div>
  <div class="panel"><h2>{{ _('Последние донаты') }}</h2>
    <table><tr><th>{{ _('Зритель') }}</th><th>{{ _('Сумма') }}</th><th>{{ _('Сообщение') }}</th><th>{{ _('Стрим') }}</th></tr>
    {% for d in dons %}<tr><td>{{ d.username }}</td><td>{{ d.amount|money }} ₸</td><td>{{ d.message or '' }}</td><td>{{ d.title }}</td></tr>
    {% else %}<tr><td colspan="4" class="muted">{{ _('Донатов пока нет.') }}</td></tr>{% endfor %}</table></div>
</div><aside><div class="panel"><h2>{{ _('Подписчики') }}</h2>
  {% for f in fol %}<div class="row"><span>{{ f.username }}</span><span class="muted">{{ f.followed_at.strftime('%d.%m') }}</span></div>
  {% else %}<p class="muted">{{ _('Пока никого.') }}</p>{% endfor %}</div></aside></div>
{% if cur %}<script>
(function () {
  const id = {{ cur.id }}, t0 = Date.now() - {{ cur.elapsed }} * 1000, pad = n => String(n).padStart(2, '0');
  const sv = document.getElementById('sv'), sp = document.getElementById('sp'), sw = document.getElementById('sw'), su = document.getElementById('su');
  setInterval(() => { const s = Math.max(0, Math.floor((Date.now() - t0) / 1000)); su.textContent = Math.floor(s / 3600) + ':' + pad(Math.floor(s % 3600 / 60)) + ':' + pad(s % 60); }, 1000);
  setInterval(async () => {
    try { const d = await (await fetch('/api/state/' + id, {cache: 'no-store'})).json(); if (d.live) { sv.textContent = d.viewers; sp.textContent = d.peak; sw.textContent = d.views; } } catch (e) {}
  }, 10000);
})();
</script>{% endif %}{% endblock %}
"""

STATS = r"""{% extends "base.html" %}{% block title %}{{ _('Статистика по эфирам - StreamHub') }}{% endblock %}{% block body %}
<h1>{{ _('Статистика по эфирам') }} <a class="btn ghost" href="/studio" style="font-size:14px;vertical-align:middle">{{ _('Назад в студию') }}</a></h1>
<form class="panel" method="get" action="/studio/stats"><div class="two">
  <div><label>{{ _('Категория') }}</label><select name="cat"><option value="0">{{ _('Все категории') }}</option>
    {% for c in cats %}<option value="{{ c.id }}" {{ 'selected' if c.id == f.cat }}>{{ _(c.name) }}</option>{% endfor %}</select></div>
  <div><label>{{ _('Учитывать донаты от, ₸') }}</label><input name="min" type="number" min="0" step="1" value="{{ f.min|int }}"></div></div>
  <label style="display:flex;gap:8px;align-items:center"><input type="hidden" name="all" value="0">
    <input type="checkbox" name="all" value="1" {{ 'checked' if show_all }} style="width:auto;margin:0">{{ _('Показывать эфиры без донатов') }}</label>
  <button class="btn">{{ _('Показать') }}</button></form>
<div class="stats">
  <div class="panel"><b>{{ rows|length }}</b><span class="muted">{{ _('эфиров') }}</span></div>
  <div class="panel"><b>{{ sum_cnt }}</b><span class="muted">{{ _('донатов') }}</span></div>
  <div class="panel"><b>{{ sum_total|money }} ₸</b><span class="muted">{{ _('сумма донатов') }}</span></div>
</div>
<div class="panel"><table><tr><th>{{ _('Эфир') }}</th><th>{{ _('Категория') }}</th><th>{{ _('Начало') }}</th><th>{{ _('Пик') }}</th><th>{{ _('Донатов') }}</th><th>{{ _('Сумма') }}</th><th>{{ _('Донатеры') }}</th></tr>
  {% for r in rows %}<tr><td><a href="/stream/{{ r.id }}">{{ r.title }}</a></td><td>{{ _(r.category) }}</td>
    <td>{{ r.started_at.strftime('%d.%m %H:%M') }}</td><td>{{ r.peak_viewers }}</td><td>{{ r.donations }}</td>
    <td>{{ r.total|money }} ₸</td><td>{{ r.donors or '—' }}</td></tr>
  {% else %}<tr><td colspan="7" class="muted">{{ _('Под выбранные условия эфиров нет.') }}</td></tr>{% endfor %}</table></div>
{% endblock %}
"""

BEST = r"""{% extends "base.html" %}{% block title %}{{ _('Лучшие эфиры - StreamHub') }}{% endblock %}{% block body %}
<h1>{{ _('Лучшие эфиры') }} <a class="btn ghost" href="/studio" style="font-size:14px;vertical-align:middle">{{ _('Назад в студию') }}</a></h1>
<form class="panel" method="get" action="/studio/best">
  <label>{{ _('Эфиры, где был зритель (писал в чат или донатил)') }}</label>
  <input name="who" value="{{ who }}" maxlength="50" placeholder="{{ _('Ник зрителя, можно часть') }}">
  <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" name="above" value="1" {{ 'checked' if above }} style="width:auto;margin:0">
    {{ _('Только эфиры, где пик зрителей выше моего среднего') }}</label>
  <button class="btn">{{ _('Показать') }}</button></form>
<div class="stats">
  <div class="panel"><b>{{ rows|length }}</b><span class="muted">{{ _('эфиров') }}</span></div>
  <div class="panel"><b>{{ avg if avg is not none else 0 }}</b><span class="muted">{{ _('мой средний пик зрителей') }}</span></div>
  <div class="panel"><b>{{ rows[0].peak_viewers if rows else 0 }}</b><span class="muted">{{ _('лучший пик в списке') }}</span></div>
</div>
<div class="panel"><table><tr><th>{{ _('Эфир') }}</th><th>{{ _('Категория') }}</th><th>{{ _('Начало') }}</th><th>{{ _('Пик') }}</th><th>{{ _('Средний пик в категории') }}</th><th>{{ _('Сообщений в чате') }}</th></tr>
  {% for r in rows %}<tr><td><a href="/stream/{{ r.id }}">{{ r.title }}</a></td><td>{{ _(r.category) }}</td>
    <td>{{ r.started_at.strftime('%d.%m %H:%M') }}</td>
    <td><b>{{ r.peak_viewers }}</b>{% if avg is not none and r.peak_viewers > avg %} <span class="muted">▲</span>{% endif %}</td>
    <td>{{ r.cat_avg }}</td><td>{{ r.messages }}</td></tr>
  {% else %}<tr><td colspan="6" class="muted">{{ _('Этот зритель не писал в чат и не донатил на твоих эфирах.') if who else _('Эфиров пока нет.') }}</td></tr>{% endfor %}</table></div>
{% endblock %}
"""

PRIVACY = r"""{% extends "base.html" %}{% block title %}{{ _('Конфиденциальность - StreamHub') }}{% endblock %}{% block body %}
<h1>{{ _('Центр конфиденциальности') }}</h1>
<div class="panel about" style="max-width:820px">
  <p>{{ _('Здесь честно написано, какие данные хранит StreamHub, зачем и как ими управлять.') }}</p>
  <h2>{{ _('Что мы храним') }}</h2>
  <div class="row"><span>{{ _('Ник и пароль') }}</span><span class="muted">{{ _('пароль хранится только в виде хэша, сам пароль никто не видит') }}</span></div>
  <div class="row"><span>{{ _('Почта') }}</span><span class="muted">{{ _('только если ты сам её привязал в настройках') }}</span></div>
  <div class="row"><span>{{ _('Аватарка, баннер, описание канала') }}</span><span class="muted">{{ _('то, что ты загрузил и написал') }}</span></div>
  <div class="row"><span>{{ _('Эфиры, сообщения в чате, донаты, подписки') }}</span><span class="muted">{{ _('чтобы сайт работал: чат, записи, статистика') }}</span></div>
  <div class="row"><span>{{ _('Жалобы, обжалования, отзывы') }}</span><span class="muted">{{ _('чтобы их рассмотрели') }}</span></div>
  <div class="row"><span>{{ _('Уведомления') }}</span><span class="muted">{{ _('удаляются через 30 дней') }}</span></div>
  <h2>Cookie</h2>
  <div class="row"><span>session</span><span class="muted">{{ _('вход в аккаунт и счётчик зрителей') }}</span></div>
  <div class="row"><span>lang, theme</span><span class="muted">{{ _('выбранный язык и тема оформления') }}</span></div>
  <p class="muted">{{ _('Рекламных и следящих cookie нет. Данные не продаются и не передаются третьим лицам.') }}</p>
  <h2>{{ _('Кто видит твои данные') }}</h2>
  <p>{{ _('Ник, аватарка, канал, сообщения в чате и донаты на эфире видят все зрители. Почту и пароль не видит никто, кроме тебя. Жалобы видит только администратор сайта, обжалование бана видит стример, который выдал бан.') }}</p>
  <h2>{{ _('Как управлять') }}</h2>
  <p>{{ _('Ник, пароль, почту, аватарку и описание можно изменить или удалить в') }} <a href="/settings" style="color:var(--accent)">{{ _('настройках') }}</a>. {{ _('Чтобы удалить аккаунт целиком, напиши через') }} <a href="/feedback" style="color:var(--accent)">{{ _('форму отзыва') }}</a>.</p>
</div>{% endblock %}
"""

REPORTS = r"""{% extends "base.html" %}{% block title %}{{ _('Жалобы и обжалования - StreamHub') }}{% endblock %}{% block body %}
<h1>{{ _('Жалобы и обжалования') }}</h1>
<div class="cols"><div>
  <form class="panel" method="post" action="/reports"><h2>{{ _('Пожаловаться') }}</h2>
    <label>{{ _('На что жалоба') }}</label><select name="kind">{% for k, t in KINDS.items() %}<option value="{{ k }}" {{ 'selected' if k == pre.kind }}>{{ _(t) }}</option>{% endfor %}</select>
    <label>{{ _('Ник или ссылка на эфир') }}</label><input name="target" value="{{ pre.target }}" required maxlength="100" placeholder="{{ _('Ник канала или зрителя, или ссылка /stream/123') }}">
    <label>{{ _('Причина') }}</label><select name="reason">{% for k, t in REASONS.items() %}<option value="{{ k }}">{{ _(t) }}</option>{% endfor %}</select>
    <label>{{ _('Подробности (необязательно)') }}</label><textarea name="details" rows="4" maxlength="1000" placeholder="{{ _('Что случилось и когда') }}"></textarea>
    <button class="btn">{{ _('Отправить жалобу') }}</button>
    <p class="muted" style="margin-bottom:0">{{ _('Жалобу рассмотрит администратор. Ответ придёт в уведомления.') }}</p></form>
  <div class="panel"><h2>{{ _('Мои жалобы') }}</h2>
    {% if mine %}<table><tr><th>№</th><th>{{ _('На что') }}</th><th>{{ _('Причина') }}</th><th>{{ _('Статус') }}</th></tr>
    {% for r in mine %}<tr><td>{{ r.id }}</td><td>{{ _(KINDS[r.target_kind]) }}: {{ r.target }}</td><td>{{ _(REASONS[r.reason]) }}</td><td>{{ _(REPORT_STATUS[r.status]) }}</td></tr>{% endfor %}</table>
    {% else %}<p class="muted" style="margin:0">{{ _('Ты пока не отправлял жалоб.') }}</p>{% endif %}</div>
</div><aside>
  <div class="panel" id="appeal"><h2>{{ _('Обжаловать бан в чате') }}</h2>
    {% for b in bans %}<div style="border-bottom:1px solid var(--line);padding:8px 0 12px">
      <b>{{ b.nickname }}</b> <span class="muted">{{ _('навсегда') if not b.expires_at else _('до {d}', d=b.expires_at|dt('%d.%m %H:%M')) }}</span>
      {% if b.appeal == 'new' %}<p class="muted" style="margin:6px 0 0">{{ _('Обжалование отправлено, ждём решения стримера.') }}</p>
      {% else %}<form method="post" action="/reports/appeal/{{ b.streamer_id }}" style="margin-top:8px">
        <textarea name="text" rows="3" maxlength="1000" required placeholder="{{ _('Почему бан стоит снять') }}"></textarea>
        <button class="btn ghost">{{ _('Отправить обжалование') }}</button></form>{% endif %}</div>
    {% else %}<p class="muted" style="margin:0">{{ _('У тебя нет банов в чатах. Если стример тебя заблокирует, здесь можно будет попросить снять бан.') }}</p>{% endfor %}
    {% if appeals %}<h2 style="margin-top:16px">{{ _('Мои обжалования') }}</h2>
    {% for ap in appeals %}<div class="row"><span>{{ ap.nickname }}</span><span class="muted">{{ _(APPEAL_STATUS[ap.status]) }}</span></div>{% endfor %}{% endif %}</div>
</aside></div>{% endblock %}
"""

FEEDBACK = r"""{% extends "base.html" %}{% block title %}{{ _('Отправить отзыв - StreamHub') }}{% endblock %}{% block body %}
<h1>{{ _('Отправить отзыв') }}</h1>
{% if me %}<form class="panel" method="post" action="/feedback" style="max-width:620px">
  <p class="muted" style="margin-top:0">{{ _('Что нравится, что сломалось, чего не хватает? Отзыв прочитает команда сайта.') }}</p>
  <label>{{ _('Оценка сайта') }}</label><div class="stars">{% for i in range(5, 0, -1) %}<input type="radio" name="rating" value="{{ i }}" id="r{{ i }}"><label for="r{{ i }}" title="{{ i }}">&#9733;</label>{% endfor %}</div>
  <label>{{ _('Отзыв') }}</label><textarea name="text" rows="6" maxlength="2000" required placeholder="{{ _('Напиши, что думаешь о StreamHub') }}"></textarea>
  <button class="btn">{{ _('Отправить') }}</button></form>
{% else %}<div class="panel">{{ _('Чтобы оставить отзыв,') }} <a href="/login" style="color:var(--accent)">{{ _('войди в аккаунт') }}</a>.</div>{% endif %}
{% endblock %}
"""

ADMIN = r"""{% extends "base.html" %}{% block title %}{{ _('Админка - StreamHub') }}{% endblock %}{% block body %}
<h1>{{ _('Админка') }}</h1>
<div class="tools">{% for k, t in REPORT_STATUS.items() %}<a class="chip {{ 'on' if k == st }}" href="/admin?status={{ k }}">{{ _(t) }} ({{ counts.get(k, 0) }})</a>{% endfor %}</div>
<div class="panel"><h2>{{ _('Жалобы') }}</h2>
  <table><tr><th>№</th><th>{{ _('От кого') }}</th><th>{{ _('На что') }}</th><th>{{ _('Причина') }}</th><th>{{ _('Подробности') }}</th><th></th></tr>
  {% for r in rows %}<tr><td>{{ r.id }}<br><span class="muted">{{ r.created_at|dt('%d.%m %H:%M') }}</span></td><td>{{ r.reporter }}</td>
    <td>{{ _(KINDS[r.target_kind]) }}: {% if r.target_kind == 'stream' and r.target.isdigit() %}<a href="/stream/{{ r.target }}" style="color:var(--accent)">/stream/{{ r.target }}</a>{% elif r.target_kind == 'channel' %}<a href="/u/{{ r.target }}" style="color:var(--accent)">{{ r.target }}</a>{% else %}{{ r.target }}{% endif %}</td>
    <td>{{ _(REASONS[r.reason]) }}</td><td>{{ r.details or '' }}</td>
    <td>{% if r.status == 'new' %}<div class="acts"><form method="post" action="/admin/report/{{ r.id }}/resolved"><button class="btn">{{ _('Решена') }}</button></form><form method="post" action="/admin/report/{{ r.id }}/rejected"><button class="btn ghost">{{ _('Отклонить') }}</button></form></div>{% endif %}</td></tr>
  {% else %}<tr><td colspan="6" class="muted">{{ _('Жалоб нет.') }}</td></tr>{% endfor %}</table></div>
<div class="panel" id="cstats"><div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap"><h2 style="margin:0">{{ _('Статистика категорий') }}</h2>
  <form method="post" action="/admin/refresh-stats" style="display:flex;gap:10px;align-items:center"><span class="muted">{{ _('Данные на') }} {{ cstats[0].refreshed_at|dt('%d.%m.%Y %H:%M:%S') if cstats else '-' }}</span><button class="btn ghost">{{ _('Обновить') }}</button></form></div>
  <table style="margin-top:8px"><tr><th>{{ _('Категория') }}</th><th>{{ _('Эфиров') }}</th><th>{{ _('Стримеров') }}</th><th>{{ _('Просмотров') }}</th><th>{{ _('Лучший пик') }}</th><th>{{ _('Донаты, ₸') }}</th></tr>
  {% for c in cstats %}<tr><td>{{ _(c.category) }}</td><td>{{ c.streams }}</td><td>{{ c.streamers }}</td><td>{{ c.views }}</td><td>{{ c.best_peak }}</td><td>{{ c.donations|money }}</td></tr>{% endfor %}</table></div>
<div class="panel"><h2>{{ _('Отзывы') }}</h2>
  {% for f in fb %}<div style="border-bottom:1px solid var(--line);padding:8px 0"><b>{{ f.username or '—' }}</b> {% if f.rating %}<span style="color:#f5c518">{{ '★' * f.rating }}</span>{% endif %} <span class="muted">{{ f.created_at|dt('%d.%m.%Y %H:%M') }}</span><p style="margin:4px 0 0;white-space:pre-wrap">{{ f.text }}</p></div>
  {% else %}<p class="muted" style="margin:0">{{ _('Отзывов пока нет.') }}</p>{% endfor %}</div>
{% endblock %}
"""

SETTINGS = r"""{% extends "base.html" %}{% from "cards.html" import av %}{% block body %}
<h1>{{ _('Настройки') }}</h1>
<div style="max-width:560px">
  <div class="panel"><h2>{{ _('Аватарка') }}</h2>
    <div style="display:flex;gap:14px;align-items:center;margin-bottom:12px">{{ av(a.name, a.sid, img.avatar, "lg") }}<span class="muted">{{ _('png, jpg, webp или gif, до 5 МБ') }}</span></div>
    <form method="post" action="/settings/image/avatar" enctype="multipart/form-data">
      <input type="file" name="file" accept="image/*" required>
      <button class="btn">{{ _('Загрузить') }}</button>
      {% if img.avatar %}<button class="btn ghost" name="action" value="reset" formnovalidate>{{ _('Сбросить') }}</button>{% endif %}</form></div>
  <div class="panel"><h2>{{ _('Баннер канала') }}</h2>
    <div class="banner" style="height:110px;margin-bottom:12px;--h:{{ (a.sid * 47) % 360 }}{% if img.banner %};background:url('/static/{{ img.banner }}') center/cover{% endif %}"></div>
    <form method="post" action="/settings/image/banner" enctype="multipart/form-data">
      <input type="file" name="file" accept="image/*" required>
      <button class="btn">{{ _('Загрузить') }}</button>
      {% if img.banner %}<button class="btn ghost" name="action" value="reset" formnovalidate>{{ _('Сбросить') }}</button>{% endif %}</form></div>
  <form class="panel" method="post" action="/settings/bio"><h2>{{ _('О канале') }}</h2>
    <label>{{ _('Описание, до 500 символов. Его увидят на странице канала.') }}</label>
    <textarea name="bio" rows="4" maxlength="500" placeholder="{{ _('Расскажи о себе и о своих стримах') }}">{{ img.bio or '' }}</textarea>
    <button class="btn">{{ _('Сохранить описание') }}</button></form>
  <div class="panel"><h2>{{ _('Тема оформления') }}</h2><div class="themes">
    {% for k, t in themes.items() %}<form method="post" action="/settings/theme"><button class="th {{ 'on' if k == theme }}" name="t" value="{{ k }}" style="--a:{{ t[1] }};--b:{{ t[2] }}"><i></i>{{ _(t[0]) }}</button></form>{% endfor %}</div></div>
  <form class="panel" method="post" action="/settings/nick">
    <h2>{{ _('Ник') }}</h2>
    <label>{{ _('Новый ник') }}</label><input name="name" value="{{ acc.username }}" required maxlength="50" autocomplete="username">
    <button class="btn">{{ _('Сохранить ник') }}</button>
  </form>

  <form class="panel" method="post" action="/settings/password">
    <h2>{{ _('Пароль') }}</h2>
    <label>{{ _('Текущий пароль') }}</label><input name="old" type="password" required autocomplete="current-password">
    <label>{{ _('Новый пароль') }}</label><input name="new" type="password" required autocomplete="new-password">
    <label>{{ _('Повтори новый пароль') }}</label><input name="new2" type="password" required autocomplete="new-password">
    <button class="btn">{{ _('Сменить пароль') }}</button>
  </form>

  <form class="panel" method="post" action="/settings/email">
    <h2>{{ _('Почта') }}</h2>
    {% if acc.email %}<p class="muted">{{ _('Привязана:') }} <b style="color:var(--ok)">{{ acc.email }}</b></p>
    {% else %}<p class="muted">{{ _('Почта пока не привязана.') }}</p>{% endif %}
    <label>{{ _('Новая почта') if acc.email else _('Почта') }}</label>
    <input name="email" type="email" required maxlength="255" placeholder="name@mail.com" autocomplete="email">
    <button class="btn">{{ _('Изменить почту') if acc.email else _('Привязать почту') }}</button>
    {% if acc.email %}<button class="btn ghost" name="action" value="unlink" formnovalidate>{{ _('Отвязать') }}</button>{% endif %}
  </form>
</div>{% endblock %}"""

LIST = r"""{% extends "base.html" %}{% from "cards.html" import cards, cats, av %}
{% block title %}{{ head }} - StreamHub{% endblock %}
{% block body %}
{% if cat %}<div class="cathead"><div class="art" style="--h:{{ (cat.id * 67) % 360 }}{% if cat.cover %};background:url('{{ cat.cover if cat.cover.startswith('http') else '/static/' ~ cat.cover }}') center/cover{% endif %}">{% if not cat.cover %}<span class="ic">{{ icon }}</span>{% endif %}</div>
  <div><h1 style="margin:0 0 6px">{{ head }}</h1><span class="muted">{{ total }} {{ _('зрителей,') }} {{ live|length }} {{ _('прямых эфиров') }}</span></div></div>
<div class="tools"><a class="chip {{ 'on' if sort != 'new' }}" href="?sort=viewers">{{ _('По зрителям') }}</a><a class="chip {{ 'on' if sort == 'new' }}" href="?sort=new">{{ _('Сначала новые') }}</a></div>
{% else %}<h1>{{ head }}</h1>{% endif %}
{% if browse %}<div class="tools"><input class="finput" id="cf" placeholder="{{ _('Найти категорию') }}" autocomplete="off">
  <a class="chip {{ 'on' if sort != 'name' }}" href="/browse?sort=viewers">{{ _('По зрителям') }}</a><a class="chip {{ 'on' if sort == 'name' }}" href="/browse?sort=name">{{ _('По алфавиту') }}</a></div>
<script>document.getElementById('cf').addEventListener('input', function () { const t = this.value.toLowerCase(); document.querySelectorAll('.cats .cc').forEach(c => { c.style.display = c.textContent.toLowerCase().includes(t) ? '' : 'none'; }); });</script>{% endif %}
{% if cl %}<h2>{{ _('Категории') }}</h2>{{ cats(cl) }}{% endif %}
{% if people %}<h2>{{ _('Каналы') }}</h2><div class="panel">{% for p in people %}<a class="sch {{ 'on' if p.live_id }}" href="/u/{{ p.nickname }}"{% if p.live_id %} data-streamer="{{ p.id }}"{% endif %}>{{ av(p.nickname, p.id, p.avatar) }}<span><b>{{ p.nickname }}</b><small>{{ (_(p.category) ~ ', ' ~ p.viewers ~ _(' зрителей')) if p.live_id else _('Не в сети') }}</small></span></a>{% endfor %}</div>{% endif %}
{% if live %}<h2>{{ _('Прямые эфиры') }}</h2>{{ cards(live, true) }}{% endif %}
{% if past %}<h2>{{ _('Прошлые трансляции') }}</h2>{{ cards(past, false) }}{% endif %}
{% if not (cl or people or live or past) %}<div class="panel">{{ empty or _('Здесь пока ничего нет.') }}</div>{% endif %}{% endblock %}
"""

CHANNEL = r"""{% extends "base.html" %}{% from "cards.html" import cards, av %}
{% block title %}{{ st.nickname }} - StreamHub{% endblock %}
{% block head %}<meta property="og:title" content="{{ _('{c} на StreamHub', c=st.nickname) }}"><meta property="og:description" content="{{ (st.bio or _('Канал на StreamHub'))[:140] }}">{% endblock %}
{% block body %}
<div class="banner" style="--h:{{ (st.id * 47) % 360 }}{% if st.banner %};background:url('/static/{{ st.banner }}') center/cover{% endif %}"></div>
<div class="chead">{{ av(st.nickname, st.id, st.avatar, "xl") }}
  <div class="nm" style="flex:1"><h1 style="margin:0">{{ st.nickname }}{% if live %} <span class="badge" style="position:static;vertical-align:middle;margin-left:8px">{{ _('В эфире') }}</span>{% endif %}</h1><span class="muted"><span data-followers>{{ st.followers }}</span> {{ _('подписчиков') }}</span></div>
  {% if not me or me.sid != st.id %}<div class="acts" style="margin-top:52px"><form class="fol" method="post" action="/follow/{{ st.id }}"><button class="btn {{ 'ghost' if following else '' }}">&#9829; {{ _('Отписаться') if following else _('Подписаться') }}</button></form>
    <a class="btn ghost" href="/reports?kind=channel&amp;target={{ st.nickname|urlencode }}" title="{{ _('Пожаловаться на канал') }}">&#9873;</a></div>
  {% else %}<a class="btn ghost" style="margin-top:52px" href="/studio">{{ _('Студия') }}</a>{% endif %}</div>
<nav class="tabs"><a class="{{ 'on' if tab == 'home' }}" href="/u/{{ st.nickname|urlencode }}">{{ _('Главная') }}</a><a class="{{ 'on' if tab == 'videos' }}" href="/u/{{ st.nickname|urlencode }}/videos">{{ _('Видео') }}</a><a class="{{ 'on' if tab == 'about' }}" href="/u/{{ st.nickname|urlencode }}/about">{{ _('О канале') }}</a></nav>
{% if tab == 'home' %}
  {% if live %}{% set h = live[0] %}<section class="hero">
    <a class="thumb" href="/stream/{{ h.id }}" data-streamer="{{ h.streamer_id }}" style="--h:{{ (h.id * 47) % 360 }}{% if h.cover %};background:url('/static/{{ h.cover }}') center/cover{% endif %}"><span class="badge">{{ _('В эфире') }}</span><span class="vw">{{ h.viewers }} {{ _('зрителей') }}</span></a>
    <div class="hero-i"><h2>{{ h.title }}</h2><a class="tag" style="align-self:flex-start" href="/category/{{ h.cat_id }}">{{ _(h.category) }}</a>
      <span class="lv"><u></u>{{ h.viewers }} {{ _('зрителей смотрят сейчас') }}</span><div><a class="btn live" href="/stream/{{ h.id }}">{{ _('Смотреть') }}</a></div></div>
  </section>
  {% else %}<div class="panel">{{ st.nickname }} {{ _('сейчас не в сети.') }}{% if past %} {{ _('Посмотри записи прошлых эфиров ниже.') }}{% endif %}</div>{% endif %}
  {% if past %}<h2>{{ _('Недавние трансляции') }}</h2>{{ cards(past, false) }}{% endif %}
  {% if st.bio %}<h2>{{ _('О канале') }}</h2><div class="panel about"><p>{{ st.bio }}</p></div>{% endif %}
{% elif tab == 'videos' %}
  {% if past %}{{ cards(past, false) }}{% else %}<div class="panel">{{ _('Записей прошлых эфиров пока нет.') }}</div>{% endif %}
{% else %}
  <div class="stats s4">
    <div class="panel"><b>{{ st.followers }}</b><span class="muted">{{ _('подписчиков') }}</span></div>
    <div class="panel"><b>{{ st.total_views }}</b><span class="muted">{{ _('просмотров') }}</span></div>
    <div class="panel"><b>{{ st.streams_n }}</b><span class="muted">{{ _('эфиров') }}</span></div>
    <div class="panel"><b style="font-size:18px">{{ st.first_stream|dt if st.first_stream else '-' }}</b><span class="muted">{{ _('первый эфир') }}</span></div>
  </div>
  <div class="cols"><div class="panel about"><h2>{{ _('Описание') }}</h2>
    {% if st.bio %}<p>{{ st.bio }}</p>{% else %}<p class="muted">{{ _('Стример пока ничего не рассказал о себе.') }}{% if me and me.sid == st.id %} <a href="/settings" style="color:var(--accent)">{{ _('Добавить описание') }}</a>{% endif %}</p>{% endif %}</div>
    <aside><div class="panel"><h2>{{ _('Кто больше всех поддержал') }}</h2>
      {% for t in top %}<div class="row"><span>{{ loop.index }}. {{ t.username }}</span><b>{{ t.total|money }} ₸</b></div>
      {% else %}<p class="muted">{{ _('Донатов пока не было.') }}</p>{% endfor %}</div></aside></div>
{% endif %}{% endblock %}
"""

FOLLOWING = r"""{% extends "base.html" %}{% from "cards.html" import cards, av %}
{% block title %}{{ _('Подписки - StreamHub') }}{% endblock %}
{% block body %}<h1>{{ _('Подписки') }}</h1>
{% if live %}<h2>{{ _('Сейчас в эфире') }}</h2>{{ cards(live, true) }}{% endif %}
<h2>{{ _('Все каналы, на которые ты подписан') }}</h2>
<div class="panel">{% for c in chans %}<a class="sch {{ 'on' if c.is_live }}" href="/u/{{ c.nickname }}">{{ av(c.nickname, c.id, c.avatar) }}<span><b>{{ c.nickname }}</b><small>{% if c.is_live %}{{ _('Сейчас в эфире') }}{% elif c.last_end %}{{ _('Был в эфире') }} {{ c.last_end|dt }}{% else %}{{ _('Ещё не стримил') }}{% endif %}</small></span></a>
{% else %}<p class="muted" style="margin:0">{{ _('Подписок пока нет. Открой любой канал и нажми «Подписаться», тогда мы сообщим, когда он начнёт эфир.') }}</p>{% endfor %}</div>{% endblock %}
"""

NOTIFS = r"""{% extends "base.html" %}{% block title %}{{ _('Уведомления - StreamHub') }}{% endblock %}
{% block body %}<h1>{{ _('Уведомления') }}</h1>
<div class="panel" style="max-width:720px">
  {% if items %}<form method="post" action="/notifications/read" style="margin-bottom:8px"><button class="btn ghost">{{ _('Отметить все прочитанными') }}</button></form>{% endif %}
  {% for n in items %}<a class="row" href="/n/{{ n.id }}" style="align-items:center"><span>{% if not n.is_read %}<u style="display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--accent);margin-right:8px"></u>{% endif %}{{ notif_text(n.text) }}</span><span class="muted">{{ n.age|ago }}</span></a>
  {% else %}<p class="muted" style="margin:0">{{ _('Здесь появятся сообщения о начале эфиров на твоих подписках, новых подписчиках и донатах.') }}</p>{% endfor %}
</div>{% endblock %}
"""

ERROR = r"""{% extends "base.html" %}{% block title %}{{ title }} - StreamHub{% endblock %}
{% block body %}<div class="ec"><div class="n">{{ code }}</div><h1 style="margin-top:12px">{{ title }}</h1><p class="muted">{{ text }}</p>
<form class="search" action="/search" style="margin:18px auto;max-width:420px"><input name="q" placeholder="{{ _('Поиск каналов и категорий') }}" autocomplete="off"><button aria-label="{{ _('Найти') }}">&#128269;</button></form>
<a class="btn" href="/">{{ _('На главную') }}</a> <a class="btn ghost" href="/browse">{{ _('Обзор') }}</a></div>{% endblock %}
"""

POPOUT = r"""{% extends "base.html" %}{% block title %}{{ _('Чат:') }} {{ s.nickname }}{% endblock %}
{% block bodyclass %}popout{% endblock %}
{% block body %}{% include "chatbox.html" %}{% endblock %}
"""

OVERLAY = r"""<!doctype html><html lang="{{ lang }}"><head><meta charset="utf-8"><script>window.TRJS={{ js_tr()|tojson }};function L(s){return TRJS[s]||s}</script><title>{{ _('Алерты StreamHub') }}</title>
<style>
html,body{margin:0;height:100%;background:transparent;overflow:hidden;font-family:Inter,Arial,sans-serif}
#stage{position:absolute;left:0;right:0;top:24px;display:flex;justify-content:center}
.al{min-width:300px;max-width:90vw;text-align:center;color:#fff;background:linear-gradient(135deg,#9147ff,#ff3d6e);border-radius:14px;padding:16px 26px;font-weight:800;font-size:28px;text-shadow:0 2px 8px #0008;box-shadow:0 10px 30px #0008;animation:in .45s,out .5s 7s forwards}
.al.f{background:linear-gradient(135deg,#00b894,#0984e3)}
.al small{display:block;font-weight:600;font-size:20px;margin-top:6px;word-break:break-word}
@keyframes in{from{opacity:0;transform:translateY(-30px) scale(.9)}}
@keyframes out{to{opacity:0;transform:translateY(-20px)}}
</style></head><body><div id="stage"></div>
<script>
const sid = {{ sid }}, key = {{ key|tojson }};
const stage = document.getElementById('stage'), queue = [];
let busy = false, d = null, f = null;
function pump() {
  if (busy || !queue.length) return;
  busy = true;
  const a = queue.shift(), el = document.createElement('div');
  el.className = 'al' + (a.k === 'f' ? ' f' : '');
  el.textContent = a.k === 'f' ? a.u + L(' теперь подписчик!') : a.u + L(' задонатил ') + a.a + ' ₸';
  if (a.x) { const s = document.createElement('small'); s.textContent = a.x; el.append(s); }
  stage.append(el);
  setTimeout(() => { el.remove(); busy = false; pump(); }, 7600);
}
async function tick() {
  try {
    const qs = d === null ? '' : '&d=' + d + '&f=' + encodeURIComponent(f);
    const r = await fetch('/api/overlay/' + sid + '?key=' + encodeURIComponent(key) + qs, {cache: 'no-store'});
    const j = await r.json();
    d = j.d; f = j.f; j.alerts.forEach(a => queue.push(a)); pump();
  } catch (e) {}
}
tick(); setInterval(tick, 2500);
</script></body></html>
"""

CHATBOX = r"""<div class="panel chatcol" id="chatcol">
  <div class="chath"><span>{{ _('Чат трансляции') }}</span>
    <span class="chbtns"><button type="button" id="cfg" title="{{ _('Настройки чата') }}" aria-label="{{ _('Настройки чата') }}">&#9881;</button>{% if not popout %}<a href="/stream/{{ s.id }}/popout" target="_blank" rel="noopener" title="{{ _('Открыть чат в отдельном окне') }}" aria-label="{{ _('Открыть чат в отдельном окне') }}">&#8599;</a>{% endif %}</span></div>
  <div class="cfgp" id="cfgp" hidden>
    <label><input type="checkbox" id="optTs" checked> {{ _('Показывать время сообщений') }}</label>
    <label>{{ _('Размер текста') }} <span><button type="button" class="chip" data-fs="13">A-</button> <button type="button" class="chip" data-fs="14">A</button> <button type="button" class="chip" data-fs="17">A+</button></span></label>
  </div>
  <div class="cmode" id="cmode" hidden></div>
  <div id="pollbox"></div>
  <div id="chat"></div>
  <button type="button" class="more" id="more" hidden>{{ _('Новые сообщения') }} &#8595;</button>
  <div class="cerr" id="cerr" hidden></div>
  {% if live and me %}
  <div class="emop" id="emop" hidden></div>
  <form class="sendrow" id="send" autocomplete="off">
    <div class="inp"><input name="text" id="ctext" maxlength="300" placeholder="{{ _('Отправить сообщение') }}" autocomplete="off"><button type="button" id="emobtn" aria-label="{{ _('Смайлы') }}">&#128578;</button></div>
    <button class="btn">{{ _('Чат') }}</button></form>
  {% elif live %}<div class="sendrow"><span class="muted">{{ _('Чтобы писать в чат,') }} <a href="/login" style="color:var(--accent)">{{ _('войди в аккаунт') }}</a>.</span></div>
  {% else %}<div class="sendrow"><span class="muted">{{ _('Эфир завершён, это запись чата.') }}</span></div>{% endif %}
</div>
<script>
(function () {
const sid = {{ s.id }}, LIVE = {{ 'true' if live else 'false' }}, ME = {{ (me.name if me else none)|tojson }};
const box = document.getElementById('chat'), more = document.getElementById('more'), cerr = document.getElementById('cerr');
const cmode = document.getElementById('cmode'), pollbox = document.getElementById('pollbox');
const form = document.getElementById('send'), ctext = document.getElementById('ctext');
const EMO = {pog: '😮', kekw: '🤣', lul: '😂', kappa: '🙄', gg: '🤝', fire: '🔥', heart: '💜', gl: '🍀', hype: '🎉', cry: '😭', love: '😍', cool: '😎', think: '🤔', clap: '👏', wave: '👋', rip: '💀', win: '🏆', ez: '😏', ok: '👌', sad: '😢', angry: '😡', wow: '🤯', gift: '🎁', eyes: '👀'};
const BI = {b: 'S', m: 'M', d: '$'}, BN = {b: L('Стример'), m: L('Модератор'), d: L('Поддержал этот эфир')};
let lastM = null, lastD = 0, role = {{ role|tojson }}, pend = 0, busy = false, prefs = {}, pollSig = '', pollEnd = 0, ended = !LIVE;
try { prefs = JSON.parse(localStorage.getItem('chatprefs') || '{}'); } catch (e) {}
function savePrefs() { try { localStorage.setItem('chatprefs', JSON.stringify(prefs)); } catch (e) {} }
function applyPrefs() {
  box.classList.toggle('nots', prefs.ts === false);
  box.style.fontSize = (prefs.fs || 14) + 'px';
  document.getElementById('optTs').checked = prefs.ts !== false;
}
function colorOf(name) { let h = 0; for (const c of name) h = (h * 31 + c.charCodeAt(0)) % 360; return 'hsl(' + h + ',85%,68%)'; }
function rich(text) {
  const frag = document.createDocumentFragment();
  const re = /(https?:\/\/[^\s<]+)|(:[a-z0-9_]{2,20}:)|(@[\w\u0400-\u04FF-]{2,50})/gi;
  let i = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > i) frag.append(text.slice(i, m.index));
    const t = m[0], code = t.slice(1, -1).toLowerCase();
    if (m[1]) {
      const a = document.createElement('a'); a.textContent = t;
      try { const u = new URL(t); if (u.protocol === 'http:' || u.protocol === 'https:') { a.href = u.href; a.target = '_blank'; a.rel = 'noopener noreferrer nofollow'; } } catch (e) {}
      frag.append(a);
    } else if (m[2] && EMO[code]) {
      const s = document.createElement('span'); s.className = 'emo'; s.title = t; s.textContent = EMO[code]; frag.append(s);
    } else if (m[3]) {
      const s = document.createElement('span'); s.className = 'at'; s.textContent = t; frag.append(s);
    } else { frag.append(t); }
    i = m.index + t.length;
  }
  if (i < text.length) frag.append(text.slice(i));
  return frag;
}
function line(it) {
  const d = document.createElement('div');
  d.className = 'msg' + (it.k === 'd' ? ' don' : '');
  const txt = it.x || '';
  if (it.k === 'm') {
    d.dataset.id = it.id;
    if (it.b.indexOf('b') < 0) {
      const mt = document.createElement('span'); mt.className = 'mt';
      [['⏱', 'timeout', L('Таймаут на 10 минут')], ['⛔', 'ban', L('Заблокировать')], ['🗑', 'del', L('Удалить сообщение')]].forEach(x => {
        const b = document.createElement('button'); b.type = 'button'; b.dataset.a = x[1]; b.title = x[2]; b.textContent = x[0]; mt.append(b);
      });
      d.append(mt);
    }
  }
  const tm = document.createElement('span'); tm.className = 'tm'; tm.textContent = it.t + ' '; d.append(tm);
  if (it.k === 'm') it.b.forEach(c => { const g = document.createElement('span'); g.className = 'bdg ' + c; g.title = BN[c]; g.textContent = BI[c]; d.append(g); });
  const n = document.createElement('b'); n.className = 'un'; n.textContent = it.u; n.style.color = colorOf(it.u); d.append(n);
  const body = document.createElement('span'); body.className = 'body';
  if (it.k === 'd') { body.append(L(': донат ') + it.a + ' ₸' + (txt ? '. ' : '')); body.append(rich(txt)); }
  else if (/^\/me /i.test(txt)) { d.classList.add('act'); body.style.color = colorOf(it.u); body.append(' '); body.append(rich(txt.slice(4))); }
  else { body.append(': '); body.append(rich(txt)); }
  d.append(body);
  if (ME && it.k === 'm' && it.u !== ME && txt.toLowerCase().indexOf('@' + ME.toLowerCase()) >= 0) d.classList.add('mention');
  return d;
}
function sysLine(t) {
  const d = document.createElement('div'); d.className = 'msg sys'; d.textContent = t; box.append(d); box.scrollTop = box.scrollHeight;
}
function showErr(t) {
  cerr.textContent = t; cerr.hidden = false; clearTimeout(showErr.t); showErr.t = setTimeout(() => { cerr.hidden = true; }, 4500);
}
function add(items, first) {
  if (!items.length) return;
  const empty = document.getElementById('empty'); if (empty) empty.remove();
  const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 40;
  items.forEach(it => box.append(line(it)));
  while (box.children.length > 300) box.firstChild.remove();
  if (atEnd || first) { box.scrollTop = box.scrollHeight; more.hidden = true; pend = 0; }
  else { pend += items.length; more.textContent = L('Новые сообщения (') + pend + ') ↓'; more.hidden = false; }
}
function plural(n, f) { const a = n % 100, b = n % 10; return n + ' ' + (a > 10 && a < 15 ? f[2] : b === 1 ? f[0] : b > 1 && b < 5 ? f[1] : f[2]); }
function fmt(s) { return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0'); }
function tickPoll() {
  const t = document.getElementById('ptime'); if (!t) return;
  const left = Math.max(0, Math.round((pollEnd - Date.now()) / 1000));
  t.textContent = left > 0 ? L('осталось ') + fmt(left) : L('завершён');
}
setInterval(tickPoll, 1000);
async function voteFor(pid, oid) {
  try {
    const r = await fetch('/poll/' + pid + '/vote', {method: 'POST', body: new URLSearchParams({option: oid})});
    const d = await r.json(); if (!d.ok) showErr(d.error || L('Не удалось проголосовать'));
  } catch (e) { showErr(L('Нет связи с сервером')); }
  poll();
}
function renderPoll(p) {
  if (!p) { pollbox.innerHTML = ''; pollSig = ''; pollEnd = 0; return; }
  pollEnd = Date.now() + p.left * 1000;
  const sig = JSON.stringify([p.id, p.active, p.voted, p.opts.map(o => o.n), ME]);
  if (sig === pollSig) return;
  pollSig = sig;
  const tot = p.opts.reduce((a, o) => a + o.n, 0);
  pollbox.innerHTML = '';
  const w = document.createElement('div'); w.className = 'poll';
  const h = document.createElement('div'); h.className = 'pq';
  const qn = document.createElement('span'); qn.textContent = p.q;
  const tl = document.createElement('small'); tl.id = 'ptime'; tl.className = 'muted';
  h.append(qn, tl); w.append(h);
  p.opts.forEach(o => {
    const can = p.active && ME && !p.voted;
    const el = document.createElement(can ? 'button' : 'div');
    el.className = 'po' + (p.voted === o.id ? ' me' : '');
    if (can) { el.type = 'button'; el.textContent = o.t; el.onclick = () => voteFor(p.id, o.id); }
    else {
      const pct = tot ? Math.round(o.n * 100 / tot) : 0;
      const bar = document.createElement('i'); bar.style.width = pct + '%';
      const tx = document.createElement('span'); tx.textContent = o.t;
      const em = document.createElement('em'); em.textContent = pct + '% (' + o.n + ')';
      el.append(bar, tx, em);
    }
    w.append(el);
  });
  const foot = document.createElement('small'); foot.className = 'muted';
  foot.textContent = plural(tot, [L('голос'), L('голоса'), L('голосов')]) + (p.active && !ME ? L(', войди, чтобы проголосовать') : '');
  w.append(foot); pollbox.append(w); tickPoll();
}
function handle(d) {
  const first = lastM === null;
  lastM = d.mm; lastD = d.dm; role = d.role;
  box.classList.toggle('modmode', role === 'streamer' || role === 'mod');
  const modes = [];
  if (d.slow) modes.push(L('Медленный режим: ') + d.slow + L(' с'));
  if (d.fo !== null && d.fo !== undefined) modes.push(d.fo ? L('Только для подписчиков (от ') + d.fo + L(' мин)') : L('Только для подписчиков'));
  cmode.hidden = !modes.length; cmode.textContent = modes.join(' · ');
  const vn = document.getElementById('vn'); if (vn && d.live) vn.textContent = d.viewers;
  (d.dels || []).forEach(id => { const el = box.querySelector('[data-id="' + id + '"]'); if (el) el.remove(); });
  const items = d.msgs.map(m => Object.assign({k: 'm'}, m)).concat(d.dons.map(x => Object.assign({k: 'd'}, x))).sort((a, b) => a.ts - b.ts);
  add(items, first);
  if (first && !items.length) {
    const p = document.createElement('p'); p.id = 'empty'; p.className = 'muted';
    p.textContent = LIVE ? L('Пока тихо, напиши первым.') : L('В этом эфире чат был пустой.'); box.append(p);
  }
  if (!first && window.onDonation) d.dons.forEach(x => window.onDonation(x));
  renderPoll(d.poll);
  if (LIVE && !d.live && !ended) { ended = true; sysLine(L('Эфир завершён.')); if (form) form.hidden = true; }
}
async function poll() {
  if (busy) return;
  busy = true;
  try {
    const r = await fetch('/api/chat/' + sid + (lastM === null ? '' : '?m=' + lastM + '&d=' + lastD), {cache: 'no-store'});
    if (r.ok) handle(await r.json());
  } catch (e) {}
  busy = false;
}
function loop() { if (!ended) setTimeout(() => poll().then(loop), document.hidden ? 8000 : 2000); }
async function sendText(text) {
  let d = {};
  try {
    const r = await fetch('/stream/' + sid + '/chat', {method: 'POST', body: new URLSearchParams({text: text})});
    d = await r.json();
  } catch (e) { d = {ok: false, error: L('Нет связи с сервером')}; }
  if (d.sys) sysLine(d.sys);
  if (!d.ok && d.error) showErr(d.error);
  poll();
  return !!d.ok;
}
box.addEventListener('click', e => {
  const b = e.target.closest('.mt button');
  if (b) {
    const m = b.closest('.msg'), u = m.querySelector('.un').textContent;
    if (b.dataset.a === 'del') sendText('/delete ' + m.dataset.id);
    else if (b.dataset.a === 'timeout') sendText('/timeout ' + u + ' 600');
    else if (b.dataset.a === 'ban' && confirm(L('Заблокировать ') + u + L(' в чате?'))) sendText('/ban ' + u);
    return;
  }
  const n = e.target.closest('.un');
  if (n && ctext) { ctext.value = '@' + n.textContent + ' '; ctext.focus(); }
});
box.addEventListener('scroll', () => { if (box.scrollTop + box.clientHeight >= box.scrollHeight - 40) { more.hidden = true; pend = 0; } });
more.onclick = () => { box.scrollTop = box.scrollHeight; };
if (form) form.onsubmit = async e => {
  e.preventDefault();
  const t = ctext.value.trim(); if (!t) return;
  ctext.value = '';
  const ok = await sendText(t);
  if (!ok && t.charAt(0) !== '/') ctext.value = t;
  box.scrollTop = box.scrollHeight;
};
const emop = document.getElementById('emop'), emobtn = document.getElementById('emobtn');
if (emop) {
  Object.keys(EMO).forEach(k => {
    const b = document.createElement('button'); b.type = 'button'; b.title = ':' + k + ':'; b.textContent = EMO[k];
    b.onclick = () => { ctext.value += ':' + k + ': '; ctext.focus(); }; emop.append(b);
  });
  emobtn.onclick = e => { e.stopPropagation(); emop.hidden = !emop.hidden; };
  document.addEventListener('click', e => { if (!emop.hidden && !emop.contains(e.target)) emop.hidden = true; });
}
const cfgp = document.getElementById('cfgp');
document.getElementById('cfg').onclick = () => { cfgp.hidden = !cfgp.hidden; };
document.getElementById('optTs').onchange = e => { prefs.ts = e.target.checked; savePrefs(); applyPrefs(); };
cfgp.querySelectorAll('[data-fs]').forEach(b => { b.onclick = () => { prefs.fs = +b.dataset.fs; savePrefs(); applyPrefs(); }; });
applyPrefs();
poll().then(() => { if (LIVE) loop(); });
})();
</script>
"""

app.jinja_env.loader = DictLoader({
    "base.html": BASE, "cards.html": CARDS, "home.html": HOME, "stream.html": STREAM,
    "profile.html": PROFILE, "studio.html": STUDIO, "stats.html": STATS, "best.html": BEST, "privacy.html": PRIVACY, "reports.html": REPORTS,
    "feedback.html": FEEDBACK, "admin.html": ADMIN, "settings.html": SETTINGS, "list.html": LIST, "channel.html": CHANNEL,
    "auth.html": AUTH, "following.html": FOLLOWING, "notifications.html": NOTIFS, "error.html": ERROR,
    "popout.html": POPOUT, "overlay.html": OVERLAY, "chatbox.html": CHATBOX,
})

# строки, которые переводятся в JavaScript: всё, что стоит внутри L('...') в шаблонах
JS_KEYS = sorted({k.replace("\\'", "'") for k in re.findall(r"L\('((?:[^'\\]|\\.)*)'\)",
                                                            "".join(app.jinja_env.loader.mapping.values()))})


def js_tr():
    d = TR.get(cur_lang(), {})
    return {k: d[k] for k in JS_KEYS if k in d}


app.jinja_env.globals["js_tr"] = js_tr

if __name__ == "__main__":
    setup()
    app.run(host="0.0.0.0", debug=True)