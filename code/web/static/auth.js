/* AI 朋友 — 登录态前端辅助（由 /auth.js 提供，所有主页面在 <head> 中同步加载）
 *  - 会话过期后，API 返回 401 时自动跳回登录页，并带上当前地址；
 *  - 每分钟/回到页面时检查一次登录状态，兜底覆盖 SSE 重连等场景；
 *  - 显示并绑定 [data-auth-logout] 退出登录按钮（关闭登录时不显示）。
 */
(() => {
    'use strict';

    const nativeFetch = typeof window.fetch === 'function'
        ? window.fetch.bind(window)
        : null;
    let redirecting = false;

    function redirectToLogin() {
        if (redirecting || window.location.pathname === '/login') return;
        redirecting = true;
        const next = window.location.pathname + window.location.search + window.location.hash;
        window.location.replace('/login?next=' + encodeURIComponent(next));
    }

    if (nativeFetch) {
        window.fetch = function authAwareFetch(input, init) {
            return nativeFetch(input, init).then((response) => {
                if (response.status === 401) {
                    let url;
                    try {
                        url = new URL(
                            typeof input === 'string' || input instanceof URL
                                ? String(input)
                                : input.url,
                            window.location.href
                        );
                    } catch (error) {
                        url = null;
                    }
                    if (
                        url
                        && url.origin === window.location.origin
                        && url.pathname.startsWith('/api/')
                        && !url.pathname.startsWith('/api/auth/')
                    ) {
                        redirectToLogin();
                    }
                }
                return response;
            });
        };
    }

    async function checkSession() {
        if (!nativeFetch || document.hidden || redirecting) return;
        try {
            const response = await nativeFetch('/api/auth/session', {
                cache: 'no-store',
                credentials: 'same-origin',
            });
            if (!response.ok) return;
            const data = await response.json();
            if (data && data.auth_enabled && !data.authenticated) {
                redirectToLogin();
            }
        } catch (error) {
            // 网络暂时不可用时保持当前页面，后续请求/定时检查会再验证。
        }
    }

    function installLogoutButtons() {
        const buttons = document.querySelectorAll('[data-auth-logout]');
        if (!buttons.length) return;
        if (!nativeFetch) {
            buttons.forEach((button) => { button.hidden = true; });
            return;
        }
        nativeFetch('/api/auth/session', {
            cache: 'no-store',
            credentials: 'same-origin',
        }).then((response) => response.ok ? response.json() : null).then((data) => {
            if (!data || !data.auth_enabled) return;
            buttons.forEach((button) => { button.hidden = false; });
        }).catch(() => {
            // 检查失败时保持隐藏，避免在未启用登录时出现无意义的退出按钮。
        });
    }

    function injectSharedStyle() {
        if (document.getElementById('authSharedStyle')) return;
        const style = document.createElement('style');
        style.id = 'authSharedStyle';
        style.textContent = [
            '.auth-logout-btn[hidden] { display: none !important; }',
            'button.auth-logout-btn { border: 0; cursor: pointer; font-family: inherit; line-height: 1.3; }',
            'button.auth-logout-btn:disabled { opacity: 0.6; cursor: wait; }',
        ].join('\n');
        document.head.appendChild(style);
    }

    injectSharedStyle();

    document.addEventListener('click', async (event) => {
        const target = event.target;
        const button = target && typeof target.closest === 'function'
            ? target.closest('[data-auth-logout]')
            : null;
        if (!button || !nativeFetch) return;
        event.preventDefault();
        if (button.dataset.authBusy === '1') return;
        button.dataset.authBusy = '1';
        button.disabled = true;
        const originalText = button.textContent;
        button.textContent = '正在退出…';
        try {
            await nativeFetch('/api/auth/logout', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: '{}',
            });
        } catch (error) {
            // 即使网络中断也回到登录页；服务端会话有效期有限，过期后自动失效。
        }
        window.location.replace('/login');
    });

    document.addEventListener('DOMContentLoaded', installLogoutButtons);
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) void checkSession();
    });
    window.addEventListener('pageshow', () => { void checkSession(); });
    window.addEventListener('focus', () => { void checkSession(); });
    window.setInterval(() => { void checkSession(); }, 60 * 1000);
})();
