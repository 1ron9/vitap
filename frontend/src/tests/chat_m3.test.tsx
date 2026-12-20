// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { AppProvider } from "@/app/state";
import { DataProvider } from "@/data/db";
import { clearSession, establishSession } from "@/features/auth/session";
import { Chat } from "@/screens/Chat";

const user = {
  id: "user-m3-1",
  email: "chat.m3@vitap.vn",
  role: "USER",
  status: "ACTIVE",
  created_at: "2026-12-01T00:00:00Z",
};

const pair = {
  access_token: "access-token-m3",
  refresh_token: "refresh-token-m3",
  token_type: "bearer",
  expires_in: 900,
};

function jsonResponse(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function mountChat() {
  return render(
    <MemoryRouter initialEntries={["/chat"]}>
      <AppProvider>
        <DataProvider>
          <Chat />
        </DataProvider>
      </AppProvider>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  HTMLElement.prototype.scrollTo = vi.fn();
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: query === "(min-width: 1024px)",
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
});

afterEach(() => {
  cleanup();
  clearSession(false);
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("creates a real session, sends PERSONAL & GENERAL messages without invalid keys, and renders citations/context/followups", async () => {
  const recordedBodies: Array<{ url: string; body: Record<string, unknown> }> = [];
  const sessions = [
    {
      id: "sess-old-1",
      title: "Phiên cũ về Paracetamol",
      context_mode: "GENERAL",
      created_at: "2026-12-08T08:00:00Z",
      updated_at: "2026-12-08T08:00:00Z",
    },
  ];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();
      if (url.endsWith("/api/v1/auth/me") && method === "GET") {
        return jsonResponse(user);
      }
      if (init?.body && typeof init.body === "string") {
        recordedBodies.push({ url, body: JSON.parse(init.body) });
      }

      if (url.includes("/api/v1/ai/chat/sessions?") && method === "GET") {
        return jsonResponse({ items: sessions, pagination: { page: 1, page_size: 50, total: 1 } });
      }
      if (url.endsWith("/api/v1/ai/chat/sessions") && method === "POST") {
        return jsonResponse(
          {
            id: "sess-new-1",
            title: "Thuốc trong đơn có tương tác không?",
            context_mode: "PERSONAL",
            created_at: "2026-12-09T09:00:00Z",
            updated_at: "2026-12-09T09:00:00Z",
          },
          201,
        );
      }
      if (url.endsWith("/api/v1/ai/chat/sessions/sess-new-1/messages") && method === "POST") {
        const parsed = JSON.parse(String(init?.body || "{}"));
        const isGeneral = parsed.context_mode_override === "GENERAL";
        return jsonResponse({
          user_message: {
            id: isGeneral ? "u-msg-2" : "u-msg-1",
            session_id: "sess-new-1",
            role: "USER",
            content: parsed.content,
            created_at: "2026-12-09T09:00:01Z",
          },
          assistant_message: {
            id: isGeneral ? "a-msg-2" : "a-msg-1",
            session_id: "sess-new-1",
            role: "ASSISTANT",
            created_at: "2026-12-09T09:00:02Z",
            model_used: "gemini-3.1-flash-lite",
            answer: {
              content: isGeneral
                ? "Paracetamol cần dùng đúng liều khuyến cáo [1]."
                : "Đơn hiện tại có cặp thuốc cần lưu ý theo dõi [1].",
              answer_status: isGeneral ? "PARTIAL" : "ANSWERED",
              warning_level: isGeneral ? "WARNING" : "INFO",
              citations: [
                {
                  citation_id: 1,
                  citation_type: "DRUG_DATABASE",
                  source_title: "Dược thư Quốc gia Việt Nam",
                  source_url: "https://example.org/dtqg",
                  excerpt: "Tránh dùng quá liều khuyến cáo trong ngày.",
                },
              ],
              personal_context_used: isGeneral ? [] : ["ALLERGIES", "ACTIVE_MEDICATIONS"],
              suggested_followups: isGeneral ? [] : ["Có nên uống cách giờ nhau không?"],
              feedback: null,
            },
          },
        });
      }
      if (url.includes("/preferences")) {
        return jsonResponse({ ai_context_available: false });
      }
      return jsonResponse({ items: [], pagination: { page: 1, page_size: 100, total: 0 } });
    }),
  );

  await establishSession(pair);
  const ue = userEvent.setup();
  mountChat();

  await screen.findByText("Phiên cũ về Paracetamol");
  const input = screen.getByLabelText("Nhập câu hỏi");
  await ue.type(input, "Thuốc trong đơn có tương tác không?");
  await ue.click(screen.getByRole("button", { name: "Gửi" }));

  await screen.findByText(/Đơn hiện tại có cặp thuốc cần lưu ý theo dõi/);
  expect(screen.getByText("Dị ứng")).toBeTruthy();
  expect(screen.getByText("Thuốc đang dùng")).toBeTruthy();

  // Open citation drawer from inline [1] button
  await ue.click(screen.getByRole("button", { name: "Nguồn 1: Dược thư Quốc gia Việt Nam" }));
  await screen.findByText("“Tránh dùng quá liều khuyến cáo trong ngày.”");
  expect(screen.getByRole("link", { name: /Xem tài liệu gốc/ }).getAttribute("href")).toBe(
    "https://example.org/dtqg",
  );
  await ue.click(screen.getByRole("button", { name: "Đóng" }));

  // Switch to GENERAL mode and click follow-up suggestion
  await ue.click(screen.getByRole("button", { name: "Tổng quát" }));
  await ue.click(screen.getByRole("button", { name: "Có nên uống cách giờ nhau không?" }));

  await screen.findByText(/Paracetamol cần dùng đúng liều khuyến cáo/);
  expect(screen.getByText(/Nội dung cần lưu ý thận trọng/)).toBeTruthy();

  // Verify exact payloads (no legacy `context` object)
  const msgBodies = recordedBodies.filter((r) => r.url.endsWith("/messages")).map((r) => r.body);
  expect(msgBodies).toEqual([
    { content: "Thuốc trong đơn có tương tác không?", context_mode_override: "PERSONAL" },
    { content: "Có nên uống cách giờ nhau không?", context_mode_override: "GENERAL" },
  ]);
});

