"""登录认证单元测试与 HTTP 集成测试（不依赖真实 LLM 或外部服务）。"""

import http.client
import http.cookiejar
import json
import os
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.auth import (  # noqa: E402
    AuthConfig,
    AuthConfigError,
    AuthManager,
    SESSION_COOKIE_NAME,
    hash_password,
    verify_password,
)
from code.models.llm_adapter import load_env_file  # noqa: E402
from code.web import web_interface  # noqa: E402


FAST_N = 1024


def fast_hash(password: str) -> str:
    """测试里用更小的 scrypt 参数，格式与线上一致。"""
    return hash_password(password, n=FAST_N)


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class PasswordHashTests(unittest.TestCase):
    def test_roundtrip_salted_and_no_plaintext(self):
        encoded = hash_password("正确的密码-123")
        self.assertTrue(encoded.startswith("scrypt$32768$8$1$"))
        self.assertNotIn("正确的密码-123", encoded)
        self.assertTrue(verify_password("正确的密码-123", encoded))
        self.assertFalse(verify_password("错误密码", encoded))
        self.assertFalse(verify_password("", encoded))

        other = hash_password("正确的密码-123")
        self.assertNotEqual(encoded, other, "相同密码每次也应该使用不同的随机盐")
        self.assertTrue(verify_password("正确的密码-123", other))

    def test_empty_password_rejected(self):
        with self.assertRaises(ValueError):
            hash_password("")

    def test_malformed_hash_does_not_crash(self):
        for bad in ("", "plain-password", "scrypt$1$2$3", "bcrypt$abc$def$ghi$jkl$mno"):
            self.assertFalse(verify_password("anything", bad))
        with self.assertRaises(ValueError):
            AuthConfig("admin", "not-a-valid-hash")

    def test_password_can_contain_unicode_and_spaces(self):
        password = "  中文 空格 & 'quotes'  "
        encoded = fast_hash(password)
        self.assertTrue(verify_password(password, encoded))
        self.assertFalse(verify_password(password.strip(), encoded))


class AuthManagerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.config = AuthConfig("alice", fast_hash("s3cret"))

    def make_manager(self, **kwargs):
        defaults = {
            "session_ttl": 60,
            "max_attempts": 3,
            "attempt_window": 50,
            "lockout_seconds": 10,
            "clock": self.clock,
        }
        defaults.update(kwargs)
        return AuthManager(self.config, **defaults)

    def test_session_issue_lookup_and_expiry(self):
        manager = self.make_manager()
        result = manager.login("alice", "s3cret", "1.2.3.4")
        self.assertTrue(result.success)
        self.assertTrue(result.token)
        self.assertEqual(manager.authenticated_username(result.token), "alice")
        self.assertEqual(
            manager.session_payload(result.token),
            {"auth_enabled": True, "authenticated": True, "username": "alice"},
        )
        self.assertNotIn(result.token, manager._sessions)

        self.clock.now += 59.9
        self.assertEqual(manager.authenticated_username(result.token), "alice")
        self.clock.now += 0.2
        self.assertIsNone(manager.authenticated_username(result.token))
        self.assertTrue(manager.session_payload(result.token)["auth_enabled"])
        self.assertFalse(manager.session_payload(result.token)["authenticated"])

    def test_wrong_credentials_and_token_tampering(self):
        manager = self.make_manager()
        self.assertFalse(manager.login("alice", "wrong", "ip").success)
        self.assertFalse(manager.login("bob", "s3cret", "ip").success)
        result = manager.login("alice", "s3cret", "ip")
        self.assertTrue(result.success)
        self.assertIsNone(manager.authenticated_username(result.token + "x"))
        self.assertIsNone(manager.authenticated_username(None))
        self.assertIsNone(manager.authenticated_username(""))

    def test_revoke_session(self):
        manager = self.make_manager()
        result = manager.login("alice", "s3cret", "ip")
        manager.revoke_session(result.token)
        self.assertIsNone(manager.authenticated_username(result.token))
        # 注销不存在或已经注销的令牌应保持幂等
        manager.revoke_session(result.token)
        manager.revoke_session(None)

    def test_instances_use_distinct_cookie_names_and_keep_their_sessions(self):
        first = self.make_manager()
        second = self.make_manager()
        self.assertTrue(first.cookie_name.startswith(SESSION_COOKIE_NAME + "_"))
        self.assertNotEqual(first.cookie_name, second.cookie_name)

        # 同一实例多次登录：后一次不会作废前一次的令牌。
        session_a = first.login("alice", "s3cret", "ip-a")
        session_b = first.login("alice", "s3cret", "ip-b")
        self.assertTrue(session_a.success and session_b.success)
        self.assertEqual(first.authenticated_username(session_a.token), "alice")
        self.assertEqual(first.authenticated_username(session_b.token), "alice")

        # 另一个实例的会话是独立的：它不认识第一个实例的令牌，
        # 自己的登录/注销也不会影响第一个实例。
        self.assertIsNone(second.authenticated_username(session_a.token))
        other = second.login("alice", "s3cret", "ip-c")
        self.assertEqual(second.authenticated_username(other.token), "alice")
        first.revoke_session(session_a.token)
        self.assertEqual(first.authenticated_username(session_b.token), "alice")
        self.assertEqual(second.authenticated_username(other.token), "alice")

    def test_failed_attempts_are_rate_limited_and_reset_after_success(self):
        manager = self.make_manager(max_attempts=3, lockout_seconds=10)
        self.assertFalse(manager.login("alice", "no1", "ip").retry_after)
        self.assertFalse(manager.login("alice", "no2", "ip").retry_after)
        self.assertFalse(manager.login("alice", "no3", "ip").success)
        blocked = manager.login("alice", "s3cret", "ip")
        self.assertFalse(blocked.success)
        self.assertGreater(blocked.retry_after, 0)

        # 另一个客户端不受影响
        self.assertTrue(manager.login("alice", "s3cret", "other-ip").success)
        self.clock.now += 11
        self.assertTrue(manager.login("alice", "s3cret", "ip").success)

    def test_old_failures_expire_and_success_clears_them(self):
        manager = self.make_manager(max_attempts=3, attempt_window=50, lockout_seconds=10)
        self.assertFalse(manager.login("alice", "no1", "ip").success)
        self.assertFalse(manager.login("alice", "no2", "ip").success)
        self.assertTrue(manager.login("alice", "s3cret", "ip").success)
        self.assertFalse(manager.login("alice", "no3", "ip").success)
        self.assertTrue(manager.login("alice", "s3cret", "ip").success)
        # 窗口内跨过期时间重新累计
        self.clock.now += 60
        self.assertFalse(manager.login("alice", "no1", "ip2").success)
        self.clock.now += 60
        self.assertTrue(manager.login("alice", "s3cret", "ip2").success)

    def test_from_env_hash_only_defaults_username_to_admin(self):
        env = {"AIFRIEND_PASSWORD_HASH": self.config.password_hash}
        manager = AuthManager.from_env(env)
        self.assertTrue(manager.enabled)
        self.assertEqual(manager.username, "admin")
        self.assertTrue(manager.login("admin", "s3cret", "ip").success)

    def test_from_env_plain_env_password_is_only_hashed_in_memory(self):
        raw = "明文仅存在于环境变量或内存的密码"
        env = {"AIFRIEND_USERNAME": "bob", "AIFRIEND_PASSWORD": raw}
        manager = AuthManager.from_env(env)
        self.assertTrue(manager.enabled)
        self.assertEqual(manager.username, "bob")
        self.assertNotIn(raw, manager.config.password_hash)
        self.assertTrue(manager.config.password_hash.startswith("scrypt$"))
        self.assertTrue(manager.login("bob", raw, "ip").success)

    def test_from_env_hash_takes_precedence_over_plain(self):
        env = {
            "AIFRIEND_USERNAME": "alice",
            "AIFRIEND_PASSWORD_HASH": self.config.password_hash,
            "AIFRIEND_PASSWORD": "another-plain-password",
        }
        manager = AuthManager.from_env(env)
        self.assertFalse(manager.login("alice", "another-plain-password", "ip").success)
        self.assertTrue(manager.login("alice", "s3cret", "ip").success)

    def test_from_env_disabled_or_misconfigured(self):
        manager = AuthManager.from_env({})
        self.assertFalse(manager.enabled)
        self.assertEqual(
            manager.session_payload(None),
            {"auth_enabled": False, "authenticated": True, "username": None},
        )

        with self.assertRaises(AuthConfigError):
            AuthManager.from_env({"AIFRIEND_USERNAME": "alice"})
        with self.assertRaises(AuthConfigError):
            AuthManager.from_env({"AIFRIEND_PASSWORD_HASH": "not-a-hash"})
        with self.assertRaises(AuthConfigError):
            AuthManager.from_env({"AIFRIEND_USERNAME": "alice", "AIFRIEND_PASSWORD_HASH": "bad"})

    def test_from_env_secure_cookie_flag(self):
        manager = AuthManager.from_env({
            "AIFRIEND_PASSWORD_HASH": self.config.password_hash,
            "AIFRIEND_COOKIE_SECURE": "1",
        })
        self.assertTrue(manager.force_secure_cookie)
        manager = AuthManager.from_env({"AIFRIEND_PASSWORD_HASH": self.config.password_hash})
        self.assertFalse(manager.force_secure_cookie)

    def test_dotenv_loader_does_not_reintroduce_auth_secrets(self):
        env_text = "\n".join([
            "AIFRIEND_USERNAME=alice",
            f"AIFRIEND_PASSWORD_HASH={fast_hash('s3cret')}",
            "AIFRIEND_PASSWORD=plain-text",
            "AIFRIEND_MODEL=from-dotenv",
        ])
        with patch("code.models.llm_adapter.Path.read_text", return_value=env_text):
            with patch.dict(os.environ, {}, clear=True):
                load_env_file()
                self.assertEqual(os.environ.get("AIFRIEND_MODEL"), "from-dotenv")
                self.assertEqual(os.environ.get("AIFRIEND_USERNAME"), "alice")
                self.assertNotIn("AIFRIEND_PASSWORD_HASH", os.environ)
                self.assertNotIn("AIFRIEND_PASSWORD", os.environ)
            with patch.dict(os.environ, {}, clear=True):
                load_env_file(include_auth=True)
                self.assertTrue(os.environ.get("AIFRIEND_PASSWORD_HASH", "").startswith("scrypt$"))
                self.assertEqual(os.environ.get("AIFRIEND_PASSWORD"), "plain-text")


class AuthHTTPTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.config = AuthConfig("admin", fast_hash("correct horse"))
        self.auth = AuthManager(
            self.config,
            session_ttl=3600,
            max_attempts=3,
            attempt_window=50,
            lockout_seconds=10,
            clock=self.clock,
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web_interface.ChatHTTPRequestHandler)
        self.server.daemon_threads = True
        self.server.auth_manager = self.auth
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, payload=None, cookie=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = dict(headers or {})
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        if cookie:
            hdrs["Cookie"] = cookie
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def login(self, username="admin", password="correct horse", headers=None):
        status, resp_headers, raw = self.request(
            "POST",
            "/api/auth/login",
            {"username": username, "password": password},
            headers=headers,
        )
        cookie = None
        set_cookie = resp_headers.get("Set-Cookie", "")
        if set_cookie:
            cookie = set_cookie.split(";", 1)[0]
        return status, resp_headers, json.loads(raw.decode("utf-8")), cookie

    def test_unauthenticated_pages_redirect_and_apis_are_protected(self):
        status, headers, raw = self.request("GET", "/")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/login?next=%2F")
        self.assertEqual(raw, b"")

        # 旧版 PWA 主屏幕图标（/app/、/pwa/）先跳回主站，再走登录流程。
        for path in ("/app", "/app/", "/app/index.html", "/pwa", "/pwa/"):
            status, resp_headers, _ = self.request("GET", path)
            self.assertEqual(status, 302, path)
            self.assertEqual(resp_headers["Location"], "/", path)

        status, headers, _ = self.request("GET", "/settings?tab=llm")
        self.assertEqual(status, 302)
        parsed = urlsplit(headers["Location"])
        self.assertEqual(parsed.path, "/login")
        self.assertEqual(parse_qs(parsed.query)["next"], ["/settings?tab=llm"])

        for page in (
            "/planner",
            "/knowledge",
        ):
            status, headers, _ = self.request("GET", page)
            self.assertEqual(status, 302, page)
            self.assertTrue(headers["Location"].startswith("/login?next="), page)

        for path in ("/api/friend", "/api/health", "/api/events", "/api/attachments/x", "/api/llm/config"):
            status, headers, raw = self.request("GET", path)
            self.assertEqual(status, 401, path)
            self.assertIn("application/json", headers["Content-Type"])
            data = json.loads(raw.decode("utf-8"))
            self.assertFalse(data["success"])
            self.assertEqual(data["login_url"], "/login")
            self.assertNotIn("friend_name", data)

        status, _, raw = self.request("POST", "/api/friend", {"name": "hacked"})
        self.assertEqual(status, 401)
        self.assertFalse(json.loads(raw.decode("utf-8"))["success"])
        status, _, _ = self.request("POST", "/api/attachments/upload", {})
        self.assertEqual(status, 401)

        # 公开资源仍可访问
        status, _, raw = self.request("GET", "/login")
        self.assertEqual(status, 200)
        login_html = raw.decode("utf-8")
        self.assertIn('id="loginForm"', login_html)
        self.assertIn('name="username"', login_html)
        self.assertIn('name="password"', login_html)
        self.assertIn('type="password"', login_html)
        self.assertIn("autocomplete=\"current-password\"", login_html)

        status, _, _ = self.request("GET", "/auth.js")
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", "/site-nav.css")
        self.assertEqual(status, 200)
        status, _, raw = self.request("GET", "/api/auth/session")
        self.assertEqual(status, 200)
        session = json.loads(raw.decode("utf-8"))
        self.assertTrue(session["auth_enabled"])
        self.assertFalse(session["authenticated"])
        self.assertIsNone(session["username"])

        status, _, _ = self.request("GET", "/favicon.ico")
        self.assertEqual(status, 204)

    def test_login_sets_secure_cookie_and_grants_access(self):
        status, headers, data, cookie = self.login()
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertTrue(data["authenticated"])
        self.assertEqual(data["username"], "admin")
        self.assertIsNotNone(cookie)
        set_cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertIn("Max-Age=3600", set_cookie)
        self.assertNotIn("Secure", set_cookie)
        self.assertNotIn("correct horse", set_cookie)
        self.assertNotIn(self.config.password_hash, set_cookie)

        status, _, raw = self.request("GET", "/", cookie=cookie)
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("AI 朋友", html)
        self.assertIn('src="/auth.js"', html)
        self.assertIn("data-auth-logout", html)
        for page in ("/settings", "/planner", "/knowledge"):
            status, _, raw = self.request("GET", page, cookie=cookie)
            self.assertEqual(status, 200, page)
            self.assertIn('src="/auth.js"', raw.decode("utf-8"), page)
            self.assertIn("data-auth-logout", raw.decode("utf-8"), page)
        # 独立 PWA 入口已下线，但旧的主屏幕图标仍可能指向 /app/、/pwa/：
        # 登录后访问应跳回主站，不能落到 404「未找到接口」。
        for path in ("/app", "/app/", "/app/index.html", "/pwa", "/pwa/", "/pwa/index.html"):
            status, resp_headers, _ = self.request("GET", path, cookie=cookie)
            self.assertEqual(status, 302, path)
            self.assertEqual(resp_headers["Location"], "/", path)
        for path in ("/app/app.js", "/pwa/app.js"):
            status, _, _ = self.request("GET", path, cookie=cookie)
            self.assertEqual(status, 404, path)

        status, _, raw = self.request("GET", "/api/auth/session", cookie=cookie)
        self.assertEqual(status, 200)
        session = json.loads(raw.decode("utf-8"))
        self.assertTrue(session["authenticated"])
        self.assertEqual(session["username"], "admin")

        status, headers, _ = self.request("GET", "/login?next=%2Fsettings", cookie=cookie)
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/settings")

        # 已登录时即便篡改 next 也不能 302 到外站
        for unsafe in ("//evil.example", "https://evil.example", "/%5Cevil.example", "/login", "/api/auth/logout"):
            status, headers, _ = self.request("GET", "/login?next=" + unsafe, cookie=cookie)
            self.assertEqual(status, 302, unsafe)
            self.assertEqual(headers["Location"], "/", unsafe)

        status, headers, _ = self.request("GET", "/login?next=%2Fplanner%3Fmonth%3D2026-12", cookie=cookie)
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/planner?month=2026-12")

    def test_wrong_credentials_do_not_set_cookie(self):
        status, headers, data, cookie = self.login(password="wrong")
        self.assertEqual(status, 401)
        self.assertFalse(data["success"])
        self.assertEqual(data["error"], "用户名或密码错误")
        self.assertNotIn("Set-Cookie", headers)
        self.assertIsNone(cookie)
        status, _, data, _ = self.login(username="someone-else")
        self.assertEqual(status, 401)
        self.assertFalse(data["success"])

    def test_logout_revokes_server_side_session(self):
        _, _, _, cookie = self.login()
        self.assertIsNotNone(cookie)
        status, headers, raw = self.request("POST", "/api/auth/logout", {}, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["success"])
        set_cookie = headers["Set-Cookie"]
        self.assertIn("Max-Age=0", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertIn("HttpOnly", set_cookie)

        # 即使客户端继续重放旧 Cookie，服务端会话也已经注销
        status, _, raw = self.request("GET", "/api/auth/session", cookie=cookie)
        session = json.loads(raw.decode("utf-8"))
        self.assertFalse(session["authenticated"])
        status, _, _ = self.request("GET", "/api/friend", cookie=cookie)
        self.assertEqual(status, 401)
        status, _, _ = self.request("GET", "/", cookie=cookie)
        self.assertEqual(status, 302)

    def test_expired_session_is_rejected(self):
        _, _, _, cookie = self.login()
        self.clock.now += 3601
        status, _, raw = self.request("GET", "/api/auth/session", cookie=cookie)
        self.assertFalse(json.loads(raw.decode("utf-8"))["authenticated"])
        status, _, _ = self.request("GET", "/api/friend", cookie=cookie)
        self.assertEqual(status, 401)
        status, _, _ = self.request("GET", "/", cookie=cookie)
        self.assertEqual(status, 302)

    def test_rate_limit_http_response(self):
        for _ in range(3):
            status, _, _, _ = self.login(password="wrong")
            self.assertEqual(status, 401)
        status, headers, data, cookie = self.login()
        self.assertEqual(status, 429)
        self.assertFalse(data["success"])
        self.assertIn("Retry-After", headers)
        self.assertGreater(int(data["retry_after"]), 0)
        self.assertIsNone(cookie)

        self.clock.now += 11
        status, _, data, cookie = self.login()
        self.assertEqual(status, 200)
        self.assertTrue(data["success"])
        self.assertIsNotNone(cookie)

    def test_forwarded_https_makes_cookie_secure(self):
        status, headers, data, cookie = self.login(headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(status, 200)
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertIsNotNone(cookie)

        self.auth.force_secure_cookie = True
        status, headers, data, cookie = self.login()
        self.assertEqual(status, 200)
        self.assertIn("Secure", headers["Set-Cookie"])

    def test_auth_disabled_keeps_original_open_behavior(self):
        self.server.auth_manager = AuthManager(None)
        status, _, raw = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("AI 朋友", raw.decode("utf-8"))
        status, _, raw = self.request("GET", "/api/auth/session")
        self.assertEqual(status, 200)
        session = json.loads(raw.decode("utf-8"))
        self.assertFalse(session["auth_enabled"])
        self.assertTrue(session["authenticated"])
        self.assertIsNone(session["username"])
        status, headers, _ = self.request("GET", "/login")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/")
        status, _, raw = self.request(
            "POST", "/api/auth/login", {"username": "admin", "password": "x"}
        )
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(raw.decode("utf-8"))["success"])

    def test_invalid_login_body_is_rejected_without_crashing(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                "POST",
                "/api/auth/login",
                body=b"not-json",
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 400)
            payload = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(payload["success"])
        finally:
            conn.close()

        status, _, data, _ = self.login(username="", password="")
        self.assertEqual(status, 400)
        self.assertFalse(data["success"])

    def test_two_instances_keep_independent_logins_in_one_browser(self):
        """同一浏览器同时打开同主机不同端口的两个实例，登录一个不能挤掉另一个。"""
        other_auth = AuthManager(
            self.config,
            session_ttl=3600,
            max_attempts=3,
            attempt_window=50,
            lockout_seconds=10,
            clock=self.clock,
        )
        other_server = ThreadingHTTPServer(
            ("127.0.0.1", 0), web_interface.ChatHTTPRequestHandler
        )
        other_server.daemon_threads = True
        other_server.auth_manager = other_auth
        other_thread = threading.Thread(target=other_server.serve_forever, daemon=True)
        other_thread.start()
        bases = (
            f"http://127.0.0.1:{self.port}",
            f"http://127.0.0.1:{other_server.server_address[1]}",
        )
        # 浏览器 Cookie 不按端口隔离：两个实例收到的 Cookie 是同一份。
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        def login(base):
            request = urllib.request.Request(
                base + "/api/auth/login",
                data=json.dumps({"username": "admin", "password": "correct horse"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(json.loads(response.read().decode("utf-8"))["success"])

        def authenticated(base):
            with opener.open(base + "/api/auth/session", timeout=5) as response:
                return json.loads(response.read().decode("utf-8"))["authenticated"]

        def logout(base):
            request = urllib.request.Request(
                base + "/api/auth/logout",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(request, timeout=5) as response:
                self.assertEqual(response.status, 200)

        try:
            login(bases[0])
            self.assertTrue(authenticated(bases[0]))
            self.assertFalse(authenticated(bases[1]))

            login(bases[1])
            # 关键回归：第二个实例登录不应把第一个实例挤下线。
            self.assertTrue(authenticated(bases[0]))
            self.assertTrue(authenticated(bases[1]))
            self.assertEqual(
                {cookie.name for cookie in jar},
                {self.auth.cookie_name, other_auth.cookie_name},
            )

            # 退出一个实例只清它自己的会话和 Cookie，另一个仍然有效。
            logout(bases[0])
            self.assertFalse(authenticated(bases[0]))
            self.assertTrue(authenticated(bases[1]))

            # 重新登录也不应影响另一个实例。
            login(bases[0])
            self.assertTrue(authenticated(bases[0]))
            self.assertTrue(authenticated(bases[1]))
        finally:
            other_server.shutdown()
            other_server.server_close()
            other_thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
