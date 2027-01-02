import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { AccessibleDialog } from "./AccessibleDialog";

afterEach(cleanup);

describe("AccessibleDialog", () => {
  it("names the dialog, focuses close, and returns focus on unmount", () => {
    const onClose = vi.fn();
    const opener = document.createElement("button");
    document.body.append(opener);
    opener.focus();
    const view = render(
      <AccessibleDialog labelledBy="heading" className="" onClose={onClose}>
        <h2 id="heading">Results</h2>
        <button>Export</button>
        <button data-dialog-close>Close</button>
      </AccessibleDialog>
    );
    const dialog = screen.getByRole("dialog", { name: "Results" });
    expect(dialog.hasAttribute("open")).toBe(true);
    expect(document.activeElement).toBe(screen.getByText("Close"));
    expect(fireEvent(dialog, new Event("cancel", { cancelable: true }))).toBe(false);
    expect(onClose).toHaveBeenCalledOnce();
    view.unmount();
    expect(document.activeElement).toBe(opener);
    opener.remove();
  });
});
