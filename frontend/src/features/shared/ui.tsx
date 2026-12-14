import React, { useEffect } from "react";
import { clampNumber } from "./number";

export function BrandMark({ size = 18 }: { size?: number }) {
  return <img className="brand-mark" src="/favicon.svg" width={size} height={size} alt="" aria-hidden="true" />;
}

export function ConfirmModal({
  title,
  description,
  body,
  confirmText,
  cancelText = "取消",
  busy = false,
  onCancel,
  onConfirm,
}: {
  title: string;
  description?: string;
  body: React.ReactNode;
  confirmText: string;
  cancelText?: string;
  busy?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <ModalShell className="small" backdropClassName="confirm-modal-backdrop" onClose={onCancel}>
      <div className="modal-header">
        <div>
          <h2>{title}</h2>
          {description && <p>{description}</p>}
        </div>
      </div>
      <div className="modal-warning">{body}</div>
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" onClick={onCancel} disabled={busy}>{cancelText}</button>
        <button className="dark-button" type="button" onClick={onConfirm} disabled={busy}>
          {busy ? "处理中..." : confirmText}
        </button>
      </div>
    </ModalShell>
  );
}

export function SettingCard({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <article className="config-card setting-card">
      <div className="config-card-header compact">
        <div>
          <strong>{title}</strong>
        </div>
      </div>
      <div className="setting-card-body">{children}</div>
    </article>
  );
}

export function TextField({
  label,
  value,
  onChange,
  placeholder,
  type = "text",
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  type?: string;
}) {
  return (
    <label className="field-line compact-field">
      {label}
      <input type={type} value={value} placeholder={placeholder} onChange={(event) => onChange(event.target.value)} />
    </label>
  );
}

export function TextAreaField({
  label,
  value,
  onChange,
  placeholder,
  className = "",
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  className?: string;
}) {
  return (
    <label className={`field-line compact-field ${className}`.trim()}>
      {label}
      <textarea value={value} placeholder={placeholder} onChange={(event) => onChange(event.target.value)} />
    </label>
  );
}

export function NumberField({
  label,
  value,
  onChange,
  min = 0,
  max,
}: {
  label: string;
  value: number;
  onChange: (value: number) => void;
  min?: number;
  max?: number;
}) {
  return (
    <label className="field-line compact-field">
      {label}
      <input
        type="number"
        min={min}
        max={max}
        value={Number.isFinite(value) ? value : min}
        onChange={(event) => onChange(clampNumber(Number(event.target.value), min, max))}
      />
    </label>
  );
}

export function NumberFieldWithUnit({
  label,
  value,
  onChange,
  unit,
  min = 0,
  max,
}: {
  label: string;
  value: number;
  onChange: (value: number) => void;
  unit: string;
  min?: number;
  max?: number;
}) {
  return (
    <label className="field-line compact-field unit-number-field">
      {label}
      <span className="number-unit-control">
        <input
          type="number"
          min={min}
          max={max}
          value={Number.isFinite(value) ? value : min}
          onChange={(event) => onChange(clampNumber(Number(event.target.value), min, max))}
        />
        <span>{unit}</span>
      </span>
    </label>
  );
}

export function OptionalNumberField({
  label,
  value,
  onChange,
  min = 0,
}: {
  label: string;
  value?: number;
  onChange: (value: number | undefined) => void;
  min?: number;
}) {
  return (
    <label className="field-line compact-field">
      {label}
      <input
        type="number"
        min={min}
        value={value ?? ""}
        placeholder="不限制"
        onChange={(event) => {
          const raw = event.target.value.trim();
          onChange(raw === "" ? undefined : clampNumber(Number(raw), min));
        }}
      />
    </label>
  );
}

export function StatCard({ title, value, note, icon }: { title: string; value: string | number; note: string; icon: React.ReactNode }) {
  return (
    <article className="stat-card">
      <div className="stat-icon">{icon}</div>
      <span>{title}</span>
      <strong>{value}</strong>
      <p>{note}</p>
    </article>
  );
}

export function HealthStrip({ counts }: { counts: Record<string, number> }) {
  const items = [
    ["healthy", "健康", counts.healthy ?? 0],
    ["warning", "警告", counts.warning ?? 0],
    ["critical", "异常", counts.critical ?? 0],
    ["idle", "空闲", counts.idle ?? 0],
  ];
  return (
    <div className="health-strip">
      {items.map(([key, label, value]) => (
        <div className={`health-pill ${key}`} key={key}>
          <span />
          <strong>{value}</strong>
          <em>{label}</em>
        </div>
      ))}
    </div>
  );
}

export function ModalShell({
  children,
  className = "",
  backdropClassName = "",
  onClose,
}: {
  children: React.ReactNode;
  className?: string;
  backdropClassName?: string;
  onClose: () => void;
}) {
  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [onClose]);

  return (
    <div className={`modal-backdrop ${backdropClassName}`.trim()} onMouseDown={onClose}>
      <section
        className={`modal ${className}`.trim()}
        role="dialog"
        aria-modal="true"
        onMouseDown={(event) => event.stopPropagation()}
      >
        {children}
      </section>
    </div>
  );
}

export function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="metric-box">
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  );
}