it("loads session history on switch, handles EMERGENCY_REDIRECT, and deletes a session", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();
      if (url.endsWith("/api/v1/auth/me") && method === "GET") {
        return jsonResponse(user);
      }

      if (url.includes("/api/v1/ai/chat/sessions?") && method === "GET") {
        return jsonResponse({
          items: [
            {
              id: "sess-emer-1",
              title: "Đau ngực dữ dội",
              context_mode: "PERSONAL",
              created_at: "2026-12-09T07:00:00Z",
              updated_at: "2026-12-09T07:05:00Z",
            },
          ],
          pagination: { page: 1, page_size: 50, total: 1 },
        });
      }
      if (url.includes("/api/v1/ai/chat/sessions/sess-emer-1/messages") && method === "GET") {
        return jsonResponse({
          items: [
            {
              id: "u-emer-1",
              session_id: "sess-emer-1",
              role: "USER",
              content: "Tôi bị đau thắt ngực lan tay trái",
              created_at: "2026-12-09T07:00:00Z",
            },
            {
              id: "a-emer-1",
              session_id: "sess-emer-1",
              role: "ASSISTANT",
              created_at: "2026-12-09T07:00:01Z",
              model_used: "NO_LLM",
              answer: {
                content: "Triệu chứng có dấu hiệu nguy hiểm. Vui lòng gọi 115 ngay lập tức.",
                answer_status: "EMERGENCY_REDIRECT",
                warning_level: "CRITICAL",
                citations: [],
                personal_context_used: [],
                suggested_followups: [],
                feedback: null,
              },
            },
          ],
          pagination: { page: 1, page_size: 100, total: 2 },
        });
      }
      if (url.endsWith("/api/v1/ai/chat/sessions/sess-emer-1") && method === "DELETE") {
        return new Response(null, { status: 204 });
      }
      if (url.includes("/preferences")) {
        return jsonResponse({ ai_context_available: false });
      }
      return jsonResponse({ items: [], pagination: { page: 1, page_size: 100, total: 0 } });
    }),
  );

  await establishSession(pair);
  const ue = userEvent.setup();
  mountChat();

  const sessionBtn = await screen.findByRole("button", { name: /^Đau ngực dữ dội/ });
  await ue.click(sessionBtn);

  await screen.findByText(/Triệu chứng có dấu hiệu nguy hiểm/);
  expect(screen.getByRole("link", { name: /Gọi 115/ }).getAttribute("href")).toBe("tel:115");
  expect((screen.getByLabelText("Nhập câu hỏi") as HTMLTextAreaElement).disabled).toBe(true);

  await ue.click(screen.getByRole("button", { name: "Xóa phiên “Đau ngực dữ dội”" }));
  await waitFor(() => {
    expect(screen.queryByRole("button", { name: /Đau ngực dữ dội/ })).toBeNull();
  });
});

