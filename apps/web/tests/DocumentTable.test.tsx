import { act, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DocumentTable from "@/components/DocumentTable";
import { ApiError, type DocumentInfo } from "@/lib/api";

const POLL = 3000;

function doc(overrides: Partial<DocumentInfo> = {}): DocumentInfo {
  return {
    id: "d1",
    workspace: "owner",
    title: "Install Guide",
    source_type: "upload",
    source_uri: "install.md",
    status: "ready",
    error: null,
    created_at: "2026-10-29T12:00:00Z",
    ...overrides,
  };
}

/** Let pending promises (the fetch mocks) settle inside act. */
async function flush() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("DocumentTable", () => {
  it("DocumentTable_polls_until_ready", async () => {
    const list = vi
      .fn<(signal?: AbortSignal) => Promise<DocumentInfo[]>>()
      .mockResolvedValueOnce([doc({ status: "pending" })])
      .mockResolvedValueOnce([doc({ status: "processing" })])
      .mockResolvedValue([doc({ status: "ready" })]);

    render(<DocumentTable role="owner" listDocuments={list} pollMs={POLL} />);
    await flush();
    expect(list).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Pending")).toBeInTheDocument();

    await advance(POLL);
    expect(list).toHaveBeenCalledTimes(2);
    expect(screen.getByText("Processing")).toBeInTheDocument();

    await advance(POLL);
    expect(list).toHaveBeenCalledTimes(3);
    expect(screen.getByText("Ready")).toBeInTheDocument();

    // every document is terminal: polling stops
    await advance(POLL * 10);
    expect(list).toHaveBeenCalledTimes(3);
  });

  it("does_not_poll_when_all_documents_are_terminal", async () => {
    const list = vi.fn(async () => [doc(), doc({ id: "d2", status: "failed", error: "x" })]);
    render(<DocumentTable role="owner" listDocuments={list} pollMs={POLL} />);
    await flush();
    await advance(POLL * 5);
    expect(list).toHaveBeenCalledTimes(1);
  });

  it("stops_polling_on_unmount", async () => {
    const list = vi.fn(async () => [doc({ status: "processing" })]);
    const { unmount } = render(<DocumentTable role="owner" listDocuments={list} pollMs={POLL} />);
    await flush();
    unmount();
    await advance(POLL * 5);
    expect(list).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("backs_off_after_errors_and_recovers", async () => {
    const list = vi
      .fn<(signal?: AbortSignal) => Promise<DocumentInfo[]>>()
      .mockResolvedValueOnce([doc({ status: "processing" })])
      .mockRejectedValueOnce(new ApiError(503))
      .mockResolvedValue([doc({ status: "ready" })]);

    render(<DocumentTable role="owner" listDocuments={list} pollMs={POLL} />);
    await flush();
    await advance(POLL); // second call fails
    expect(list).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("alert")).toHaveTextContent(/couldn.t refresh/i);

    await advance(POLL); // backed off: not retried after the normal interval
    expect(list).toHaveBeenCalledTimes(2);
    await advance(POLL); // 2x interval elapsed
    expect(list).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText("Ready")).toBeInTheDocument();
  });

  it("refetches_when_reload_key_changes", async () => {
    const list = vi.fn(async () => [doc()]);
    const { rerender } = render(
      <DocumentTable role="owner" listDocuments={list} pollMs={POLL} reloadKey={0} />,
    );
    await flush();
    rerender(<DocumentTable role="owner" listDocuments={list} pollMs={POLL} reloadKey={1} />);
    await flush();
    expect(list).toHaveBeenCalledTimes(2);
  });

  it("shows_a_short_generic_reason_for_failed_documents", async () => {
    const list = vi.fn(async () => [
      doc({
        status: "failed",
        error: "Could not parse .pdf file: IndexError at /srv/app/secret/path.py",
      }),
    ]);
    render(<DocumentTable role="owner" listDocuments={list} pollMs={POLL} />);
    await flush();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.getByText("Couldn’t read this file")).toBeInTheDocument();
    expect(screen.queryByText(/IndexError|secret/)).not.toBeInTheDocument();
  });

  it("shows_title_and_type", async () => {
    const list = vi
      .fn<(signal?: AbortSignal) => Promise<DocumentInfo[]>>()
      .mockResolvedValueOnce([
        doc(),
        doc({ id: "d2", title: "https://example.com/a", source_type: "url", source_uri: "https://example.com/a" }),
      ]);
    render(<DocumentTable role="owner" listDocuments={list} pollMs={POLL} />);
    await flush();
    const [first, second] = screen.getAllByRole("row").slice(1) as [HTMLElement, HTMLElement];
    expect(within(first).getByText("Install Guide")).toBeInTheDocument();
    expect(within(first).getByText("MD")).toBeInTheDocument();
    expect(within(second).getByText("URL")).toBeInTheDocument();
  });

  it("shows_empty_state", async () => {
    render(<DocumentTable role="demo" listDocuments={async () => []} pollMs={POLL} />);
    await flush();
    expect(screen.getByText(/no documents/i)).toBeInTheDocument();
  });

  it("delete_button_is_owner_only", async () => {
    const list = vi.fn(async () => [doc()]);
    render(<DocumentTable role="demo" listDocuments={list} pollMs={POLL} />);
    await flush();
    expect(screen.getByText("Install Guide")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /delete/i })).not.toBeInTheDocument();
  });

  it("owner_delete_confirms_then_removes_row", async () => {
    const list = vi.fn(async () => [doc(), doc({ id: "d2", title: "FAQ" })]);
    const del = vi.fn(async () => {});
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    render(
      <DocumentTable role="owner" listDocuments={list} deleteDocument={del} pollMs={POLL} />,
    );
    await flush();
    const button = screen.getByRole("button", { name: "Delete Install Guide" });

    await act(async () => button.click());
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining("Install Guide"));
    expect(del).not.toHaveBeenCalled();

    await act(async () => button.click());
    await flush();
    expect(del).toHaveBeenCalledWith("d1");
    expect(screen.queryByText("Install Guide")).not.toBeInTheDocument();
    expect(screen.getByText("FAQ")).toBeInTheDocument();
  });

  it("delete_error_is_shown_and_row_kept", async () => {
    const list = vi.fn(async () => [doc()]);
    const del = vi.fn(async () => {
      throw new ApiError(403);
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    render(
      <DocumentTable role="owner" listDocuments={list} deleteDocument={del} pollMs={POLL} />,
    );
    await flush();
    await act(async () => screen.getByRole("button", { name: "Delete Install Guide" }).click());
    await flush();
    expect(screen.getByRole("alert")).toHaveTextContent(/read-only/i);
    expect(screen.getByText("Install Guide")).toBeInTheDocument();
  });
});
