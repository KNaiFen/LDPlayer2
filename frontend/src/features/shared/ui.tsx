import React, { useRef } from "react";
import { useModalLayer } from "./modalStack";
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
  privacyMode = false,
  onCancel,
  onConfirm,
}: {
  title: React.ReactNode;
  description?: React.ReactNode;
  body: React.ReactNode;
  confirmText: string;
  cancelText?: string;
  busy?: boolean;
  privacyMode?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <ModalShell
      className="small"
      backdropClassName={`confirm-modal-backdrop ${privacyMode ? "privacy-mode" : ""}`.trim()}
      onClose={onCancel}
    >
      <div className="modal-header">
        <div>
          <h2>{title}</h2>
          {description && <p>{description}</p>}
        </div>
      </div>
      <div className="modal-warning">{body}</div>
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" data-modal-focus onClick={onCancel} disabled={busy}>{cancelText}</button>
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

export function ModalShell({
  children,
  className = "",
  backdropClassName = "",
  onClose,
  onEscape = onClose,
}: {
  children: React.ReactNode;
  className?: string;
  backdropClassName?: string;
  onClose: () => void;
  onEscape?: () => void;
}) {
  const dialog = useRef<HTMLElement>(null);
  useModalLayer(dialog, onEscape, { initialFocus: () => dialog.current?.querySelector<HTMLElement>("[data-modal-focus]") });

  return (
    <div className={`modal-backdrop ${backdropClassName}`.trim()} onMouseDown={onClose}>
      <section
        ref={dialog}
        className={`modal ${className}`.trim()}
        role="dialog"
        aria-modal="true"
        tabIndex={-1}
        onMouseDown={(event) => event.stopPropagation()}
      >
        {children}
      </section>
    </div>
  );
}
