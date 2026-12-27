import React, { useState } from "react";
import { login } from "../api";
import { formatLoginError } from "../features/shared/auth";
import { BrandMark } from "../features/shared/ui";

export function LoginPage({ onLogin }: { onLogin: (token: string) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    try {
      setBusy(true);
      setError("");
      const result = await login(username, password);
      onLogin(result.token);
    } catch (err) {
      setError(formatLoginError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login-page">
      <form className="login-card" onSubmit={submit}>
        <div className="login-brand mono">
          <BrandMark size={20} />
          <span>LDPLAYER2 // SYS</span>
        </div>
        <h1>控制台登录</h1>
        <label>
          用户名
          <input
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            placeholder="请输入用户名"
            autoFocus
            autoComplete="username"
          />
        </label>
        <label>
          密码
          <input
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            placeholder="请输入密码"
            autoComplete="current-password"
          />
        </label>
        {error && <div className="form-error">{error}</div>}
        <button className="primary-button login-submit" type="submit" disabled={busy}>
          {busy ? "正在登录..." : "登录"}
        </button>
      </form>
    </main>
  );
}
