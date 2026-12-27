import { useCallback, useEffect, useRef } from "react";
import type { LiveInputKey } from "../../types";
import {
  createLiveTextBatcher,
  isEditableEventTarget,
  mapKeyboardEventToLiveDirectInput,
} from "./livePreviewLogic";
import type { LiveInputDispatchResult } from "./useLivePreviewSession";

export function useLiveDirectKeyboard({
  enabled,
  onSendKey,
  onSendText,
  onError,
}: {
  enabled: boolean;
  onSendKey: (key: LiveInputKey) => LiveInputDispatchResult;
  onSendText: (text: string) => LiveInputDispatchResult;
  onError: (message: string) => void;
}) {
  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;
  const onSendKeyRef = useRef(onSendKey);
  onSendKeyRef.current = onSendKey;
  const onSendTextRef = useRef(onSendText);
  onSendTextRef.current = onSendText;
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;

  const batcherRef = useRef<ReturnType<typeof createLiveTextBatcher> | null>(null);
  if (!batcherRef.current) {
    batcherRef.current = createLiveTextBatcher((chunk) => {
      const result = onSendTextRef.current(chunk);
      if (!result.ok && result.error) {
        onErrorRef.current(result.error);
      }
    });
  }

  useEffect(() => {
    if (!enabled) {
      batcherRef.current?.reset();
    }
    return () => {
      batcherRef.current?.reset();
    };
  }, [enabled]);

  const lastKeySentAtRef = useRef(0);

  const handleKeyEvent = useCallback((event: KeyboardEvent): boolean => {
    if (!enabledRef.current) return false;
    if (event.isComposing || event.keyCode === 229) return false;
    if (isEditableEventTarget(event.target)) return false;
    if (event.target instanceof Element && event.target.closest('button, a[href], select, [role="button"], [role="menuitem"], [role="tab"]')) {
      return false;
    }
    const mapped = mapKeyboardEventToLiveDirectInput(event);
    if (!mapped) return false;
    if (mapped.kind === "unsupported") {
      onErrorRef.current(mapped.error);
      return true;
    }
    if (mapped.kind === "key") {
      if (event.repeat && (mapped.key === "enter" || mapped.key === "back" || mapped.key === "tab")) {
        return true;
      }
      const now = performance.now();
      if (event.repeat && now - lastKeySentAtRef.current < 90) {
        return true;
      }
      batcherRef.current?.flush();
      lastKeySentAtRef.current = now;
      const result = onSendKeyRef.current(mapped.key);
      if (!result.ok && result.error) {
        onErrorRef.current(result.error);
      }
      return true;
    }
    batcherRef.current?.push(mapped.text);
    return true;
  }, []);

  // ModalStack intercepts Tab/Escape and routes them through interceptKey;
  // regular keys (Enter/Backspace/ASCII) arrive via this bubbling listener.
  useEffect(() => {
    if (!enabled) return undefined;
    const onWindowKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Tab" || event.key === "Escape") return;
      if (handleKeyEvent(event)) {
        event.preventDefault();
      }
    };
    window.addEventListener("keydown", onWindowKeyDown);
    return () => {
      window.removeEventListener("keydown", onWindowKeyDown);
    };
  }, [enabled, handleKeyEvent]);

  const flush = useCallback(() => {
    batcherRef.current?.flush();
  }, []);

  const reset = useCallback(() => {
    batcherRef.current?.reset();
  }, []);

  return {
    interceptModalKey: handleKeyEvent,
    flush,
    reset,
  };
}
