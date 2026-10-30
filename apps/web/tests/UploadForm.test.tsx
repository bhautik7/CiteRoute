import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import UploadForm from "@/components/UploadForm";
import { ApiError, type DocumentInfo, type IngestResult } from "@/lib/api";

const DOC: DocumentInfo = {
  id: "d1",
  workspace: "owner",
  title: "notes",
  source_type: "upload",
  source_uri: "notes.md",
  status: "pending",
  error: null,
  created_at: "2026-10-29T12:00:00Z",
};

function file(name = "notes.md", body = "# Notes") {
  return new File([body], name, { type: "text/markdown" });
}

describe("UploadForm", () => {
  it("UploadForm_hidden_for_demo_role", () => {
    const { container } = render(
      <UploadForm role="demo" uploadDocument={vi.fn()} ingestUrl={vi.fn()} />,
    );
    expect(container).toBeEmptyDOMElement();
    expect(screen.queryByLabelText(/file/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/url/i)).not.toBeInTheDocument();
  });

  it("uploads_a_file_and_reports_it", async () => {
    const user = userEvent.setup();
    const upload = vi.fn(async (): Promise<IngestResult> => ({ document: DOC, created: true }));
    const onAdded = vi.fn();
    render(<UploadForm role="owner" uploadDocument={upload} ingestUrl={vi.fn()} onAdded={onAdded} />);

    await user.upload(screen.getByLabelText(/choose a file/i), file());
    await user.click(screen.getByRole("button", { name: "Upload" }));

    expect(upload).toHaveBeenCalledWith(expect.objectContaining({ name: "notes.md" }));
    expect(onAdded).toHaveBeenCalledWith(DOC);
    expect(await screen.findByRole("status")).toHaveTextContent(/processing/i);
  });

  it("reports_duplicate_upload", async () => {
    const user = userEvent.setup();
    const upload = vi.fn(async (): Promise<IngestResult> => ({ document: DOC, created: false }));
    render(<UploadForm role="owner" uploadDocument={upload} ingestUrl={vi.fn()} />);
    await user.upload(screen.getByLabelText(/choose a file/i), file());
    await user.click(screen.getByRole("button", { name: "Upload" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/already in the library/i);
  });

  it("rejects_unsupported_extension_without_calling_api", async () => {
    const user = userEvent.setup({ applyAccept: false });
    const upload = vi.fn();
    render(<UploadForm role="owner" uploadDocument={upload} ingestUrl={vi.fn()} />);
    await user.upload(screen.getByLabelText(/choose a file/i), file("photo.png"));
    await user.click(screen.getByRole("button", { name: "Upload" }));
    expect(upload).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(/unsupported file type/i);
  });

  it.each([
    [413, "File exceeds the 25000000-byte upload limit", /too large.*25 MB/i],
    [415, "Unsupported file type '.exe'", /unsupported file type/i],
    [422, "Malformed multipart body", /couldn.t be read/i],
    [403, "Owner access required", /read-only/i],
  ])("maps_upload_error_%i_to_a_friendly_message", async (status, detail, expected) => {
    const user = userEvent.setup();
    const upload = vi.fn(async () => {
      throw new ApiError(status, `Request failed (${status})`, detail);
    });
    render(<UploadForm role="owner" uploadDocument={upload} ingestUrl={vi.fn()} />);
    await user.upload(screen.getByLabelText(/choose a file/i), file());
    await user.click(screen.getByRole("button", { name: "Upload" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(expected);
  });

  it("ingests_a_url", async () => {
    const user = userEvent.setup();
    const ingest = vi.fn(async (): Promise<IngestResult> => ({ document: DOC, created: true }));
    const onAdded = vi.fn();
    render(<UploadForm role="owner" uploadDocument={vi.fn()} ingestUrl={ingest} onAdded={onAdded} />);
    await user.type(screen.getByLabelText(/page url/i), "https://example.com/post");
    await user.click(screen.getByRole("button", { name: "Add URL" }));
    expect(ingest).toHaveBeenCalledWith("https://example.com/post");
    expect(onAdded).toHaveBeenCalledWith(DOC);
    expect(screen.getByLabelText(/page url/i)).toHaveValue("");
  });

  it("explains_a_rejected_url", async () => {
    const user = userEvent.setup();
    const ingest = vi.fn(async () => {
      throw new ApiError(400, "Request failed (400)", "URL rejected: Host 'x' resolves to a non-public address (10.0.0.1)");
    });
    render(<UploadForm role="owner" uploadDocument={vi.fn()} ingestUrl={ingest} />);
    await user.type(screen.getByLabelText(/page url/i), "http://intranet.local/");
    await user.click(screen.getByRole("button", { name: "Add URL" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/public http\(s\) address/i);
    expect(alert).not.toHaveTextContent("10.0.0.1");
  });

  it("explains_an_unreachable_url", async () => {
    const user = userEvent.setup();
    const ingest = vi.fn(async () => {
      throw new ApiError(502);
    });
    render(<UploadForm role="owner" uploadDocument={vi.fn()} ingestUrl={ingest} />);
    await user.type(screen.getByLabelText(/page url/i), "https://example.com/");
    await user.click(screen.getByRole("button", { name: "Add URL" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/couldn.t fetch that page/i);
  });
});
