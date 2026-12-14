import React, { useEffect, useState } from "react";
import { AUTH_EXPIRED_EVENT, AUTH_KEY, LEGACY_AUTH_KEY, logout, verifySession } from "../api";
import { clearStoredAuthToken, clearStoredAuthTokenAndNotify, getStoredAuthToken, storeAuthToken, AUTH_SYNC_CHANNEL } from "../features/shared/auth";
import { THEME_KEY } from "./constants";
import { ConsoleApp } from "./ConsoleApp";
import { LoginPage } from "./LoginPage";
import type { Theme } from "./types";

export function App() {
  const [authToken, setAuthToken] = useState(getStoredAuthToken());
  const [checkingAuth, setCheckingAuth] = useState(Boolean(authToken));
  const [theme, setTheme] = useState<Theme>(() => localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light");

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  useEffect(() => {
    const applyAuthCleared = () => {
      clearStoredAuthToken();
      setAuthToken("");
      setCheckingAuth(false);
    };
    const applyAuthToken = (token: string) => {
      setAuthToken(token);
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
      setCheckingAuth(false);
      return;
    }
    let cancelled = false;
    verifySession(authToken)
      .then(() => {
        if (!cancelled) setCheckingAuth(false);
      })
      .catch(() => {
        if (!cancelled) {
          clearStoredAuthTokenAndNotify();
          setAuthToken("");
          setCheckingAuth(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [authToken]);

  if (checkingAuth) {
    return <main className="login-page"><div className="loading-state">正在验证登录状态...</div></main>;
  }

  if (!authToken) {
    return <LoginPage onLogin={(token) => {
      storeAuthToken(token);
      setAuthToken(token);
    }} />;
  }

  return (
    <ConsoleApp
      theme={theme}
      onToggleTheme={() => setTheme((current) => current === "dark" ? "light" : "dark")}
      onLogout={() => {
        const token = authToken;
        clearStoredAuthTokenAndNotify();
        setAuthToken("");
        void logout(token);
      }}
    />
  );
}
