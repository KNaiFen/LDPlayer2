import React, { useEffect, useId, useRef, useState } from "react";
import { useModalLayer } from "./modalStack";
import { clampNumber } from "./number";

function formatNumberDraft(value: number, min: number): string {
  return String(Number.isFinite(value) ? value : min);
}

function parseAndClampNumberDraft(raw: string, min: number, max?: number): number {
  const trimmed = raw.trim();
  if (trimmed === "") return min;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) return min;
  return clampNumber(parsed, min, max);
}

export function BrandMark({ size = 18 }: { size?: number }) {
  return <img className="brand-mark" src="/favicon.svg" width={size} height={size} alt="" aria-hidden="true" />;
}

export function ConfirmModal({
  title,
  description,
  body,
  confirmText,
  cancelText = "取消",
  tone = "warning",
  error = null,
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
  tone?: "default" | "warning" | "danger";
  error?: string | null;
  busy?: boolean;
  privacyMode?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const titleId = useId();
  const bodyClassName = tone === "default"
    ? "modal-notice"
    : tone === "danger"
      ? "modal-warning"
      : "modal-warning is-warning";
  const confirmButtonClass = tone === "danger" ? "danger-button" : "dark-button";
  const handleDismiss = () => {
    if (!busy) onCancel();
  };

  return (
    <ModalShell
      className="small"
      backdropClassName={`confirm-modal-backdrop ${privacyMode ? "privacy-mode" : ""}`.trim()}
      ariaLabelledBy={titleId}
      onClose={handleDismiss}
    >
      <div className="modal-header">
        <div>
          <h2 id={titleId}>{title}</h2>
          {description && <p>{description}</p>}
        </div>
      </div>
      <div className={bodyClassName}>{body}</div>
      {error && <div className="form-error confirm-modal-error" role="alert">{error}</div>}
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" data-modal-focus onClick={handleDismiss} disabled={busy}>{cancelText}</button>
        <button className={confirmButtonClass} type="button" onClick={onConfirm} disabled={busy}>
          {busy ? "处理中..." : confirmText}
        </button>
      </div>
    </ModalShell>
  );
}

export function SettingCard({
  title,
  action,
  children,
}: {
  title: string;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <article className="config-card setting-card">
      <div className="config-card-header compact">
        <div>
          <strong>{title}</strong>
        </div>
        {action}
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
  readOnly,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  type?: string;
  readOnly?: boolean;
}) {
  return (
    <label className="field-line compact-field">
      {label}
      <input
        type={type}
        value={value}
        placeholder={placeholder}
        readOnly={readOnly}
        onChange={(event) => onChange(event.target.value)}
      />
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
  const [draft, setDraft] = useState(() => formatNumberDraft(value, min));
  const [editing, setEditing] = useState(false);

  useEffect(() => {
    if (!editing) {
      setDraft(formatNumberDraft(value, min));
    }
  }, [editing, min, value]);

  function commit(raw: string, leaveEditing: boolean) {
    const next = parseAndClampNumberDraft(raw, min, max);
    if (leaveEditing) setEditing(false);
    setDraft(String(next));
    if (next !== value) onChange(next);
  }

  return (
    <label className="field-line compact-field">
      {label}
      <input
        type="number"
        min={min}
        max={max}
        value={draft}
        onFocus={() => {
          setEditing(true);
          setDraft(formatNumberDraft(value, min));
        }}
        onChange={(event) => setDraft(event.target.value)}
        onBlur={(event) => commit(event.target.value, true)}
        onKeyDown={(event) => {
          if (event.key === "Enter") commit(draft, false);
        }}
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
  const [draft, setDraft] = useState(() => formatNumberDraft(value, min));
  const [editing, setEditing] = useState(false);

  useEffect(() => {
    if (!editing) {
      setDraft(formatNumberDraft(value, min));
    }
  }, [editing, min, value]);

  function commit(raw: string, leaveEditing: boolean) {
    const next = parseAndClampNumberDraft(raw, min, max);
    if (leaveEditing) setEditing(false);
    setDraft(String(next));
    if (next !== value) onChange(next);
  }

  return (
    <label className="field-line compact-field unit-number-field">
      {label}
      <span className="number-unit-control">
        <input
          type="number"
          min={min}
          max={max}
          value={draft}
          onFocus={() => {
            setEditing(true);
            setDraft(formatNumberDraft(value, min));
          }}
          onChange={(event) => setDraft(event.target.value)}
          onBlur={(event) => commit(event.target.value, true)}
          onKeyDown={(event) => {
            if (event.key === "Enter") commit(draft, false);
          }}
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
  ariaLabel,
  ariaLabelledBy,
  onClose,
  onEscape = onClose,
  interceptKey,
}: {
  children: React.ReactNode;
  className?: string;
  backdropClassName?: string;
  ariaLabel?: string;
  ariaLabelledBy?: string;
  onClose: () => void;
  onEscape?: () => void;
  interceptKey?: (event: KeyboardEvent) => boolean;
}) {
  const dialog = useRef<HTMLElement>(null);
  useModalLayer(dialog, onEscape, {
    initialFocus: () => dialog.current?.querySelector<HTMLElement>("[data-modal-focus]"),
    interceptKey,
  });

  return (
    <div className={`modal-backdrop ${backdropClassName}`.trim()} onMouseDown={onClose}>
      <section
        ref={dialog}
        className={`modal ${className}`.trim()}
        role="dialog"
        aria-modal="true"
        aria-label={ariaLabel}
        aria-labelledby={ariaLabelledBy}
        tabIndex={-1}
        onMouseDown={(event) => event.stopPropagation()}
      >
        {children}
      </section>
    </div>
  );
}
