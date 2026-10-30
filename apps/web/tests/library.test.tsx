import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import LibraryPage from "@/app/library/page";
import { setAuth } from "@/lib/auth";

const replace = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace, push: replace, refresh: vi.fn() }),
}));

const DOC = {
  id: "d1",
  workspace: "demo",
  title: "Model Routing with RouteLLM",
  source_type: "seed",
  source_uri: "06-model-routing.md",
  status: "ready",
  error: null,
  created_at: "2026-10-29T12:00:00Z",
};

beforeEach(() => {
  replace.mockReset();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([DOC])));
});

describe("LibraryPage", () => {
  it("redirects_to_login_without_a_token", () => {
    render(<LibraryPage />);
    expect(replace).toHaveBeenCalledWith("/login");
  });

  it("demo_sees_documents_read_only", async () => {
    setAuth("tok", "demo");
    render(<LibraryPage />);
    expect(await screen.findByText(DOC.title)).toBeInTheDocument();
    expect(screen.queryByLabelText(/choose a file/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /delete/i })).not.toBeInTheDocument();
    expect(screen.getByText(/read-only/i)).toBeInTheDocument();
  });

  it("owner_sees_upload_controls_and_nav", async () => {
    setAuth("tok", "owner");
    render(<LibraryPage />);
    expect(await screen.findByText(DOC.title)).toBeInTheDocument();
    expect(screen.getByLabelText(/choose a file/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Library" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Chat" })).toHaveAttribute("href", "/");
  });
});
