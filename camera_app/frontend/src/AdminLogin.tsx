import { FormEvent, useState } from 'react';
import { adminLogin } from './api';

interface AdminLoginProps {
  onSuccess: () => void;
  onCancel?: () => void;
  /** 'page' fills the Settings area; 'modal' floats over the current page. */
  variant?: 'page' | 'modal';
  cancelLabel?: string;
}

export function AdminLogin({ onSuccess, onCancel, variant = 'page', cancelLabel = 'Cancel' }: AdminLoginProps) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!username.trim() || !password) {
      setError('Enter username and password.');
      return;
    }
    setBusy(true);
    setError('');
    try {
      await adminLogin(username.trim(), password);
      setPassword('');
      onSuccess();
    } catch (exc) {
      setError(exc instanceof Error && exc.message ? exc.message : 'Could not log in. Check the server connection.');
    } finally {
      setBusy(false);
    }
  }

  const card = (
    <form className="al-card" onSubmit={submit}>
      <div className="al-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
          <rect x="4" y="11" width="16" height="10" rx="2" />
          <path d="M8 11V7a4 4 0 0 1 8 0v4" />
        </svg>
      </div>
      <h2>Settings &amp; Admin</h2>
      <p>Only admins can change cameras, recording rules and storage. Log in to continue.</p>
      <label className="al-field">
        <span>Username</span>
        <input type="text" autoComplete="username" autoFocus value={username} onChange={(e) => setUsername(e.target.value)} disabled={busy} />
      </label>
      <label className="al-field">
        <span>Password</span>
        <div className="al-pass">
          <input type={showPassword ? 'text' : 'password'} autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} disabled={busy} />
          <button type="button" className="al-show" onClick={() => setShowPassword((v) => !v)}>{showPassword ? 'Hide' : 'Show'}</button>
        </div>
      </label>
      {error && <p className="al-error" role="alert">{error}</p>}
      <div className="al-actions">
        {onCancel && <button type="button" className="er-btn er-btn-secondary" onClick={onCancel} disabled={busy}>{cancelLabel}</button>}
        <button type="submit" className="er-btn er-btn-primary" disabled={busy}>{busy ? 'Checking…' : 'Log in'}</button>
      </div>
    </form>
  );

  if (variant === 'modal') {
    return <div className="al-overlay" role="dialog" aria-modal="true" aria-label="Admin login">{card}</div>;
  }
  return <div className="al-page">{card}</div>;
}
