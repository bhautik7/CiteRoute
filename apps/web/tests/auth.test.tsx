import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ChatPage from "@/app/page";
import LoginPage from "@/app/login/page";
import { API_URL } from "@/lib/api";
import { clearAuth, getAuth, notifyUnauthorized, setAuth } from "@/lib/auth";

const replace = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace, push: replace, refresh: vi.fn() }),
}));

beforeEach(() => {
  replace.mockReset();
  window.localStorage.clear();
});

describe("auth storage", () => {
  it("stores_token_in_session_storage_never_local_storage", () => {
    setAuth("tok", "owner");
    expect(getAuth()).toEqual({ token: "tok", role: "owner" });
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(1);
    clearAuth();
    expect(getAuth()).toBeNull();
    expect(window.sessionStorage.length).toBe(0);
  });

  it("ignores_corrupt_stored_values", () => {
    window.sessionStorage.setItem("docairag.auth", '{"token":1,"role":"admin"}');
    expect(getAuth()).toBeNull();
  });
});

describe("route guard", () => {
  it("login_guard_redirects_to_login_without_token", async () => {
    render(<ChatPage />);
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/login"));
    expect(screen.queryByLabelText(/ask a question/i)).not.toBeInTheDocument();
  });

  it("shows_chat_and_role_when_signed_in", async () => {
    setAuth("tok", "demo");
    render(<ChatPage />);
    expect(await screen.findByLabelText(/ask a question/i)).toBeInTheDocument();
    expect(screen.getByText("Demo")).toHaveTextContent(/demo mode/i);
    expect(replace).not.toHaveBeenCalled();
  });

  it("401_from_api_redirects_to_login", async () => {
    setAuth("tok", "owner");
    render(<ChatPage />);
    expect(await screen.findByText(/owner/i)).toBeInTheDocument();
    act(() => {
      clearAuth();
      notifyUnauthorized();
    });
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/login"));
  });

  it("sign_out_clears_token", async () => {
    setAuth("tok", "owner");
    render(<ChatPage />);
    await userEvent.click(await screen.findByRole("button", { name: /sign out/i }));
    expect(getAuth()).toBeNull();
    expect(replace).toHaveBeenCalledWith("/login");
  });
});

describe("login page", () => {
  it("owner_login_stores_token_and_redirects", async () => {
    const fetchMock = vi.fn<(url: string) => Promise<Response>>(async () => Response.json({ token: "owner-tok" }));
    vi.stubGlobal("fetch", fetchMock);
    render(<LoginPage />);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText(/owner password/i), "s3cret");
    await user.click(screen.getByRole("button", { name: /sign in/i }));
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/"));
    expect(getAuth()).toEqual({ token: "owner-tok", role: "owner" });
    expect(fetchMock.mock.calls[0]![0]).toBe(`${API_URL}/auth/login`);
  });

  it("try_demo_stores_demo_token", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "demo-tok" })));
    render(<LoginPage />);
    await userEvent.click(screen.getByRole("button", { name: /try the demo/i }));
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/"));
    expect(getAuth()).toEqual({ token: "demo-tok", role: "demo" });
  });

  it("wrong_password_shows_error", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 401 })));
    render(<LoginPage />);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText(/owner password/i), "nope");
    await user.click(screen.getByRole("button", { name: /sign in/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/wrong password/i);
    expect(getAuth()).toBeNull();
    expect(replace).not.toHaveBeenCalled();
  });
});