it("shows error without fabricating a mock answer on 429 and supports retry + feedback", async () => {
  let sendCount = 0;
  let feedbackBody: Record<string, unknown> | null = null;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();
      if (url.endsWith("/api/v1/auth/me") && method === "GET") {
        return jsonResponse(user);
      }

      if (url.includes("/api/v1/ai/chat/sessions?") && method === "GET") {
        return jsonResponse({ items: [], pagination: { page: 1, page_size: 50, total: 0 } });
      }
      if (url.endsWith("/api/v1/ai/chat/sessions") && method === "POST") {
        return jsonResponse(
          {
            id: "sess-retry-1",
            title: "Paracetamol uống với rượu được không?",
            context_mode: "PERSONAL",
            created_at: "2026-12-09T09:10:00Z",
            updated_at: "2026-12-09T09:10:00Z",
          },
          201,
        );
      }
      if (url.endsWith("/api/v1/ai/chat/sessions/sess-retry-1/messages") && method === "POST") {
        sendCount += 1;
        if (sendCount === 1) {
          return jsonResponse(
            {
              error: {
                code: "RATE_LIMITED",
                message: "Quá nhiều yêu cầu",
                details: [],
                request_id: "req-1",
              },
            },
            429,
          );
        }
        return jsonResponse({
          user_message: {
            id: "u-ok-1",
            session_id: "sess-retry-1",
            role: "USER",
            content: "Paracetamol uống với rượu được không?",
            created_at: "2026-12-09T09:10:02Z",
          },
          assistant_message: {
            id: "a-ok-1",
            session_id: "sess-retry-1",
            role: "ASSISTANT",
            created_at: "2026-12-09T09:10:03Z",
            model_used: "gemini-3.1-flash-lite",
            answer: {
              content: "Không nên uống rượu khi đang dùng Paracetamol [1].",
              answer_status: "ANSWERED",
              warning_level: "INFO",
              citations: [
                {
                  citation_id: 1,
                  citation_type: "MEDICAL_DOCUMENT",
                  source_title: "MedlinePlus",
                  excerpt: "Rượu làm tăng nguy cơ tổn thương gan với Paracetamol.",
                },
              ],
              personal_context_used: [],
              suggested_followups: [],
              feedback: null,
            },
          },
        });
      }
      if (url.endsWith("/api/v1/ai/chat/messages/a-ok-1/feedback") && method === "POST") {
        feedbackBody = JSON.parse(String(init?.body || "{}"));
        return jsonResponse({
          message_id: "a-ok-1",
          rating: feedbackBody?.rating,
          comment: null,
          updated_at: "2026-12-09T09:10:05Z",
        });
      }
      if (url.includes("/preferences")) {
        return jsonResponse({ ai_context_available: false });
      }
      return jsonResponse({ items: [], pagination: { page: 1, page_size: 100, total: 0 } });
    }),
  );

  await establishSession(pair);
  const ue = userEvent.setup();
  mountChat();

  await ue.type(screen.getByLabelText("Nhập câu hỏi"), "Paracetamol uống với rượu được không?");
  await ue.click(screen.getByRole("button", { name: "Gửi" }));

  // Must show 429 message and NEVER fabricate a mock assistant reply
  await screen.findByText("Bạn gửi tin nhắn quá nhanh, vui lòng thử lại sau ít phút.");
  expect(screen.queryByText(/Thông tin tham khảo từ Dược thư Quốc gia/)).toBeNull();

  // Retry succeeds
  await ue.click(screen.getByRole("button", { name: "Gửi lại" }));
  await screen.findByText(/Không nên uống rượu khi đang dùng Paracetamol/);

  // Submit THUMBS_UP feedback
  const upBtn = screen.getByRole("button", { name: "Hữu ích" });
  await ue.click(upBtn);
  await waitFor(() => {
    expect(feedbackBody).toEqual({ rating: "THUMBS_UP" });
    expect(upBtn.getAttribute("aria-pressed")).toBe("true");
  });
});

