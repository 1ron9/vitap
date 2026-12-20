// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { AppProvider } from "@/app/state";
import { clearSession, establishSession, useSession } from "@/features/auth/session";
import { Upload } from "@/screens/scan/Upload";
import { Confirm } from "@/screens/scan/Confirm";
import type { DrugRow } from "@/data/drugs";

const pair = {
  access_token: "access",
  refresh_token: "refresh",
  token_type: "bearer",
  expires_in: 900,
};

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });

class MockResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", MockResizeObserver);
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-rx");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  if (!Element.prototype.scrollTo) {
    Element.prototype.scrollTo = vi.fn();
  }
});

afterEach(() => {
  cleanup();
  clearSession(false);
  localStorage.clear();
  sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function getDropzone() {
  return screen.getByText("Chụp ảnh hoặc chọn ảnh đơn thuốc").closest("div")!;
}

it("rejects invalid dropped files immediately even before OCR consent is ticked", () => {
  const onImage = vi.fn();
  const onError = vi.fn();
  render(
    <MemoryRouter>
      <AppProvider initialGuest>
        <Upload onImage={onImage} onManual={() => {}} onError={onError} />
      </AppProvider>
    </MemoryRouter>,
  );

  const badFile = new File(["hello"], "notes.txt", { type: "text/plain" });
  fireEvent.drop(getDropzone(), { dataTransfer: { files: [badFile] } });

  expect(onError).toHaveBeenCalledWith("invalid");
  expect(onImage).not.toHaveBeenCalled();
  expect(screen.queryByText(/Vui lòng tích đồng ý xử lý ảnh/)).toBeNull();
});

it("stages a valid dropped file before consent and proceeds automatically once consent is checked", async () => {
  const onImage = vi.fn();
  const onError = vi.fn();
  render(
    <MemoryRouter>
      <AppProvider initialGuest>
        <Upload onImage={onImage} onManual={() => {}} onError={onError} />
      </AppProvider>
    </MemoryRouter>,
  );

  const file = new File([new Uint8Array([137, 80, 78, 71])], "rx.png", { type: "image/png" });
  fireEvent.drop(getDropzone(), { dataTransfer: { files: [file] } });

  expect(onError).not.toHaveBeenCalled();
  expect(onImage).not.toHaveBeenCalled();
  expect(
    screen.getByText("Vui lòng tích đồng ý xử lý ảnh bên dưới để tiếp tục quét ảnh “rx.png”."),
  ).toBeTruthy();

  await userEvent.click(screen.getByRole("checkbox"));

  expect(onImage).toHaveBeenCalledWith(file, "blob:mock-rx");
  expect(sessionStorage.getItem("vitap-ocr-upload-consent:guest")).toBe("1");
});

it("isolates authenticated OCR consent per user ID so User B does not inherit User A consent", async () => {
  let currentUserId = "user-a";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (String(url).endsWith("/auth/me")) {
        return json({
          id: currentUserId,
          email: `${currentUserId}@example.test`,
          role: "USER",
          status: "ACTIVE",
          created_at: "2020-01-01T00:00:00Z",
        });
      }
      return json({});
    }),
  );

  await establishSession(pair);
  const onImageA = vi.fn();
  const viewA = render(
    <MemoryRouter>
      <AppProvider>
        <Upload onImage={onImageA} onManual={() => {}} onError={() => {}} />
      </AppProvider>
    </MemoryRouter>,
  );

  const checkboxA = screen.getByRole("checkbox") as HTMLInputElement;
  expect(checkboxA.checked).toBe(false);
  await userEvent.click(checkboxA);
  expect(localStorage.getItem("vitap-ocr-upload-consent:user-a")).toBe("1");
  viewA.unmount();

  currentUserId = "user-b";
  await establishSession(pair);
  const viewB = render(
    <MemoryRouter>
      <AppProvider>
        <Upload onImage={() => {}} onManual={() => {}} onError={() => {}} />
      </AppProvider>
    </MemoryRouter>,
  );
  expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(false);
  viewB.unmount();

  currentUserId = "user-a";
  await establishSession(pair);
  const onImageA2 = vi.fn();
  render(
    <MemoryRouter>
      <AppProvider>
        <Upload onImage={onImageA2} onManual={() => {}} onError={() => {}} />
      </AppProvider>
    </MemoryRouter>,
  );
  expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(true);

  const rx2 = new File([new Uint8Array([1, 2, 3])], "rx2.png", { type: "image/png" });
  fireEvent.drop(getDropzone(), { dataTransfer: { files: [rx2] } });
  expect(onImageA2).toHaveBeenCalledWith(rx2, "blob:mock-rx");
});

