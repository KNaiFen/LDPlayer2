import { useRef } from "react";
import { useModalLayer } from "./modalStack";

export function useLightboxCloseButton(onClose: () => void) {
  const dialog = useRef<HTMLElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  useModalLayer(dialog, onClose, { initialFocus: () => closeButton.current });
  return { dialog, closeButton };
}