it("renders ANSWERED + CRITICAL drug interaction with red warning banner, citations, follow-ups, feedback, and unlocked input", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();
      if (url.endsWith("/api/v1/auth/me") && method === "GET") {
        return jsonResponse(user);
      }
      if (url.includes("/api/v1/ai/chat/sessions?") && method === "GET") {
        return jsonResponse({ items: [], pagination: { page: 1, page_size: 50, total: 0 } });
      }
      if (url.endsWith("/api/v1/ai/chat/sessions") && method === "POST") {
        return jsonResponse(
          {
            id: "sess-ddi-crit",
            title: "Clarithromycin và Simvastatin",
            context_mode: "PERSONAL",
            created_at: "2026-12-09T10:00:00Z",
            updated_at: "2026-12-09T10:00:00Z",
          },
          201,
        );
      }
      if (url.endsWith("/api/v1/ai/chat/sessions/sess-ddi-crit/messages") && method === "POST") {
        return jsonResponse({
          user_message: {
            id: "u-crit-1",
            session_id: "sess-ddi-crit",
            role: "USER",
            content: "Clarithromycin và Simvastatin có uống chung được không?",
            created_at: "2026-12-09T10:00:01Z",
          },
          assistant_message: {
            id: "a-crit-1",
            session_id: "sess-ddi-crit",
            role: "ASSISTANT",
            created_at: "2026-12-09T10:00:02Z",
            model_used: "gemini-3.1-flash-lite",
            answer: {
              content:
                "Clarithromycin làm tăng nồng độ Simvastatin gây nguy cơ tiêu cơ vân mức nghiêm trọng [1].",
              answer_status: "ANSWERED",
              warning_level: "CRITICAL",
              citations: [
                {
                  citation_id: 1,
                  citation_type: "INTERACTION_RULE",
                  source_title: "DDInter / Dược thư QG",
                  excerpt: "Chống chỉ định phối hợp Clarithromycin với Simvastatin.",
                },
              ],
              personal_context_used: ["ACTIVE_MEDICATIONS"],
              suggested_followups: ["Tôi cần báo thông tin gì cho bác sĩ?"],
              feedback: null,
            },
          },
        });
      }
      if (url.includes("/preferences")) {
        return jsonResponse({ ai_context_available: false });
      }
      return jsonResponse({ items: [], pagination: { page: 1, page_size: 100, total: 0 } });
    }),
  );

  await establishSession(pair);
  const ue = userEvent.setup();
  mountChat();

  const textarea = screen.getByLabelText("Nhập câu hỏi") as HTMLTextAreaElement;
  expect(textarea.maxLength).toBe(2000);

  await ue.type(textarea, "Clarithromycin và Simvastatin có uống chung được không?");
  await ue.click(screen.getByRole("button", { name: "Gửi" }));

  await screen.findByText(/Clarithromycin làm tăng nồng độ Simvastatin/);
  expect(screen.getByText(/Cảnh báo mức nghiêm trọng/)).toBeTruthy();
  expect(screen.queryByRole("link", { name: /Gọi 115/ })).toBeNull();
  expect(textarea.disabled).toBe(false);
  expect(screen.getByText("Thuốc đang dùng")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Tôi cần báo thông tin gì cho bác sĩ?" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Hữu ích" })).toBeTruthy();

  await ue.click(screen.getByRole("button", { name: "Nguồn 1: DDInter / Dược thư QG" }));
  await screen.findByText("“Chống chỉ định phối hợp Clarithromycin với Simvastatin.”");
});

