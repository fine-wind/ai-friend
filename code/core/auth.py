"""单用户登录认证：密码哈希、服务端会话与登录失败限流。

只使用 Python 标准库。密码只以带随机盐的 scrypt 哈希形式参与校验；
``AIFRIEND_PASSWORD``（明文环境变量）只在启动时用于计算哈希，不会写入磁盘或日志。

浏览器 Cookie 不按端口隔离，同一主机上不同端口的多个服务实例如果共用一个
Cookie 名，后登录的实例会覆盖先登录实例的 Cookie。因此每个 AuthManager
使用带随机后缀的独立 Cookie 名，多个实例的登录态互不影响。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Mapping, Optional

SESSION_COOKIE_NAME = "aifriend_session"
SESSION_COOKIE_SUFFIX_BYTES = 8
DEFAULT_USERNAME = "admin"
DEFAULT_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_MAX_LOGIN_ATTEMPTS = 5
DEFAULT_ATTEMPT_WINDOW_SECONDS = 5 * 60.0
DEFAULT_LOCKOUT_SECONDS = 5 * 60.0

# scrypt 参数：约 32 MB 内存、单次校验几十毫秒，兼顾安全与自托管设备性能。
SCRYPT_N = 2 ** 15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAX_MEM = 64 * 1024 * 1024
_SCRYPT_DKLEN = 32
_SALT_BYTES = 16
_MAX_SCRYPT_MEMORY = 256 * 1024 * 1024


class AuthConfigError(ValueError):
    """登录相关环境变量缺失或格式错误。"""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _parse_password_hash(encoded: str) -> tuple[int, int, int, bytes, bytes]:
    """解析密码哈希格式 ``scrypt$n$r$p$salt$digest``。"""
    if not isinstance(encoded, str):
        raise ValueError("密码哈希必须是字符串")
    parts = encoded.strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("密码哈希格式无效，应类似 scrypt$n$r$p$salt$digest")
    try:
        n, r, p = (int(parts[i]) for i in (1, 2, 3))
        salt = _b64decode(parts[4])
        digest = _b64decode(parts[5])
    except (TypeError, ValueError) as exc:
        raise ValueError("密码哈希格式无效") from exc
    if n < 2 or n & (n - 1) or n > 2 ** 20:
        raise ValueError("密码哈希的 scrypt n 参数无效")
    if r < 1 or r > 32 or p < 1 or p > 16:
        raise ValueError("密码哈希的 scrypt 参数无效")
    if 128 * n * r > _MAX_SCRYPT_MEMORY:
        raise ValueError("密码哈希的 scrypt 内存参数过大")
    if len(salt) < 8 or len(digest) < 16 or len(salt) > 64 or len(digest) > 64:
        raise ValueError("密码哈希的盐或摘要长度无效")
    return n, r, p, salt, digest


def hash_password(password: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> str:
    """为密码生成带随机盐的 scrypt 哈希，用于 ``AIFRIEND_PASSWORD_HASH``。"""
    if not isinstance(password, str) or password == "":
        raise ValueError("密码不能为空")
    if n < 2 or n & (n - 1) or 128 * n * r > _MAX_SCRYPT_MEMORY:
        raise ValueError("scrypt 参数无效")
    salt = secrets.token_bytes(_SALT_BYTES)
    maxmem = max(SCRYPT_MAX_MEM, 128 * n * r + 1024 * 1024)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=maxmem,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${n}${r}${p}${_b64encode(salt)}${_b64encode(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    """校验密码与哈希是否匹配；格式错误或密码错误都返回 False。"""
    if not isinstance(password, str):
        return False
    try:
        n, r, p, salt, expected = _parse_password_hash(encoded)
        maxmem = max(SCRYPT_MAX_MEM, 128 * n * r + 1024 * 1024)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=maxmem,
            dklen=len(expected),
        )
    except (ValueError, TypeError, MemoryError):
        return False
    return hmac.compare_digest(actual, expected)


@dataclass(frozen=True)
class AuthConfig:
    """单用户认证配置；只保留密码哈希，不保留明文密码。"""

    username: str
    password_hash: str

    def __post_init__(self) -> None:
        if not isinstance(self.username, str) or not self.username.strip():
            raise ValueError("用户名不能为空")
        if len(self.username) > 128 or any(ord(ch) < 32 for ch in self.username):
            raise ValueError("用户名长度或字符无效")
        _parse_password_hash(self.password_hash)


@dataclass(frozen=True)
class LoginResult:
    success: bool
    token: Optional[str] = None
    retry_after: int = 0


@dataclass
class _SessionRecord:
    username: str
    expires_at: float


@dataclass
class _AttemptState:
    failures: list[float] = field(default_factory=list)
    blocked_until: float = 0.0


def _env_flag(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _env_text(env: Mapping[str, str], key: str) -> str:
    return str(env.get(key) or "").strip()


class AuthManager:
    """管理单用户登录、会话令牌与失败限流。

    会话仅保存在当前进程内存中，服务重启后需要重新登录。
    每个实例（进程）使用独立 Cookie 名 ``cookie_name``，同一主机上同时运行的
    多个实例不会互相覆盖登录态。
    """

    def __init__(
        self,
        config: Optional[AuthConfig] = None,
        *,
        session_ttl: float = DEFAULT_SESSION_TTL_SECONDS,
        max_attempts: int = DEFAULT_MAX_LOGIN_ATTEMPTS,
        attempt_window: float = DEFAULT_ATTEMPT_WINDOW_SECONDS,
        lockout_seconds: float = DEFAULT_LOCKOUT_SECONDS,
        force_secure_cookie: bool = False,
        clock: Callable[[], float] = time.monotonic,
        cookie_name: Optional[str] = None,
    ) -> None:
        if session_ttl <= 0:
            raise ValueError("会话有效期必须大于 0")
        if max_attempts < 1 or attempt_window <= 0 or lockout_seconds <= 0:
            raise ValueError("登录限流参数无效")
        self.config = config
        self.session_ttl = float(session_ttl)
        self.max_attempts = int(max_attempts)
        self.attempt_window = float(attempt_window)
        self.lockout_seconds = float(lockout_seconds)
        self.force_secure_cookie = bool(force_secure_cookie)
        self._clock = clock
        self._lock = threading.RLock()
        self._sessions: Dict[str, _SessionRecord] = {}
        self._attempts: Dict[str, _AttemptState] = {}
        # 同一主机的 Cookie 不按端口区分。实例间必须用不同的 Cookie 名，
        # 否则在一个实例登录会覆盖另一个实例的 Cookie，把它挤下线。
        self.cookie_name = cookie_name or (
            f"{SESSION_COOKIE_NAME}_{secrets.token_hex(SESSION_COOKIE_SUFFIX_BYTES)}"
        )

    @property
    def enabled(self) -> bool:
        return self.config is not None

    @property
    def username(self) -> Optional[str]:
        return self.config.username if self.config else None

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "AuthManager":
        """从环境变量构建认证管理器。

        支持：
        - ``AIFRIEND_USERNAME``（默认 admin）
        - ``AIFRIEND_PASSWORD_HASH``（推荐，``hash_password`` 生成）
        - ``AIFRIEND_PASSWORD``（兼容项，只在启动时用于计算哈希，不落盘）
        - ``AIFRIEND_COOKIE_SECURE``（反向代理 HTTPS 时强制 Cookie 带 Secure）

        完全没有配置密码/哈希时不启用登录；只配置用户名或哈希格式错误会直接报错，
        避免用户以为已经开启登录、实际却处于无保护状态。
        """
        if env is None:
            env = os.environ
        username = _env_text(env, "AIFRIEND_USERNAME")
        password_hash = _env_text(env, "AIFRIEND_PASSWORD_HASH")
        raw_password = env.get("AIFRIEND_PASSWORD") or ""
        has_hash = bool(password_hash)
        has_password = raw_password != ""
        has_username = bool(username)

        if not has_hash and not has_password:
            if has_username:
                raise AuthConfigError(
                    "已设置 AIFRIEND_USERNAME，但缺少 AIFRIEND_PASSWORD_HASH 或 AIFRIEND_PASSWORD；"
                    "请运行 python code/main.py --hash-password 生成密码哈希后重试"
                )
            return cls(None, force_secure_cookie=_env_flag(env.get("AIFRIEND_COOKIE_SECURE")))

        effective_username = username or DEFAULT_USERNAME
        if has_hash:
            try:
                config = AuthConfig(effective_username, password_hash)
            except ValueError as exc:
                raise AuthConfigError(f"AIFRIEND_PASSWORD_HASH 无效：{exc}") from exc
        else:
            try:
                config = AuthConfig(effective_username, hash_password(raw_password))
            except ValueError as exc:
                raise AuthConfigError(f"AIFRIEND_PASSWORD 无效：{exc}") from exc

        return cls(
            config,
            force_secure_cookie=_env_flag(env.get("AIFRIEND_COOKIE_SECURE")),
        )

    def _credentials_valid(self, username: str, password: str) -> bool:
        config = self.config
        if config is None:
            return False
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        # 用户名错误时也完整执行一次 scrypt，避免通过响应时间枚举用户名。
        password_ok = verify_password(password, config.password_hash)
        username_ok = hmac.compare_digest(
            username.encode("utf-8"),
            config.username.encode("utf-8"),
        )
        return bool(password_ok and username_ok)

    def _prune_locked(self, now: float) -> None:
        expired = [
            token_hash
            for token_hash, record in self._sessions.items()
            if record.expires_at <= now
        ]
        for token_hash in expired:
            self._sessions.pop(token_hash, None)

    def _new_session_locked(self, username: str, now: float) -> str:
        self._prune_locked(now)
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        self._sessions[token_hash] = _SessionRecord(
            username=username,
            expires_at=now + self.session_ttl,
        )
        return token

    def _retry_after_locked(self, client_key: str, now: float) -> int:
        state = self._attempts.get(client_key)
        if state is None:
            return 0
        if state.blocked_until > now:
            return max(1, int(math.ceil(state.blocked_until - now)))
        if state.blocked_until:
            # 锁定期已结束，重新开始计数。
            self._attempts.pop(client_key, None)
            return 0
        state.failures = [
            stamp for stamp in state.failures if now - stamp < self.attempt_window
        ]
        if not state.failures:
            self._attempts.pop(client_key, None)
        return 0

    def _record_failure_locked(self, client_key: str, now: float) -> int:
        state = self._attempts.setdefault(client_key, _AttemptState())
        state.failures = [
            stamp for stamp in state.failures if now - stamp < self.attempt_window
        ]
        state.failures.append(now)
        if len(state.failures) >= self.max_attempts:
            state.blocked_until = now + self.lockout_seconds
            # 达到阈值的这一次仍返回普通的“用户名或密码错误”；
            # 之后的请求在检查阶段会得到限流响应（429 + Retry-After）。
        return 0

    def login(self, username: str, password: str, client_key: str = "_") -> LoginResult:
        """验证账号密码；成功时签发会话令牌，失败时记录限流状态。"""
        if not self.enabled:
            return LoginResult(False)
        client_key = client_key or "_"
        now = self._clock()
        with self._lock:
            retry_after = self._retry_after_locked(client_key, now)
            if retry_after:
                return LoginResult(False, retry_after=retry_after)

        valid = self._credentials_valid(username, password)
        now = self._clock()
        with self._lock:
            if valid:
                self._attempts.pop(client_key, None)
                token = self._new_session_locked(username, now)
                return LoginResult(True, token=token)
            retry_after = self._record_failure_locked(client_key, now)
            return LoginResult(False, retry_after=retry_after)

    def authenticated_username(self, token: Optional[str]) -> Optional[str]:
        """根据 Cookie 中的令牌返回用户名；无效或过期返回 None。"""
        if not self.enabled or not token:
            return None
        token_hash = hashlib.sha256(token.encode("utf-8", errors="ignore")).hexdigest()
        now = self._clock()
        with self._lock:
            record = self._sessions.get(token_hash)
            if record is None:
                return None
            if record.expires_at <= now:
                self._sessions.pop(token_hash, None)
                return None
            return record.username

    def revoke_session(self, token: Optional[str]) -> None:
        if not token:
            return
        token_hash = hashlib.sha256(token.encode("utf-8", errors="ignore")).hexdigest()
        with self._lock:
            self._sessions.pop(token_hash, None)

    def session_payload(self, token: Optional[str]) -> Dict[str, object]:
        username = self.authenticated_username(token)
        return {
            "auth_enabled": self.enabled,
            "authenticated": bool(username) if self.enabled else True,
            "username": username,
        }
