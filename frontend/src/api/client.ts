import {
  api,
  rawApi,
  getCredentials,
  type ErrorEnvelope,
  type Identity,
  mockMode,
  setCredentials,
  type TokenPair,
} from "@/shared/api";
import { CHAT_SESSIONS } from "@/data/db";
import {
  clearSession,
  establishSession,
  establishMockSession,
  establishGuestSession,
  refreshSession,
} from "@/features/auth/session";

export type { Identity, TokenPair, ErrorEnvelope };
export { mockMode, setCredentials };

export interface LoginPayload {
  email: string;
  password: string;
}

export interface RegisterPayload {
  email: string;
  password: string;
  full_name: string;
  consent?: {
    is_accepted: boolean;
    version: string;
    scope: string;
  };
}

export interface GuestSessionPayload {
  consent_accepted?: boolean;
  consent_version?: string;
}

export interface GuestSessionResponse {
  id: string;
  guest_token: string;
  consent_accepted: boolean;
  consent_version: string;
  created_at: string;
  expires_at: string;
}

export type ContextMode = "PERSONAL" | "GENERAL";
export type AnswerStatus =
  | "ANSWERED"
  | "PARTIAL"
  | "INSUFFICIENT_EVIDENCE"
  | "CONFLICTING_EVIDENCE"
  | "NEEDS_CLINICIAN"
  | "EMERGENCY_REDIRECT"
  | "OUT_OF_SCOPE";
export type WarningLevel = "INFO" | "WARNING" | "CRITICAL";
export type FeedbackRating = "THUMBS_UP" | "THUMBS_DOWN";
export type CitationType =
  | "MEDICAL_DOCUMENT"
  | "DRUG_DATABASE"
  | "INTERACTION_RULE"
  | "PERSONAL_PROFILE";

export interface ChatPagination {
  page: number;
  page_size: number;
  total: number;
}

export interface ChatSession {
  id: string;
  title: string | null;
  context_mode: ContextMode;
  created_at: string;
  updated_at: string;
}

export interface ChatSessionList {
  items: ChatSession[];
  pagination: ChatPagination;
}

export interface ChatCitation {
  citation_id: number;
  citation_type: CitationType;
  document_id?: string | null;
  chunk_id?: string | null;
  drug_id?: string | null;
  source_title?: string | null;
  source_url?: string | null;
  excerpt?: string | null;
}

export interface FeedbackSummary {
  rating: FeedbackRating;
  comment?: string | null;
  updated_at?: string | null;
}

export interface ChatAnswer {
  content: string;
  answer_status: AnswerStatus;
  warning_level: WarningLevel;
  citations: ChatCitation[];
  personal_context_used: string[];
  suggested_followups: string[];
  feedback?: FeedbackSummary | null;
}

export interface ChatUserMessage {
  id: string;
  session_id: string;
  role: "USER";
  content: string;
  created_at: string;
}

export interface ChatAssistantMessage {
  id: string;
  session_id: string;
  role: "ASSISTANT";
  created_at: string;
  model_used?: string | null;
  answer: ChatAnswer;
}

export type ChatMessageItem = ChatUserMessage | ChatAssistantMessage;

export interface ChatMessageList {
  items: ChatMessageItem[];
  pagination: ChatPagination;
}

export interface SessionCreatePayload {
  title?: string | null;
  context_mode: ContextMode;
}

export interface SendMessagePayload {
  content: string;
  context_mode_override?: ContextMode | null;
}

export interface SendMessageResponse {
  user_message: ChatUserMessage;
  assistant_message: ChatAssistantMessage;
}

export interface FeedbackResponse {
  message_id: string;
  rating: FeedbackRating;
  comment?: string | null;
  updated_at: string;
}

const MOCK_IDENTITY: Identity = {
  id: "usr_mock_001",
  email: "minhanh@gmail.com",
  role: "USER",
  status: "ACTIVE",
  created_at: new Date("2026-01-01T00:00:00Z").toISOString(),
};

const MOCK_TOKEN_PAIR: TokenPair = {
  access_token: "mock_jwt_access_token",
  refresh_token: "mock_opaque_refresh_token",
  token_type: "bearer",
  expires_in: 3600,
};

export function clearSessionUserEmail() {
  if (typeof window !== "undefined") {
    localStorage.removeItem("vitap-user-email");
    window.dispatchEvent(new Event("vitap-auth-change"));
  }
}