it("ignores stale listMessages errors when switching sessions rapidly", async () => {
  let rejectSlowA!: (err: unknown) => void;
  const slowAPromise = new Promise<Response>((_res, rej) => {
    rejectSlowA = rej;
  });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();
      if (url.endsWith("/api/v1/auth/me") && method === "GET") {
        return jsonResponse(user);
      }
      if (url.includes("/api/v1/ai/chat/sessions?") && method === "GET") {
        return jsonResponse({
          items: [
            {
              id: "sess-a",
              title: "Phiên A chậm",
              context_mode: "PERSONAL",
              created_at: "2026-12-09T07:00:00Z",
              updated_at: "2026-12-09T07:05:00Z",
            },
            {
              id: "sess-b",
              title: "Phiên B nhanh",
              context_mode: "GENERAL",
              created_at: "2026-12-09T08:00:00Z",
              updated_at: "2026-12-09T08:05:00Z",
            },
          ],
          pagination: { page: 1, page_size: 50, total: 2 },
        });
      }
      if (url.includes("/api/v1/ai/chat/sessions/sess-a/messages") && method === "GET") {
        return slowAPromise;
      }
      if (url.includes("/api/v1/ai/chat/sessions/sess-b/messages") && method === "GET") {
        return jsonResponse({
          items: [
            {
              id: "u-b-1",
              session_id: "sess-b",
              role: "USER",
              content: "Nội dung phiên B",
              created_at: "2026-12-09T08:00:00Z",
            },
          ],
          pagination: { page: 1, page_size: 100, total: 1 },
        });
      }
      if (url.includes("/preferences")) {
        return jsonResponse({ ai_context_available: false });
      }
      return jsonResponse({ items: [], pagination: { page: 1, page_size: 100, total: 0 } });
    }),
  );

  await establishSession(pair);
  const ue = userEvent.setup();
  mountChat();

  const btnA = await screen.findByRole("button", { name: /^Phiên A chậm/ });
  const btnB = await screen.findByRole("button", { name: /^Phiên B nhanh/ });

  await ue.click(btnA);
  await ue.click(btnB);
  await screen.findByText("Nội dung phiên B");

  // Stale request A fails late — must not show errorBanner on session B
  rejectSlowA(new Error("Network A failed"));
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("renders a new-conversation button when EMERGENCY_REDIRECT locks the session and keeps the emergency session locked when reopened", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();
      if (url.endsWith("/api/v1/auth/me") && method === "GET") {
        return jsonResponse(user);
      }
      if (url.includes("/api/v1/ai/chat/sessions?") && method === "GET") {
        return jsonResponse({ items: [], pagination: { page: 1, page_size: 50, total: 0 } });
      }
      if (url.endsWith("/api/v1/ai/chat/sessions") && method === "POST") {
        return jsonResponse(
          {
            id: "sess-emer-new",
            title: "Khó thở đột ngột",
            context_mode: "PERSONAL",
            created_at: "2026-12-09T09:30:00Z",
            updated_at: "2026-12-09T09:30:00Z",
          },
          201,
        );
      }
      if (url.endsWith("/api/v1/ai/chat/sessions/sess-emer-new/messages") && method === "POST") {
        return jsonResponse({
          user_message: {
            id: "u-emer-new",
            session_id: "sess-emer-new",
            role: "USER",
            content: "Tôi bị khó thở đột ngột và đau ngực",
            created_at: "2026-12-09T09:30:01Z",
          },
          assistant_message: {
            id: "a-emer-new",
            session_id: "sess-emer-new",
            role: "ASSISTANT",
            created_at: "2026-12-09T09:30:02Z",
            model_used: "NO_LLM",
            answer: {
              content: "Triệu chứng có dấu hiệu nguy hiểm. Vui lòng gọi 115 ngay.",
              answer_status: "EMERGENCY_REDIRECT",
              warning_level: "CRITICAL",
              citations: [],
              personal_context_used: [],
              suggested_followups: [],
              feedback: null,
            },
          },
        });
      }
      if (url.includes("/preferences")) {
        return jsonResponse({ ai_context_available: false });
      }
      return jsonResponse({ items: [], pagination: { page: 1, page_size: 100, total: 0 } });
    }),
  );

  await establishSession(pair);
  const ue = userEvent.setup();
  mountChat();

  const textarea = screen.getByLabelText("Nhập câu hỏi") as HTMLTextAreaElement;
  await ue.type(textarea, "Tôi bị khó thở đột ngột và đau ngực");
  await ue.click(screen.getByRole("button", { name: "Gửi" }));

  await screen.findByText(/Triệu chứng có dấu hiệu nguy hiểm/);
  expect(textarea.disabled).toBe(true);

  const newChatCta = screen.getByRole("button", { name: /Bắt đầu cuộc trò chuyện mới/i });
  await ue.click(newChatCta);

  expect((screen.getByLabelText("Nhập câu hỏi") as HTMLTextAreaElement).disabled).toBe(false);

  const prevSessionBtn = await screen.findByRole("button", { name: /^Khó thở đột ngột/ });
  await ue.click(prevSessionBtn);
  expect((screen.getByLabelText("Nhập câu hỏi") as HTMLTextAreaElement).disabled).toBe(true);
});