it("rejects oversized (> 10 MB) dropped images immediately even before OCR consent is ticked", async () => {
  const onImage = vi.fn();
  const onError = vi.fn();
  render(
    <MemoryRouter>
      <AppProvider initialGuest>
        <Upload onImage={onImage} onManual={() => {}} onError={onError} />
      </AppProvider>
    </MemoryRouter>,
  );

  const bigPng = new File([new Uint8Array([137, 80, 78, 71])], "huge-rx.png", { type: "image/png" });
  Object.defineProperty(bigPng, "size", { value: 11 * 1024 * 1024 });
  fireEvent.drop(getDropzone(), { dataTransfer: { files: [bigPng] } });

  expect(onError).toHaveBeenCalledWith("invalid");
  expect(onImage).not.toHaveBeenCalled();
  expect(screen.queryByText(/Vui lòng tích đồng ý xử lý ảnh/)).toBeNull();

  await userEvent.click(screen.getByRole("checkbox"));
  expect(onImage).not.toHaveBeenCalled();
});

it("clears staged pendingFile and consent hint when active user identity changes", async () => {
  let currentUserId = "user-a";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (String(url).endsWith("/auth/me")) {
        return json({
          id: currentUserId,
          email: `${currentUserId}@example.test`,
          role: "USER",
          status: "ACTIVE",
          created_at: "2020-01-01T00:00:00Z",
        });
      }
      return json({});
    }),
  );

  await establishSession(pair);
  const onImage = vi.fn();

  // Keep Upload itself mounted while AppProvider's active session identity transitions from user-a to user-b
  const rerenderRef: { current: () => void } = { current: () => {} };
  const { useState } = await import("react");
  function PersistentUploadHarness() {
    const [, setN] = useState(0);
    const s = useSession();
    rerenderRef.current = () => setN((n) => n + 1);
    return (
      <>
        <span data-testid="uid">{s.user?.id ?? "none"}</span>
        <Upload onImage={onImage} onManual={() => {}} onError={() => {}} />
      </>
    );
  }

  render(
    <MemoryRouter>
      <AppProvider>
        <PersistentUploadHarness />
      </AppProvider>
    </MemoryRouter>,
  );
  await screen.findByText("user-a");

  const fileA = new File([new Uint8Array([1, 2, 3])], "user-a-rx.png", { type: "image/png" });
  fireEvent.drop(getDropzone(), { dataTransfer: { files: [fileA] } });
  expect(screen.getByText(/Vui lòng tích đồng ý xử lý ảnh/)).toBeTruthy();

  currentUserId = "user-b";
  await establishSession(pair);
  rerenderRef.current();
  await screen.findByText("user-b");

  expect(screen.queryByText(/Vui lòng tích đồng ý xử lý ảnh/)).toBeNull();
  await userEvent.click(screen.getByRole("checkbox"));
  expect(onImage).not.toHaveBeenCalled();
});

it("allows Confirm embedded action bar to wrap cleanly without crushing buttons (DEF-10)", () => {
  const pendingRow: DrugRow = {
    id: "r1",
    name: "Amoxicillin",
    strength: "500mg",
    dose: "1 viên",
    freq: "2 lần/ngày",
    duration: "5 ngày",
    conf: { name: 95, strength: 95, dose: 95, freq: 95, duration: 95 },
    verified: false,
    confirmed: [],
    line: 0,
    raw: ["Amoxicillin 500mg", "1 viên x 2 lần/ngày"],
  };

  render(
    <MemoryRouter>
      <AppProvider initialGuest>
        <Confirm
          embedded
          state={{
            rows: [pendingRow],
            lines: [{ raw: ["Amoxicillin 500mg", "1 viên x 2 lần/ngày"] }],
            manual: false,
          }}
          onChange={() => {}}
          onSaveFailed={() => {}}
          onDone={() => {}}
        />
      </AppProvider>
    </MemoryRouter>,
  );

  const nextBtn = screen.getByRole("button", { name: "Đến thuốc tiếp theo" });
  const doneBtn = screen.getByRole("button", { name: "Xem kết quả" });
  const helperText = screen.getByText("Hoàn tất đối chiếu để tiếp tục");

  expect(nextBtn.className).toContain("shrink-0");
  expect(doneBtn.className).toContain("shrink-0");
  expect(nextBtn.parentElement?.className).toContain("flex-wrap");
  expect(helperText.className).toContain("order-last");
});
