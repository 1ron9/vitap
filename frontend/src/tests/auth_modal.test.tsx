// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { AppProvider } from "@/app/state";
import { IconButton } from "@/components/ui";
import { clearSession } from "@/features/auth/session";
import { AuthModal } from "@/screens/AuthModal";

afterEach(() => {
  cleanup();
  clearSession(false);
  localStorage.clear();
  vi.unstubAllGlobals();
});

it("does not auto-submit or retain password when switching from duplicate register to login tab", async () => {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/api/v1/auth/register")) {
      return new Response(
        JSON.stringify({
          error: {
            code: "CONFLICT",
            message: "Email đã tồn tại",
            details: [],
            request_id: "r1",
          },
        }),
        { status: 409, headers: { "Content-Type": "application/json" } },
      );
    }
    throw new Error(`Unexpected call to ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);

  render(
    <MemoryRouter initialEntries={["/?auth=register"]}>
      <AppProvider initialGuest>
        <AuthModal />
      </AppProvider>
    </MemoryRouter>,
  );

  await userEvent.type(screen.getByLabelText("Email"), "existing@vitap.vn");
  await userEvent.type(screen.getByLabelText("Mật khẩu"), "SecretPass123!");
  await userEvent.type(screen.getByLabelText("Xác nhận mật khẩu"), "SecretPass123!");
  await userEvent.click(screen.getByRole("checkbox"));
  await userEvent.click(screen.getByRole("button", { name: "Tạo tài khoản" }));

  await screen.findByText("Email này đã được đăng ký");

  const loginTab = screen.getByRole("tab", { name: "Đăng nhập" });
  expect(loginTab.getAttribute("type")).toBe("button");
  loginTab.focus();
  await userEvent.keyboard("{Enter}");

  expect((screen.getByLabelText("Mật khẩu") as HTMLInputElement).value).toBe("");
  expect((screen.getByLabelText("Email") as HTMLInputElement).value).toBe("existing@vitap.vn");
  expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/auth/login"))).toBe(false);
});

it("defaults IconButton type to button", () => {
  render(<IconButton label="Đóng thử">x</IconButton>);
  expect(screen.getByRole("button", { name: "Đóng thử" }).getAttribute("type")).toBe("button");
});
