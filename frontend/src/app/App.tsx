import React, { useEffect, useState } from "react";
import { AUTH_EXPIRED_EVENT, AUTH_KEY, LEGACY_AUTH_KEY, isAbortError, logout, verifySession } from "../api";
import {
  AUTH_SYNC_CHANNEL,
  clearStoredAuthToken,
  clearStoredAuthTokenAndNotify,
  formatSessionVerifyError,
  getStoredAuthToken,
  shouldClearAuthOnVerifyError,
  storeAuthToken,
} from "../features/shared/auth";
import { BrandMark } from "../features/shared/ui";
import { THEME_KEY } from "./constants";
import { ConsoleApp } from "./ConsoleApp";
import { LoginPage } from "./LoginPage";
import type { Theme } from "./types";

export function App() {
  const [authToken, setAuthToken] = useState(getStoredAuthToken());
  const [checkingAuth, setCheckingAuth] = useState(Boolean(authToken));
  const [authVerifyError, setAuthVerifyError] = useState("");
  const [authVerifyAttempt, setAuthVerifyAttempt] = useState(0);
  const [theme, setTheme] = useState<Theme>(() => localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light");

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  useEffect(() => {
    const applyAuthCleared = () => {
      clearStoredAuthToken();
      setAuthToken("");
      setAuthVerifyError("");
      setCheckingAuth(false);
    };
    const applyAuthToken = (token: string) => {
      setAuthToken(token);
      setAuthVerifyError("");
      setCheckingAuth(true);
    };
    const handleAuthExpired = () => {
      clearStoredAuthTokenAndNotify();
      applyAuthCleared();
    };
    const handleStorage = (event: StorageEvent) => {
      if (event.key !== AUTH_KEY && event.key !== LEGACY_AUTH_KEY) return;
      if (event.newValue) applyAuthToken(event.newValue);
      else if (!getStoredAuthToken()) applyAuthCleared();
    };
    const handleAuthSync = (event: MessageEvent) => {
      if ((event.data as { type?: string } | null)?.type === "auth-cleared") {
        applyAuthCleared();
      }
    };

    let authChannel: BroadcastChannel | null = null;
    try {
      authChannel = new BroadcastChannel(AUTH_SYNC_CHANNEL);
      authChannel.addEventListener("message", handleAuthSync);
    } catch {
      authChannel = null;
    }

    window.addEventListener(AUTH_EXPIRED_EVENT, handleAuthExpired);
    window.addEventListener("storage", handleStorage);
    return () => {
      window.removeEventListener(AUTH_EXPIRED_EVENT, handleAuthExpired);
      window.removeEventListener("storage", handleStorage);
      authChannel?.removeEventListener("message", handleAuthSync);
      authChannel?.close();
    };
  }, []);

  useEffect(() => {
    if (!authToken) {
      setAuthVerifyError("");
      setCheckingAuth(false);
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    setCheckingAuth(true);
    setAuthVerifyError("");
    verifySession(authToken, controller.signal)
      .then(() => {
        if (!cancelled) {
          setAuthVerifyError("");
          setCheckingAuth(false);
        }
      })
      .catch((err) => {
        if (cancelled || isAbortError(err)) return;
        if (shouldClearAuthOnVerifyError(err)) {
          clearStoredAuthTokenAndNotify();
          setAuthToken("");
          setAuthVerifyError("");
          setCheckingAuth(false);
          return;
        }
        setAuthVerifyError(formatSessionVerifyError(err));
        setCheckingAuth(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [authToken, authVerifyAttempt]);

  if (checkingAuth) {
    return <main className="login-page"><div className="loading-state">正在验证登录状态...</div></main>;
  }

  if (!authToken) {
    return <LoginPage onLogin={(token) => {
      storeAuthToken(token);
      setAuthVerifyError("");
      setAuthToken(token);
    }} />;
  }

  if (authVerifyError) {
    return (
      <main className="login-page">
        <section className="login-card auth-retry-card" role="alert">
          <div className="login-brand mono">
            <BrandMark size={20} />
            <span>LDPLAYER2 // SYS</span>
          </div>
          <h1>会话校验暂不可用</h1>
          <p className="auth-retry-message">{authVerifyError}</p>
          <div className="auth-retry-actions">
            <button
              className="primary-button"
              type="button"
              onClick={() => {
                setAuthVerifyError("");
                setCheckingAuth(true);
                setAuthVerifyAttempt((attempt) => attempt + 1);
              }}
            >
              重试验证
            </button>
            <button
              className="secondary-button"
              type="button"
              onClick={() => {
                const token = authToken;
                clearStoredAuthTokenAndNotify();
                setAuthToken("");
                setAuthVerifyError("");
                void logout(token).catch(() => undefined);
              }}
            >
              退出重新登录
            </button>
          </div>
        </section>
      </main>
    );
  }

  return (
    <ConsoleApp
      theme={theme}
      onToggleTheme={() => setTheme((current) => current === "dark" ? "light" : "dark")}
      onLogout={() => {
        const token = authToken;
        clearStoredAuthTokenAndNotify();
        setAuthToken("");
        setAuthVerifyError("");
        void logout(token).catch(() => undefined);
      }}
    />
  );
}
