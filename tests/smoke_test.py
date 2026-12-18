"""Смоук-тесты StreamHub: страницы открываются без ошибок, защита и новые функции работают.

Нужна ТЕСТОВАЯ база PostgreSQL (не рабочая: тест создаёт аккаунт smoke_… и в конце удаляет его
от имени владельца таблиц). Пример для PowerShell, из папки проекта:

    $env:DB_NAME = "streaming_platform_pr6"
    $env:DB_USER = "streamhub_app";  $env:DB_PASSWORD = "<пароль роли>"
    $env:DB_ADMIN_USER = "postgres"; $env:DB_ADMIN_PASSWORD = "<пароль postgres>"
    python -m unittest tests.smoke_test -v
"""
import io
import json
import os
import re
import sys
import unittest
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

if os.environ.get("DB_NAME", "streaming_platform") == "streaming_platform" and not os.environ.get("SMOKE_ANY_DB"):
    raise SystemExit("Тесты пишут в базу: укажи тестовую базу в DB_NAME (рабочая streaming_platform запрещена).")

import psycopg2  # noqa: E402

import app as A  # noqa: E402

# строки app.py, на которые ссылается шпаргалка к защите ПР11–ПР12: при правках они не должны сдвинуться
ANCHORS = {28: "DB = dict(", 325: "NICK_RE =", 328: "CONSTRAINTS = (", 339: "NOT_NULL =", 341: "FK_CATEGORY =",
           354: "APP_GRANTS =", 369: "def add_constraints", 400: "def setup", 596: "DB_RULES =",
           610: "def integrity_error", 899: "WITH v AS (INSERT"}
PNG_1PX = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
           b"\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\xa9\xa5\x8d\x1e\x00\x00\x00\x00IEND\xaeB`\x82")


def source():
    with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
        return f.read()


def admin_conn():
    return psycopg2.connect(**dict(A.DB, user=os.environ["DB_ADMIN_USER"], password=os.environ.get("DB_ADMIN_PASSWORD", "")))


class Smoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("DB_ADMIN_USER"):
            A.setup()
        A.app.config["TESTING"] = True
        cls.nick = "smoke_" + uuid.uuid4().hex[:8]
        cls.pw = uuid.uuid4().hex[:12]
        s = A.q("SELECT s.id, st.nickname, c.id AS cat FROM streams s JOIN streamers st ON st.id = s.streamer_id "
                "JOIN categories c ON c.id = s.category_id ORDER BY s.id DESC LIMIT 1", one=True)
        cls.stream, cls.streamer, cls.cat = (s["id"], s["nickname"], s["cat"]) if s else (None, None, None)

    @classmethod
    def tearDownClass(cls):
        if not os.environ.get("DB_ADMIN_USER"):
            return
        with admin_conn() as c, c.cursor() as cur:  # тестовый аккаунт убираем (у роли сайта нет права DELETE)
            cur.execute("DELETE FROM viewers WHERE username = %s", (cls.nick,))
            cur.execute("DELETE FROM streamers WHERE nickname = %s", (cls.nick,))

    def client(self):
        return A.app.test_client()

    def ok(self, c, url, code=200):
        r = c.get(url)
        self.assertEqual(r.status_code, code, url)
        self.assertNotIn(b"Traceback", r.data, url)
        return r

    def register(self, c):
        r = c.post("/register", data=dict(name=self.nick, password=self.pw, password2=self.pw))
        if r.status_code == 302 and "/register" in r.headers["Location"]:  # аккаунт уже создан другим тестом
            r = c.post("/login", data=dict(name=self.nick, password=self.pw))
        self.assertEqual(r.status_code, 302)
        with c.session_transaction() as s:
            self.assertEqual(s["user"]["name"], self.nick)

    # ---------- код ----------

    def test_anchor_lines(self):
        lines = source().split("\n")
        for n, text in ANCHORS.items():
            self.assertIn(text, lines[n - 1], f"строка {n} сдвинулась: на неё ссылается шпаргалка")

    def test_translations_complete(self):
        src = source()
        keys = {m.group(2).replace("\\'", "'") for m in re.finditer(
            r"""(?<![A-Za-z0-9_.])(?:_|T|L)\(\s*(['"])((?:(?!\1)[^\\]|\\.)*)\1""", src)}
        keys = {k for k in keys if re.search(r"[А-Яа-яЁё]", k)}
        miss = sorted(k for k in keys if k not in A.TR["en"] or k not in A.TR["kk"])
        self.assertEqual(miss, [], "нет перевода EN/KZ")

    def test_local_time_tag(self):
        from datetime import datetime
        with A.app.test_request_context("/"):
            html = str(A.lt(datetime(2026, 12, 19, 12, 30), "dt"))
        self.assertRegex(html, r'<time class="lt" datetime="2026-12-\d\dT\d\d:30:00Z" data-f="dt">')

    # ---------- страницы ----------

    def test_public_pages(self):
        c = self.client()
        urls = ["/", "/browse", "/browse?sort=name", "/search", "/search?q=a", "/search?q=%25_", "/privacy", "/login",
                "/register", "/feedback", "/robots.txt", "/sitemap.xml", "/manifest.webmanifest", "/favicon.ico",
                "/icon.svg", "/healthz", "/api/suggest?q=a", "/api/suggest?q=", "/api/notif"]
        if self.stream:
            urls += [f"/stream/{self.stream}", f"/stream/{self.stream}/popout", f"/api/chat/{self.stream}",
                     f"/api/state/{self.stream}", f"/u/{self.streamer}", f"/u/{self.streamer}/videos",
                     f"/u/{self.streamer}/about", f"/category/{self.cat}", f"/category/{self.cat}?sort=new"]
        for u in urls:
            self.ok(c, u)
        for lang in ("en", "kk", "ru"):
            c.get(f"/lang/{lang}?next=/")
            self.ok(c, "/")
        self.ok(c, "/u/no_such_channel_zz", 404)
        self.ok(c, "/stream/999999999", 404)

    def test_suggest_json(self):
        d = self.client().get("/api/suggest?q=" + (self.streamer or "a")[:3]).get_json()
        self.assertIn("ch", d)
        self.assertIn("cat", d)
        if self.streamer:
            self.assertTrue(any(x["n"] == self.streamer for x in d["ch"]))

    def test_security_headers(self):
        r = self.client().get("/")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r.headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertIn("Referrer-Policy", r.headers)

    def test_csrf_other_site_blocked(self):
        c = self.client()
        r = c.post("/follow/1", headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        r = c.post("/follow/1", headers={"Origin": "http://localhost"})  # свой сайт: гостя отправят на вход
        self.assertEqual(r.status_code, 302)
        if self.stream:
            r = c.post(f"/stream/{self.stream}/chat", data={"text": "x"}, headers={"Referer": "https://evil.example/x"})
            self.assertEqual(r.status_code, 403)
            self.assertFalse(r.get_json()["ok"])

    def test_login_returns_to_page(self):
        c = self.client()
        r = c.get("/studio")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login?next=/studio", r.headers["Location"])
        r = c.post("/login", data=dict(name="nobody_zz", password="x", next="//evil.example/"))
        self.assertNotIn("evil", r.headers["Location"])

    def test_login_rate_limit(self):
        c, name = self.client(), "brute_" + uuid.uuid4().hex[:6]
        for _ in range(A.FAIL_MAX):
            c.post("/login", data=dict(name=name, password="wrong"))
        r = c.post("/login", data=dict(name=name, password="wrong"), follow_redirects=True)
        self.assertIn("Слишком много неудачных попыток".encode(), r.data)

    # ---------- аккаунт ----------

    def test_account_pages_and_export(self):
        c = self.client()
        self.register(c)
        for u in ("/studio", "/studio/stats", "/studio/best", "/settings", "/me", "/following", "/notifications",
                  "/reports", f"/u/{self.nick}"):
            self.ok(c, u)
        self.assertIn(b'id="skey" type="password"', self.ok(c, "/studio").data)  # ключ потока скрыт
        r = c.get("/privacy/export")
        self.assertEqual(r.status_code, 200)
        d = json.loads(r.data)
        self.assertEqual(d["account"][0]["username"], self.nick)
        self.assertNotIn("password_hash", r.get_data(as_text=True))
        self.assertIn("attachment", r.headers["Content-Disposition"])

    def test_upload_checks_content(self):
        c = self.client()
        self.register(c)
        r = c.post("/settings/image/avatar", data={"file": (io.BytesIO(b"<script>alert(1)</script>"), "x.png")},
                   content_type="multipart/form-data", follow_redirects=True)
        self.assertIn("Нужна картинка".encode(), r.data)
        r = c.post("/settings/image/avatar", data={"file": (io.BytesIO(PNG_1PX), "photo.jpg")},
                   content_type="multipart/form-data", follow_redirects=True)
        self.assertIn("Аватарка обновлена".encode(), r.data)
        av = A.q("SELECT avatar FROM streamers WHERE nickname = %s", (self.nick,), one=True)["avatar"]
        self.assertTrue(av.endswith(".png"), av)  # расширение по содержимому, а не по имени файла
        c.post("/settings/image/avatar", data={"action": "reset"})  # и файл удаляется

    def test_password_change_logs_out_other_devices(self):
        a, b = self.client(), self.client()
        self.register(a)
        b.post("/login", data=dict(name=self.nick, password=self.pw))
        self.ok(b, "/settings")
        new = uuid.uuid4().hex[:12]
        a.post("/settings/password", data=dict(old=self.pw, new=new, new2=new))
        type(self).pw = new
        self.assertEqual(a.get("/settings").status_code, 200)  # здесь вход остался
        self.assertEqual(b.get("/settings").status_code, 302)  # на другом устройстве закрылся
        a.post("/settings/sessions")
        self.assertEqual(a.get("/settings").status_code, 200)


if __name__ == "__main__":
    unittest.main()