export const authApi = {
  async login(payload: LoginPayload): Promise<TokenPair> {
    if (mockMode) {
      establishMockSession(payload.email);
      return MOCK_TOKEN_PAIR;
    }
    const res = await api<TokenPair>("/auth/login", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    await establishSession(res);
    return res;
  },

  async register(payload: RegisterPayload): Promise<Identity> {
    if (mockMode) {
      establishMockSession(payload.email);
      return { ...MOCK_IDENTITY, email: payload.email };
    }
    const res = await api<Identity>("/auth/register", {
      method: "POST",
      body: JSON.stringify({
        email: payload.email,
        password: payload.password,
        full_name: payload.full_name,
        consent: payload.consent ?? {
          is_accepted: true,
          version: "health-ai-v1",
          scope: "HEALTH_DATA_AND_AI_PROCESSING",
        },
      }),
    });
    // Auto-login to obtain real token pair for the newly registered account
    const loginRes = await api<TokenPair>("/auth/login", {
      method: "POST",
      body: JSON.stringify({ email: payload.email, password: payload.password }),
    });
    await establishSession(loginRes);
    return res;
  },

  async guestSession(payload?: GuestSessionPayload): Promise<GuestSessionResponse> {
    const mockGuest: GuestSessionResponse = {
      id: "gst_mock_001",
      guest_token: "mock_guest_token_abc123",
      consent_accepted: true,
      consent_version: "guest-processing-v1",
      created_at: new Date().toISOString(),
      expires_at: new Date(Date.now() + 24 * 3600 * 1000).toISOString(),
    };
    if (mockMode) {
      establishGuestSession(mockGuest.guest_token);
      return mockGuest;
    }
    const res = await api<GuestSessionResponse>("/guest-sessions", {
      method: "POST",
      body: JSON.stringify({
        consent_accepted: payload?.consent_accepted ?? true,
        consent_version: payload?.consent_version ?? "guest-processing-v1",
      }),
    });
    establishGuestSession(res.guest_token);
    return res;
  },

  async getMe(): Promise<Identity> {
    if (mockMode) return MOCK_IDENTITY;
    return await api<Identity>("/auth/me");
  },

  async refresh(refreshToken?: string): Promise<TokenPair> {
    const token =
      refreshToken ||
      (typeof window !== "undefined" ? localStorage.getItem("vitap-refresh-token") : null);
    if (!token) throw new Error("NO_REFRESH_TOKEN");
    if (mockMode) {
      setCredentials({ access: MOCK_TOKEN_PAIR.access_token });
      return MOCK_TOKEN_PAIR;
    }
    return await refreshSession();
  },

  async logout(refreshToken?: string): Promise<void> {
    const token =
      refreshToken ||
      (typeof window !== "undefined" ? localStorage.getItem("vitap-refresh-token") : null);
    const access = getCredentials().access;
    clearSession();
    if (!mockMode && token) {
      try {
        await rawApi(
          "/auth/logout",
          {
            method: "POST",
            headers: access ? { Authorization: `Bearer ${access}` } : {},
            body: JSON.stringify({ refresh_token: token }),
          },
          false,
        );
      } catch (err) {
        console.warn("[VitaP API] Logout warning ignored:", err);
      }
    }
  },
};

export const chatApi = {
  async listSessions(page = 1, pageSize = 50): Promise<ChatSessionList> {
    if (mockMode) {
      const items: ChatSession[] = CHAT_SESSIONS.map((s) => ({
        id: s.id,
        title: s.title,
        context_mode: "PERSONAL",
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      }));
      return { items, pagination: { page, page_size: pageSize, total: items.length } };
    }
    return await api<ChatSessionList>(`/ai/chat/sessions?page=${page}&page_size=${pageSize}`);
  },

  async createSession(payload: SessionCreatePayload): Promise<ChatSession> {
    if (mockMode) {
      const now = new Date().toISOString();
      return {
        id: `s_${Date.now()}`,
        title: payload.title ?? null,
        context_mode: payload.context_mode,
        created_at: now,
        updated_at: now,
      };
    }
    return await api<ChatSession>("/ai/chat/sessions", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  async listMessages(sessionId: string, page = 1, pageSize = 100): Promise<ChatMessageList> {
    if (mockMode) {
      return { items: [], pagination: { page, page_size: pageSize, total: 0 } };
    }
    return await api<ChatMessageList>(
      `/ai/chat/sessions/${sessionId}/messages?page=${page}&page_size=${pageSize}`,
    );
  },

  async sendMessage(sessionId: string, payload: SendMessagePayload): Promise<SendMessageResponse> {
    if (mockMode) {
      const now = new Date().toISOString();
      return {
        user_message: {
          id: `u_${Date.now()}`,
          session_id: sessionId,
          role: "USER",
          content: payload.content,
          created_at: now,
        },
        assistant_message: {
          id: `a_${Date.now()}`,
          session_id: sessionId,
          role: "ASSISTANT",
          created_at: now,
          model_used: "mock-ai",
          answer: {
            content: `Thông tin tham khảo về câu hỏi: "${payload.content}" [1]. Vui lòng tham khảo ý kiến bác sĩ hoặc dược sĩ trước khi thay đổi liều dùng hoặc kết hợp thuốc.`,
            answer_status: "ANSWERED",
            warning_level: "INFO",
            citations: [
              {
                citation_id: 1,
                citation_type: "DRUG_DATABASE",
                source_title: "Dược thư Quốc gia Việt Nam",
                excerpt: "Thông tin tham khảo từ Dược thư Quốc gia.",
              },
            ],
            personal_context_used: payload.context_mode_override === "GENERAL" ? [] : ["ACTIVE_MEDICATIONS"],
            suggested_followups: ["Các thuốc đang dùng có tương tác nào cần lưu ý không?"],
            feedback: null,
          },
        },
      };
    }
    return await api<SendMessageResponse>(`/ai/chat/sessions/${sessionId}/messages`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  async deleteSession(sessionId: string): Promise<void> {
    if (mockMode) return;
    await api<void>(`/ai/chat/sessions/${sessionId}`, { method: "DELETE" });
  },

  async submitFeedback(
    messageId: string,
    rating: FeedbackRating,
    comment?: string | null,
  ): Promise<FeedbackResponse> {
    if (mockMode) {
      return {
        message_id: messageId,
        rating,
        comment: comment ?? null,
        updated_at: new Date().toISOString(),
      };
    }
    return await api<FeedbackResponse>(`/ai/chat/messages/${messageId}/feedback`, {
      method: "POST",
      body: JSON.stringify(comment !== undefined ? { rating, comment } : { rating }),
    });
  },
};
