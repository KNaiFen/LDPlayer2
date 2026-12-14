import { useLayoutEffect, useRef } from "react";

export function useLightboxCloseButton() {
  const closeButton = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    const previouslyFocused = document.activeElement;
    closeButton.current?.focus();
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopImmediatePropagation();
      closeButton.current?.click();
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => {
      window.removeEventListener("keydown", handleKeyDown, true);
      if (previouslyFocused instanceof HTMLElement) previouslyFocused.focus({ preventScroll: true });
    };
  }, []);
  return closeButton;
}
