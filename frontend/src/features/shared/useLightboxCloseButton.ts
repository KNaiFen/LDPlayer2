import { useRef } from "react";
import { useModalLayer } from "./modalStack";

export function useLightboxCloseButton(
  onClose: () => void,
  options?: { interceptKey?: (event: KeyboardEvent) => boolean },
) {
  const dialog = useRef<HTMLElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  useModalLayer(dialog, onClose, {
    initialFocus: () => closeButton.current,
    interceptKey: options?.interceptKey,
  });
  return { dialog, closeButton };
}
