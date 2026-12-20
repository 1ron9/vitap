// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { RouteErrorBoundary, Screens } from "@/App";
import { AppProvider } from "@/app/state";
import { AppShell } from "@/components/AppShell";
import { Banner, Button } from "@/components/ui";
import { DataProvider } from "@/data/db";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("keeps danger Button and emergency Banner contrast-safe in dark mode and honors reduced motion", () => {
  render(
    <div>
      <Button variant="danger">Xóa tài khoản</Button>
      <Banner tone="emergency" title="Cảnh báo 115">Gọi 115 ngay</Banner>
    </div>,
  );

  const btn = screen.getByRole("button", { name: "Xóa tài khoản" });
  expect(btn.className).toContain("bg-red-fill");
  expect(btn.className).toContain("hover:bg-red-fill-hover");
  expect(btn.className).not.toContain("hover:bg-red-ink");
  expect(btn.className).toContain("motion-reduce:active:scale-100");

  const alert = screen.getByRole("alert");
  expect(alert.className).toContain("bg-red-fill");
});

it("sets explicit type=button on AppShell navigation, account, and ThemeToggle buttons", () => {
  render(
    <MemoryRouter>
      <AppProvider initialGuest>
        <DataProvider>
          <AppShell>
            <div>Body</div>
          </AppShell>
        </DataProvider>
      </AppProvider>
    </MemoryRouter>,
  );

  const buttons = screen.getAllByRole("button");
  expect(buttons.length).toBeGreaterThan(0);
  for (const button of buttons) {
    expect(button.getAttribute("type")).toBe("button");
  }
  expect(screen.getByRole("button", { name: /Chuyển sang chế độ/ }).getAttribute("type")).toBe("button");
});

it("renders lazy routes under Screens and recovers cleanly in RouteErrorBoundary", async () => {
  render(
    <MemoryRouter initialEntries={["/scan"]}>
      <AppProvider initialGuest>
        <DataProvider>
          <Screens />
        </DataProvider>
      </AppProvider>
    </MemoryRouter>,
  );

  expect(await screen.findByText(/Chụp ảnh hoặc chọn ảnh đơn thuốc/)).toBeTruthy();

  const errSpy = vi.spyOn(console, "error").mockImplementation(() => {});
  let shouldThrow = true;
  function Bomb() {
    if (shouldThrow) throw new Error("ChunkLoadError");
    return <div>Đã phục hồi</div>;
  }

  render(
    <RouteErrorBoundary>
      <Bomb />
    </RouteErrorBoundary>,
  );

  expect(screen.getByRole("alert").textContent).toContain("Không thể tải trang này.");
  shouldThrow = false;
  await userEvent.click(screen.getByRole("button", { name: "Thử lại" }));
  expect(screen.getByText("Đã phục hồi")).toBeTruthy();
  errSpy.mockRestore();
});
