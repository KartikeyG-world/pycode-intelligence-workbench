"use client";

import { useLayoutEffect, useRef, type ReactNode } from "react";

interface DialogProps {
  children: ReactNode;
  labelledBy: string;
  onClose: () => void;
  className: string;
}

// Mounted only while open. The browser's modal stack makes the background
// inert and delivers cancel to the topmost dialog, including nested dialogs.
export function AccessibleDialog({ children, labelledBy, onClose, className }: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null);

  useLayoutEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    const opener = document.activeElement;
    dialog.showModal();
    dialog.querySelector<HTMLElement>("[data-dialog-close]")?.focus();

    return () => {
      dialog.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);

  return (
    <dialog
      ref={ref}
      aria-modal="true"
      aria-labelledby={labelledBy}
      className={className + " m-0 h-dvh w-screen max-h-none max-w-none border-0 text-inherit backdrop:bg-transparent"}
      onKeyDown={(event) => {
        if (event.key !== "Tab" || event.defaultPrevented) return;
        // Keep boundary tabs in the dialog instead of moving to browser chrome.
        const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>(
          'button, a[href], input, select, textarea, [tabindex], [contenteditable="true"]'
        )).filter((node) => node.tabIndex >= 0 && !node.matches(":disabled") &&
          !node.closest("[inert]") && node.getClientRects().length > 0 &&
          getComputedStyle(node).visibility === "visible");
        const first = controls[0];
        const last = controls.at(-1);
        if (!first || !last) return;
        if (document.activeElement === (event.shiftKey ? first : last)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        }
      }}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
    >
      {children}
    </dialog>
  );
}