it("auto-resizes chat textarea on multiline input and resets height after send", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method || "GET").toUpperCase();
      if (url.endsWith("/api/v1/auth/me") && method === "GET") {
        return jsonResponse(user);
      }
      if (url.includes("/api/v1/ai/chat/sessions?") && method === "GET") {
        return jsonResponse({ items: [], pagination: { page: 1, page_size: 50, total: 0 } });
      }
      if (url.endsWith("/api/v1/ai/chat/sessions") && method === "POST") {
        return jsonResponse(
          {
            id: "sess-resize-1",
            title: "Câu hỏi nhiều dòng",
            context_mode: "PERSONAL",
            created_at: "2026-12-09T09:40:00Z",
            updated_at: "2026-12-09T09:40:00Z",
          },
          201,
        );
      }
      if (url.endsWith("/api/v1/ai/chat/sessions/sess-resize-1/messages") && method === "POST") {
        return jsonResponse({
          user_message: {
            id: "u-res-1",
            session_id: "sess-resize-1",
            role: "USER",
            content: "Dòng 1\nDòng 2\nDòng 3",
            created_at: "2026-12-09T09:40:01Z",
          },
          assistant_message: {
            id: "a-res-1",
            session_id: "sess-resize-1",
            role: "ASSISTANT",
            created_at: "2026-12-09T09:40:02Z",
            model_used: "gemini-3.1-flash-lite",
            answer: {
              content: "Đã nhận câu hỏi nhiều dòng.",
              answer_status: "ANSWERED",
              warning_level: "INFO",
              citations: [],
              personal_context_used: [],
              suggested_followups: [],
              feedback: null,
            },
          },
        });
      }
      if (url.includes("/preferences")) {
        return jsonResponse({ ai_context_available: false });
      }
      return jsonResponse({ items: [], pagination: { page: 1, page_size: 100, total: 0 } });
    }),
  );

  await establishSession(pair);
  const ue = userEvent.setup();
  mountChat();

  const textarea = screen.getByLabelText("Nhập câu hỏi") as HTMLTextAreaElement;
  let mockScrollHeight = 96;
  Object.defineProperty(textarea, "scrollHeight", {
    configurable: true,
    get: () => (textarea.value ? mockScrollHeight : 40),
  });

  await ue.type(textarea, "Dòng 1{Shift>}{Enter}{/Shift}Dòng 2{Shift>}{Enter}{/Shift}Dòng 3");
  expect(textarea.style.height).toBe("96px");

  mockScrollHeight = 240;
  await ue.type(textarea, "{Shift>}{Enter}{/Shift}Dòng 4");
  expect(textarea.style.height).toBe("128px");

  await ue.click(screen.getByRole("button", { name: "Gửi" }));
  await screen.findByText("Đã nhận câu hỏi nhiều dòng.");
  expect(textarea.style.height).toBe("auto");
});
