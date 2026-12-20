import { useEffect, useId, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowUp,
  Check,
  CircleHelp,
  ExternalLink,
  Info,
  Lock,
  MessageSquareText,
  PanelLeftClose,
  PanelLeftOpen,
  Phone,
  Plus,
  RefreshCw,
  Siren,
  ThumbsDown,
  ThumbsUp,
  Trash2,
  X,
} from "lucide-react";
import { useApp } from "@/app/state";
import {
  chatApi,
  type AnswerStatus,
  type ChatCitation,
  type ChatMessageItem,
  type ChatSession,
  type ContextMode,
  type FeedbackRating,
  type WarningLevel,
} from "@/api/client";
import { Mark } from "@/components/brand";
import { Button, Card, IconButton, Modal } from "@/components/ui";
import {
  fmtDayMonth,
  pairsOf,
  type Prescription,
  severeInteractions,
  useData,
  type UserProfileData,
} from "@/data/db";
import { usePersonalContext } from "@/features/health/compatibility";
import { DRUG_INFO, lookupPair, type Pair, SOURCES } from "@/data/drugs";
import { cn } from "@/lib/cn";
import { ApiError, mockMode } from "@/shared/api";

type MsgPart = string | { cite: number };

type Msg =
  | { id: string; kind: "user"; text: string; failed?: boolean; errorMsg?: string }
  | {
      id: string;
      kind: "assistant";
      parts: MsgPart[];
      citations: ChatCitation[];
      warningLevel: WarningLevel;
      answerStatus: AnswerStatus;
      personalContextUsed: string[];
      suggestedFollowups: string[];
      feedback: FeedbackRating | null;
      isMockLocal?: boolean;
    }
  | { id: string; kind: "refusal" | "insufficient" | "emergency"; text?: string };

type Session = {
  id: string;
  title: string;
  contextMode: ContextMode;
  group: "today" | "week" | "older";
  date: string;
  loaded: boolean;
  msgs: Msg[];
};

const CONTEXT_MODES: { mode: ContextMode; label: string; hint: string }[] = [
  {
    mode: "PERSONAL",
    label: "Cá nhân",
    hint: "Dùng hồ sơ bệnh nền, dị ứng & đơn thuốc đã lưu",
  },
  {
    mode: "GENERAL",
    label: "Tổng quát",
    hint: "Hỏi đáp y khoa chung, không dùng dữ liệu cá nhân",
  },
];

const PERSONAL_CONTEXT_LABELS: Record<string, string> = {
  HEALTH_PROFILE: "Hồ sơ sức khỏe",
  HEALTH_CONDITIONS: "Bệnh nền",
  ALLERGIES: "Dị ứng",
  ACTIVE_MEDICATIONS: "Thuốc đang dùng",
  RECENT_VITALS: "Chỉ số sinh hiệu",
};

const CITATION_TYPE_LABELS: Record<string, string> = {
  MEDICAL_DOCUMENT: "Tài liệu y khoa",
  DRUG_DATABASE: "Cơ sở dữ liệu thuốc",
  INTERACTION_RULE: "Quy tắc tương tác thuốc",
  PERSONAL_PROFILE: "Hồ sơ cá nhân",
};

const GROUP_LABEL: Record<Session["group"], string> = {
  today: "Hôm nay",
  week: "7 ngày qua",
  older: "Cũ hơn",
};

function parseCitationParts(content: string): MsgPart[] {
  const parts: MsgPart[] = [];
  const rx = /\[(\d+)\]/g;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = rx.exec(content)) !== null) {
    if (m.index > last) parts.push(content.slice(last, m.index));
    parts.push({ cite: Number(m[1]) });
    last = rx.lastIndex;
  }
  if (last < content.length) parts.push(content.slice(last));
  return parts.length ? parts : [content];
}

function isSafeHttpUrl(url?: string | null): url is string {
  return Boolean(url && /^https?:\/\//i.test(url.trim()));
}

function formatSessionGroup(iso: string): { group: Session["group"]; date: string } {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return { group: "today", date: "" };
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const diffDays = Math.floor((startOfToday - parsed.getTime()) / 86_400_000);
  if (parsed.getTime() >= startOfToday) {
    return {
      group: "today",
      date: parsed.toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" }),
    };
  }
  const date = parsed.toLocaleDateString("vi-VN", { day: "2-digit", month: "2-digit" });
  return { group: diffDays < 7 ? "week" : "older", date };
}

function toUiSession(s: ChatSession, loaded = false, msgs: Msg[] = []): Session {
  const { group, date } = formatSessionGroup(s.updated_at || s.created_at);
  return {
    id: s.id,
    title: s.title?.trim() || "Cuộc trò chuyện",
    contextMode: s.context_mode ?? "PERSONAL",
    group,
    date,
    loaded,
    msgs,
  };
}

function mapBackendMessage(item: ChatMessageItem): Msg {
  if (item.role === "USER") {
    return { id: item.id, kind: "user", text: item.content };
  }
  const ans = item.answer;
  if (ans.answer_status === "EMERGENCY_REDIRECT") {
    return { id: item.id, kind: "emergency", text: ans.content };
  }
  if (ans.answer_status === "NEEDS_CLINICIAN" || ans.answer_status === "OUT_OF_SCOPE") {
    return { id: item.id, kind: "refusal", text: ans.content };
  }
  if (ans.answer_status === "INSUFFICIENT_EVIDENCE") {
    return { id: item.id, kind: "insufficient", text: ans.content };
  }
  return {
    id: item.id,
    kind: "assistant",
    parts: parseCitationParts(ans.content),
    citations: ans.citations ?? [],
    warningLevel: ans.warning_level,
    answerStatus: ans.answer_status,
    personalContextUsed: ans.personal_context_used ?? [],
    suggestedFollowups: ans.suggested_followups ?? [],
    feedback: ans.feedback?.rating ?? null,
  };
}

function mapApiErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 429) return "Bạn gửi tin nhắn quá nhanh, vui lòng thử lại sau ít phút.";
    if (err.status === 403) return "Tài khoản chưa bật đồng thuận xử lý dữ liệu AI.";
    if (err.status === 401) return "Phiên đăng nhập đã hết hạn, vui lòng đăng nhập lại.";
    if (err.message) return err.message;
  }
  return "Không gửi được. Tin nhắn của bạn vẫn được giữ.";
}

function sourceIdsToCitations(ids: string[]): ChatCitation[] {
  return ids.map((sid, idx) => {
    const src = SOURCES[sid];
    return {
      citation_id: idx + 1,
      citation_type: "DRUG_DATABASE",
      source_title: src ? `${src.title} (${src.version})` : sid,
      excerpt: src?.excerpt ?? null,
    };
  });
}

function generateMockAssistantResponse(
  question: string,
  prescriptions: Prescription[],
  _profile: UserProfileData,
  mode: ContextMode,
): Msg {
  const q = question.toLowerCase().trim();
  const id = `m${Date.now()}`;

  if (
    /khó thở|sưng môi|sưng mặt|ngất|co giật|đau ngực|tức ngực|sốc phản vệ|nôn ra máu|bầm tím diện rộng/.test(
      q,
    )
  ) {
    return { id, kind: "emergency" };
  }

  if (
    /ngừng thuốc|bỏ thuốc|đổi liều|giảm liều|tăng liều|uống nửa viên|bớt thuốc|chẩn đoán|tôi có bị bệnh|tôi mắc bệnh/.test(
      q,
    )
  ) {
    return { id, kind: "refusal" };
  }

  if (/đơn|thuốc trong đơn|đơn của tôi|toa thuốc|đang uống/.test(q)) {
    if (mode === "GENERAL") {
      return {
        id,
        kind: "assistant",
        citations: sourceIdsToCitations(["dtqg"]),
        warningLevel: "INFO",
        answerStatus: "ANSWERED",
        personalContextUsed: [],
        suggestedFollowups: [],
        feedback: null,
        isMockLocal: true,
        parts: [
          'Bạn đang chọn chế độ "Tổng quát (GENERAL)". Hãy chuyển sang chế độ "Cá nhân" để trợ lý đọc đơn thuốc đã lưu của bạn.',
        ],
      };
    }

    if (!prescriptions || prescriptions.length === 0) {
      return {
        id,
        kind: "assistant",
        citations: sourceIdsToCitations(["dtqg"]),
        warningLevel: "INFO",
        answerStatus: "ANSWERED",
        personalContextUsed: ["ACTIVE_MEDICATIONS"],
        suggestedFollowups: [],
        feedback: null,
        isMockLocal: true,
        parts: [
          "Hiện tại tài khoản của bạn chưa có đơn thuốc nào được lưu.\n\nBạn có thể chụp ảnh hoặc nhập tay đơn thuốc ở mục Kiểm tra thuốc để tôi có thể phân tích chi tiết công dụng và tương tác thuốc nhé!",
        ],
      };
    }

    const rx = prescriptions[0];
    const dateStr = fmtDayMonth(rx.date);
    const placeStr = rx.place ? ` tại ${rx.place}` : "";
    const drugLines = rx.drugs.map((d) => {
      const info = DRUG_INFO[d.name];
      const uses = info ? info.uses : "Thuốc dùng theo chỉ định của bác sĩ điều trị.";
      return `• **${d.name}**${d.strength ? ` (${d.strength})` : ""}: ${uses}`;
    });

    const pairs = pairsOf(rx.drugs);
    const severePairs = pairs.filter(
      (p: Pair) =>
        p.status === "INTERACTION_FOUND" && (p.severity === "major" || p.severity === "moderate"),
    );
    let alertMsg = "";
    if (severePairs.length > 0) {
      const p = severePairs[0];
      alertMsg = `\n\n⚠️ **Lưu ý tương tác**: Ghi nhận tương tác giữa **${p.a}** và **${p.b}** (${p.plain || p.text}). Bạn nên lưu ý báo cho bác sĩ điều trị.`;
    }

    return {
      id,
      kind: "assistant",
      citations: sourceIdsToCitations(["dtqg", "stockley"]),
      warningLevel: severePairs.length > 0 ? "WARNING" : "INFO",
      answerStatus: "ANSWERED",
      personalContextUsed: ["ACTIVE_MEDICATIONS"],
      suggestedFollowups: [],
      feedback: null,
      isMockLocal: true,
      parts: [
        `Trong đơn thuốc ngày ${dateStr}${placeStr}, bạn có ${rx.drugs.length} thuốc:\n\n` +
          drugLines.join("\n") +
          alertMsg +
          `\n\n*Lưu ý: Luôn tuân thủ đúng liều lượng bác sĩ kê đơn. Không tự ý ngưng hoặc thay đổi liều dùng.*`,
      ],
    };
  }

  if (/tương tác|uống cùng|uống chung|uống kèm|kết hợp/.test(q)) {
    const matched = Object.keys(DRUG_INFO).filter((name) => q.includes(name.toLowerCase()));
    if (matched.length >= 2) {
      const [d1, d2] = matched;
      const pair = lookupPair(d1, d2, false);
      if (pair.status === "INTERACTION_FOUND") {
        const sevVi =
          pair.severity === "major"
            ? "nghiêm trọng"
            : pair.severity === "moderate"
              ? "trung bình"
              : "nhẹ";
        return {
          id,
          kind: "assistant",
          citations: sourceIdsToCitations(pair.sources || ["dtqg", "stockley"]),
          warningLevel: "WARNING",
          answerStatus: "ANSWERED",
          personalContextUsed: [],
          suggestedFollowups: [],
          feedback: null,
          isMockLocal: true,
          parts: [
            `Giữa **${pair.a}** và **${pair.b}** có ghi nhận tương tác mức **${sevVi}** `,
            { cite: 1 },
            `:\n\n${pair.text}\n\n${pair.plain ? `Khuyến cáo: ${pair.plain}` : ""}\n\nHãy tham khảo ý kiến bác sĩ hoặc dược sĩ trước khi phối hợp hai thuốc này để được hướng dẫn thời gian uống thích hợp.`,
          ],
        };
      }
      return {
        id,
        kind: "assistant",
        citations: sourceIdsToCitations(pair.sources || ["bnf"]),
        warningLevel: "INFO",
        answerStatus: "ANSWERED",
        personalContextUsed: [],
        suggestedFollowups: [],
        feedback: null,
        isMockLocal: true,
        parts: [
          `Theo Dược thư Quốc gia và các nguồn tham khảo y khoa, hiện chưa ghi nhận tương tác có ý nghĩa lâm sàng đáng kể giữa **${pair.a}** và **${pair.b}** `,
          { cite: 1 },
          `.\n\nBạn vẫn nên duy trì uống thuốc theo đúng chỉ dẫn của bác sĩ điều trị.`,
        ],
      };
    }
  }

  const singleMatch = Object.keys(DRUG_INFO).find((name) => q.includes(name.toLowerCase()));
  if (singleMatch) {
    const info = DRUG_INFO[singleMatch];
    return {
      id,
      kind: "assistant",
      citations: sourceIdsToCitations([info.source || "dtqg"]),
      warningLevel: "INFO",
      answerStatus: "ANSWERED",
      personalContextUsed: [],
      suggestedFollowups: [],
      feedback: null,
      isMockLocal: true,
      parts: [
        `**${singleMatch}** (hoạt chất: *${info.ingredient}*):\n\n` +
          `• **Công dụng**: ${info.uses}\n` +
          `• **Nguồn tham khảo**: `,
        { cite: 1 },
        `\n\n*Khuyến cáo*: Uống thuốc với nước lọc, đúng giờ quy định và không tự ý thay đổi cách dùng đã được bác sĩ dặn dò.`,
      ],
    };
  }

  if (/boganic|actiso|men vi sinh|thảo dược|thuốc nam|thực phẩm chức năng/.test(q)) {
    return { id, kind: "insufficient" };
  }

  return {
    id,
    kind: "assistant",
    citations: sourceIdsToCitations(["dtqg", "bnf"]),
    warningLevel: "INFO",
    answerStatus: "ANSWERED",
    personalContextUsed: [],
    suggestedFollowups: [],
    feedback: null,
    isMockLocal: true,
    parts: [
      `Cảm ơn câu hỏi của bạn. Theo hướng dẫn từ Dược thư Quốc gia Việt Nam `,
      { cite: 1 },
      `: việc sử dụng thuốc cần đúng chỉ định, đúng thời điểm và đủ liệu trình.\n\nNếu bạn muốn kiểm tra công dụng hoặc tương tác cụ thể của các thuốc đang dùng, bạn có thể gõ trực tiếp tên thuốc (ví dụ "Amlodipin và Simvastatin có uống chung được không?") hoặc tải đơn thuốc lên ở mục Kiểm tra thuốc nhé.`,
    ],
  };
}

export function Chat() {
  const { isGuest, openAuth } = useApp();
  if (isGuest)
    return (
      <div className="flex min-h-[70dvh] items-center justify-center px-4">
        <div className="w-full max-w-md rounded-2xl border border-brand-100 bg-brand-50 p-8 text-center">
          <div className="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-xl bg-surface text-brand-fg">
            <Lock size={22} aria-hidden />
          </div>
          <h1 className="text-lg font-semibold text-ink-900">
            Đăng nhập để trò chuyện với trợ lý AI
          </h1>
          <p className="mt-1.5 text-sm text-ink-600">
            Trợ lý trả lời dựa trên đơn thuốc đã lưu và hồ sơ sức khỏe của bạn, luôn kèm nguồn dẫn.
          </p>
          <Button
            className="mt-5"
            onClick={() =>
              openAuth({
                variant: "guestGate",
                gate: "Đăng ký để trò chuyện với trợ lý AI về đơn thuốc của bạn",
              })
            }
          >
            Đăng nhập / Đăng ký
          </Button>
        </div>
      </div>
    );
  return <ChatInner />;
}

function getSessionStorageKey(email: string | null): string {
  return email ? `vitap-chat-sessions-${email}` : "vitap-chat-sessions-guest";
}

function loadSavedSessions(email: string | null): Session[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = localStorage.getItem(getSessionStorageKey(email));
    if (!raw) return [];
    const parsed = JSON.parse(raw) as Session[];
    return Array.isArray(parsed)
      ? parsed.map((s) => ({ ...s, contextMode: s.contextMode ?? "PERSONAL", loaded: true }))
      : [];
  } catch {
    return [];
  }
}

function persistSessions(email: string | null, list: Session[]) {
  if (typeof window === "undefined" || !mockMode) return;
  try {
    localStorage.setItem(getSessionStorageKey(email), JSON.stringify(list));
  } catch {}
}

const isDesktop = () =>
  (typeof window !== "undefined" && window.matchMedia?.("(min-width: 1024px)").matches) || false;

/** Text to prefill in the input of the next new session (set by other screens before navigating here). */
let pendingDraft = "";
export function setChatDraft(text: string) {
  pendingDraft = text;
}

function ChatInner() {
  const { rxStatus, prescriptions, profile: legacyProfile, currentUserEmail } = useData();
  const personal = usePersonalContext(legacyProfile);
  const profile = personal.profile;
  const alerts = severeInteractions(rxStatus, prescriptions);
  const severePrompt =
    alerts.length > 0
      ? `Giải thích cảnh báo tương tác trong đơn ${fmtDayMonth(alerts[0].rx.date)}`
      : null;
  const suggestions =
    prescriptions.length > 0
      ? severePrompt
        ? [
            severePrompt,
            "Thuốc trong đơn của tôi dùng để làm gì?",
            "Các thuốc này uống cùng nhau cần lưu ý gì?",
          ]
        : ["Thuốc trong đơn của tôi dùng để làm gì?", "Các thuốc này uống cùng nhau cần lưu ý gì?"]
      : [
          "Lưu ý khi sử dụng thuốc hạ huyết áp",
          "Thuốc giảm đau Paracetamol dùng thế nào cho an toàn?",
          "Dấu hiệu tương tác thuốc thường gặp là gì?",
        ];

  const [sessions, setSessions] = useState<Session[]>(() =>
    mockMode ? loadSavedSessions(currentUserEmail) : [],
  );
  const [activeId, setActiveId] = useState<string>("new");
  const [contextMode, setContextMode] = useState<ContextMode>("PERSONAL");
  const [typingId, setTypingId] = useState<string | null>(null);
  const [loadingSessions, setLoadingSessions] = useState<boolean>(!mockMode);
  const [loadingMessages, setLoadingMessages] = useState<boolean>(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [feedbackPending, setFeedbackPending] = useState<Record<string, boolean>>({});
  const [deletingIds, setDeletingIds] = useState<Record<string, boolean>>({});
  const [text, setText] = useState(() => pendingDraft);
  const [drawer, setDrawer] = useState<{ citations: ChatCitation[]; focus: number } | null>(null);
  const [sidebar, setSidebar] = useState(true);
  const [mobileList, setMobileList] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const openReqRef = useRef(0);
  const activeIdRef = useRef(activeId);
  activeIdRef.current = activeId;

  const active = sessions.find((x) => x.id === activeId);
  const msgs = active?.msgs ?? [];
  const typing = typingId === activeId;
  const paused = msgs.some((m) => m.kind === "emergency");
  const lastMsg = msgs.length > 0 ? msgs[msgs.length - 1] : null;
  const followups =
    !paused && !typing && lastMsg?.kind === "assistant" ? lastMsg.suggestedFollowups : [];

  const updateSession = (sid: string, fn: (s: Session) => Session) => {
    setSessions((list) => {
      const next = list.map((s) => (s.id === sid ? fn(s) : s));
      persistSessions(currentUserEmail, next);
      return next;
    });
  };

  useEffect(() => {
    if (!pendingDraft) return;
    setText(pendingDraft);
    pendingDraft = "";
    const el = inputRef.current;
    if (el) {
      el.focus();
      el.setSelectionRange(el.value.length, el.value.length);
    }
  }, []);

  useEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    if (text && el.scrollHeight > 0) {
      el.style.height = `${Math.min(el.scrollHeight, 128)}px`;
    }
  }, [text]);

  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" });
  }, [msgs.length, typing, activeId]);

  useEffect(() => {
    openReqRef.current += 1;
    setLoadingMessages(false);
    if (mockMode) {
      setSessions(loadSavedSessions(currentUserEmail));
      setActiveId("new");
      setLoadingSessions(false);
      setErrorBanner(null);
      return;
    }

    let cancelled = false;
    setLoadingSessions(true);
    setErrorBanner(null);
    setActiveId("new");
    chatApi
      .listSessions(1, 50)
      .then((res) => {
        if (cancelled) return;
        setSessions(res.items.map((item) => toUiSession(item)));
      })
      .catch((err) => {
        if (cancelled) return;
        setErrorBanner(mapApiErrorMessage(err));
      })
      .finally(() => {
        if (!cancelled) setLoadingSessions(false);
      });

    return () => {
      cancelled = true;
    };
  }, [currentUserEmail]);

  const sendToRealSession = async (
    sid: string,
    content: string,
    mode: ContextMode,
    pendingId: string,
    isRetry: boolean,
  ) => {
    if (!isRetry) {
      updateSession(sid, (s) => ({
        ...s,
        msgs: [...s.msgs, { id: pendingId, kind: "user", text: content }],
      }));
    } else {
      updateSession(sid, (s) => ({
        ...s,
        msgs: s.msgs.map((m) =>
          m.id === pendingId ? { id: m.id, kind: "user", text: content, failed: false } : m,
        ),
      }));
    }

    setTypingId(sid);
    setErrorBanner(null);
    try {
      const res = await chatApi.sendMessage(sid, {
        content,
        context_mode_override: mode,
      });
      const userMsg = mapBackendMessage(res.user_message);
      const assistantMsg = mapBackendMessage(res.assistant_message);
      updateSession(sid, (s) => ({
        ...s,
        contextMode: mode,
        group: "today",
        date: formatSessionGroup(res.assistant_message.created_at).date || s.date,
        msgs: [...s.msgs.filter((m) => m.id !== pendingId), userMsg, assistantMsg],
      }));
    } catch (err) {
      const msg = mapApiErrorMessage(err);
      updateSession(sid, (s) => ({
        ...s,
        msgs: s.msgs.map((m) =>
          m.id === pendingId ? { id: m.id, kind: "user", text: content, failed: true, errorMsg: msg } : m,
        ),
      }));
    } finally {
      setTypingId((cur) => (cur === sid ? null : cur));
    }
  };

  const sendMock = (sid: string, content: string, mode: ContextMode, mid: string) => {
    setTypingId(sid);
    setTimeout(() => {
      setTypingId((cur) => (cur === sid ? null : cur));
      updateSession(sid, (s) => ({
        ...s,
        msgs: [
          ...s.msgs.filter((m) => m.id !== mid),
          { id: mid, kind: "user", text: content },
          generateMockAssistantResponse(content, prescriptions, profile, mode),
        ],
      }));
    }, 450);
  };

  const send = async (q: string) => {
    const trimmed = q.trim();
    if (!trimmed || paused || typing || loadingMessages) return;
    setErrorBanner(null);

    if (mockMode) {
      const mid = `u${Date.now()}`;
      let sid = activeId;
      if (activeId === "new" || !active) {
        sid = `s${Date.now()}`;
        const created: Session = {
          id: sid,
          title: trimmed.length > 40 ? trimmed.slice(0, 39) + "…" : trimmed,
          contextMode,
          group: "today",
          date: new Date().toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" }),
          loaded: true,
          msgs: [{ id: mid, kind: "user", text: trimmed }],
        };
        setSessions((list) => {
          const next = [created, ...list];
          persistSessions(currentUserEmail, next);
          return next;
        });
        setActiveId(sid);
      } else {
        updateSession(sid, (s) => ({
          ...s,
          msgs: [...s.msgs, { id: mid, kind: "user", text: trimmed }],
        }));
      }
      setText("");
      sendMock(sid, trimmed, contextMode, mid);
      return;
    }

    let sid = activeId;
    if (activeId === "new" || !active) {
      setTypingId("new");
      try {
        const created = await chatApi.createSession({
          title: trimmed.slice(0, 80),
          context_mode: contextMode,
        });
        const uiSession = toUiSession(created, true, []);
        setSessions((list) => [uiSession, ...list]);
        sid = created.id;
        setActiveId(sid);
      } catch (err) {
        setTypingId((cur) => (cur === "new" ? null : cur));
        setErrorBanner(mapApiErrorMessage(err));
        return;
      }
    }

    setText("");
    await sendToRealSession(sid, trimmed, contextMode, `pending-${Date.now()}`, false);
  };

  const resend = (id: string) => {
    if (typing || paused || loadingMessages) return;
    const m = msgs.find((x) => x.id === id);
    if (!m || m.kind !== "user") return;
    if (mockMode) {
      sendMock(activeId, m.text, contextMode, id);
      return;
    }
    void sendToRealSession(activeId, m.text, contextMode, id, true);
  };

  const newSession = () => {
    openReqRef.current += 1;
    setLoadingMessages(false);
    setActiveId("new");
    setMobileList(false);
    setErrorBanner(null);
    setTimeout(() => inputRef.current?.focus());
  };

  const open = async (sid: string) => {
    const reqId = ++openReqRef.current;
    const target = sessions.find((s) => s.id === sid);
    setActiveId(sid);
    setMobileList(false);
    setErrorBanner(null);
    if (target) setContextMode(target.contextMode);

    if (mockMode || !target || target.loaded) {
      setLoadingMessages(false);
      return;
    }
    setLoadingMessages(true);
    try {
      const res = await chatApi.listMessages(sid, 1, 100);
      if (openReqRef.current !== reqId) return;
      updateSession(sid, (s) => ({
        ...s,
        loaded: true,
        msgs: res.items.map(mapBackendMessage),
      }));
    } catch (err) {
      if (openReqRef.current === reqId) setErrorBanner(mapApiErrorMessage(err));
    } finally {
      if (openReqRef.current === reqId) setLoadingMessages(false);
    }
  };

  const remove = async (sid: string) => {
    if (deletingIds[sid]) return;
    setErrorBanner(null);
    if (!mockMode) {
      setDeletingIds((prev) => ({ ...prev, [sid]: true }));
      try {
        await chatApi.deleteSession(sid);
      } catch (err) {
        setErrorBanner(mapApiErrorMessage(err));
        return;
      } finally {
        setDeletingIds((prev) => ({ ...prev, [sid]: false }));
      }
    }
    setSessions((list) => {
      const next = list.filter((x) => x.id !== sid);
      persistSessions(currentUserEmail, next);
      return next;
    });
    if (activeIdRef.current === sid) {
      openReqRef.current += 1;
      setLoadingMessages(false);
    }
    setActiveId((cur) => (cur === sid ? "new" : cur));
  };

  const handleFeedback = async (messageId: string, rating: FeedbackRating) => {
    if (feedbackPending[messageId] || !active) return;
    setFeedbackPending((prev) => ({ ...prev, [messageId]: true }));
    setErrorBanner(null);
    try {
      const res = await chatApi.submitFeedback(messageId, rating);
      updateSession(active.id, (s) => ({
        ...s,
        msgs: s.msgs.map((m) =>
          m.id === messageId && m.kind === "assistant" ? { ...m, feedback: res.rating } : m,
        ),
      }));
    } catch (err) {
      setErrorBanner(mapApiErrorMessage(err));
    } finally {
      setFeedbackPending((prev) => ({ ...prev, [messageId]: false }));
    }
  };

  const list = (
    <SessionList
      sessions={sessions}
      activeId={activeId}
      loading={loadingSessions}
      deletingIds={deletingIds}
      onOpen={open}
      onNew={newSession}
      onRemove={remove}
    />
  );
  const toggleLabel = sidebar ? "Đóng thanh lịch sử" : "Mở thanh lịch sử";

  return (
    <div className="flex h-[calc(100dvh-114px)] lg:h-[calc(100dvh-65px)]">
      {sidebar && (
        <aside
          aria-label="Lịch sử trò chuyện"
          className="hidden w-72 shrink-0 flex-col border-r border-line-200 bg-surface lg:flex"
        >
          {list}
        </aside>
      )}

      <section className="flex min-w-0 flex-1 flex-col" aria-label="Trợ lý AI">
        <div className="flex h-14 shrink-0 items-center gap-2 border-b border-line-200 px-2 sm:px-4">
          <IconButton
            label="Lịch sử trò chuyện"
            className="lg:hidden"
            aria-expanded={mobileList}
            onClick={() => setMobileList(true)}
          >
            <PanelLeftOpen size={20} />
          </IconButton>
          <span className="hidden lg:block">
            <IconButton
              label={toggleLabel}
              aria-expanded={sidebar}
              onClick={() => (isDesktop() ? setSidebar((x) => !x) : setMobileList(true))}
            >
              {sidebar ? <PanelLeftClose size={20} /> : <PanelLeftOpen size={20} />}
            </IconButton>
          </span>
          <h1 className="min-w-0 flex-1 truncate text-base font-semibold text-ink-900 sm:text-lg">
            Trợ lý AI
            <span className="font-normal text-ink-600">
              {" "}
              · {active ? active.title : "Phiên mới"}
            </span>
          </h1>
          <span className={cn(sidebar && "lg:hidden")}>
            <Button
              variant="secondary"
              size="sm"
              icon={<Plus size={16} aria-hidden />}
              onClick={newSession}
              aria-label="Phiên mới"
            >
              <span className="max-sm:sr-only">Phiên mới</span>
            </Button>
          </span>
        </div>

        <div ref={scroller} className="flex-1 overflow-y-auto">
          <div
            className="mx-auto max-w-[720px] space-y-4 px-4 py-6"
            aria-live="polite"
            aria-label="Cuộc trò chuyện"
          >
            {errorBanner && (
              <div
                role="alert"
                className="flex items-center justify-between gap-2 rounded-xl border border-red-line/40 bg-red-bg px-4 py-2.5 text-sm text-red-ink"
              >
                <span>{errorBanner}</span>
                <IconButton label="Đóng thông báo lỗi" onClick={() => setErrorBanner(null)}>
                  <X size={16} />
                </IconButton>
              </div>
            )}

            {loadingMessages && msgs.length === 0 && (
              <p className="py-8 text-center text-sm text-ink-600" role="status">
                Đang tải nội dung cuộc trò chuyện…
              </p>
            )}

            {!loadingMessages && msgs.length === 0 && (
              <div className="flex flex-col items-center px-4 pt-8 pb-6 text-center">
                <Mark size={44} />
                <p className="mt-4 text-lg font-semibold text-ink-900">
                  Bạn muốn hỏi gì về thuốc của mình?
                </p>
                <p className="mt-1 max-w-sm text-sm text-ink-600">
                  Mỗi câu trả lời đều kèm nguồn dẫn. Trợ lý không chẩn đoán và không thay đổi đơn
                  thuốc.
                </p>
                <div className="mt-6 flex w-full flex-col gap-2 sm:w-auto">
                  {suggestions.map((q) => (
                    <button
                      key={q}
                      type="button"
                      onClick={() => send(q)}
                      className="flex min-h-11 items-center gap-2.5 rounded-xl border border-line-200 bg-surface px-4 py-2.5 text-left text-sm font-medium text-ink-900 shadow-e1 transition-colors hover:border-brand-600 hover:bg-brand-50"
                    >
                      <MessageSquareText size={16} className="shrink-0 text-brand-fg" aria-hidden />
                      {q}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {msgs.map((m) => (
              <Bubble
                key={m.id}
                m={m}
                feedbackPending={Boolean(feedbackPending[m.id])}
                resendDisabled={typing || paused || loadingMessages}
                onCite={(citations, focus) => setDrawer({ citations, focus })}
                onResend={resend}
                onFeedback={handleFeedback}
              />
            ))}

            {followups.length > 0 && (
              <div className="flex flex-wrap gap-2 pl-9" aria-label="Câu hỏi gợi ý tiếp theo">
                {followups.map((q) => (
                  <button
                    key={q}
                    type="button"
                    onClick={() => send(q)}
                    className="inline-flex min-h-8 items-center gap-1.5 rounded-full border border-line-200 bg-surface px-3 py-1 text-left text-xs font-medium text-ink-900 transition-colors hover:border-brand-600 hover:bg-brand-50"
                  >
                    <MessageSquareText size={13} className="shrink-0 text-brand-fg" aria-hidden />
                    {q}
                  </button>
                ))}
              </div>
            )}

            {typing && (
              <div
                className="flex items-center gap-2"
                role="status"
                aria-label="Trợ lý đang trả lời"
              >
                <Mark size={28} />
                <div className="flex h-10 items-center gap-1 rounded-2xl rounded-tl-md border border-line-200 bg-surface px-4">
                  {[0, 1, 2].map((i) => (
                    <span
                      key={i}
                      className="h-1.5 w-1.5 animate-bounce rounded-full bg-ink-400"
                      style={{ animationDelay: `${i * 140}ms` }}
                    />
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>

        <div className="shrink-0 border-t border-line-200 bg-bg-50">
          <div className="mx-auto max-w-[720px] px-4 pt-3 pb-3">
            <div className={cn("transition-opacity duration-150", paused && "opacity-50")}>
              <div
                className="no-scrollbar mb-2 flex items-center gap-1.5 overflow-x-auto"
                role="group"
                aria-label="Chế độ ngữ cảnh trợ lý"
              >
                <span className="shrink-0 text-xs text-ink-600">Chế độ:</span>
                {CONTEXT_MODES.map(({ mode, label, hint }) => {
                  const isActive = contextMode === mode;
                  return (
                    <button
                      key={mode}
                      type="button"
                      onClick={() => setContextMode(mode)}
                      aria-pressed={isActive}
                      title={hint}
                      className={cn(
                        "inline-flex h-7 shrink-0 items-center gap-1 rounded-full px-3 text-xs font-medium transition-colors",
                        isActive
                          ? "border border-brand-200 bg-brand-50 text-brand-ink"
                          : "border border-line-200 bg-surface text-ink-600 hover:text-ink-900",
                      )}
                    >
                      {isActive && <Check size={12} className="text-brand-fg" aria-hidden />}
                      {label}
                    </button>
                  );
                })}
                <span className="hidden truncate text-xs text-ink-600 sm:inline">
                  — {CONTEXT_MODES.find((x) => x.mode === contextMode)?.hint}
                </span>
              </div>
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  void send(text);
                }}
                className="flex items-end gap-2 rounded-2xl border border-line-200 bg-surface p-1.5 pl-4 shadow-e1 focus-within:border-brand-600 focus-within:ring-2 focus-within:ring-brand-600/20"
              >
                <label htmlFor="chat-input" className="sr-only">
                  Nhập câu hỏi
                </label>
                <textarea
                  ref={inputRef}
                  id="chat-input"
                  rows={1}
                  maxLength={2000}
                  value={text}
                  disabled={paused || loadingMessages}
                  onChange={(e) => setText(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey) {
                      e.preventDefault();
                      void send(text);
                    }
                  }}
                  placeholder={
                    paused
                      ? "Phiên trò chuyện đã tạm dừng vì có cảnh báo khẩn cấp"
                      : contextMode === "PERSONAL"
                        ? "Hỏi về thuốc hoặc sức khỏe của bạn…"
                        : "Hỏi kiến thức y khoa tổng quát…"
                  }
                  className="max-h-32 min-h-10 flex-1 resize-none overflow-y-auto bg-transparent py-2 text-base text-ink-900 outline-none placeholder:text-ink-400 disabled:cursor-not-allowed"
                />
                <button
                  type="submit"
                  disabled={!text.trim() || paused || typing || loadingMessages}
                  aria-label="Gửi"
                  className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-brand-600 text-white transition-colors hover:bg-brand-700 disabled:bg-line-200 disabled:text-ink-400"
                >
                  <ArrowUp size={20} />
                </button>
              </form>
            </div>
            {paused ? (
              <div className="mt-2.5 flex flex-col items-center justify-between gap-2 rounded-xl border border-red-line/30 bg-red-bg/50 px-3 py-2 sm:flex-row">
                <p className="text-center text-xs font-medium text-ink-900 sm:text-left">
                  Phiên trò chuyện này đã khóa vì có cảnh báo khẩn cấp.
                </p>
                <Button
                  type="button"
                  size="sm"
                  variant="secondary"
                  icon={<Plus size={15} aria-hidden />}
                  onClick={newSession}
                  className="shrink-0 whitespace-nowrap"
                >
                  Bắt đầu cuộc trò chuyện mới
                </Button>
              </div>
            ) : (
              <p className="mt-2 text-center text-xs text-ink-600">
                Trợ lý chỉ cung cấp thông tin tham khảo, không thay thế bác sĩ.
              </p>
            )}
          </div>
        </div>
      </section>

      <CitationDrawer data={drawer} onClose={() => setDrawer(null)} />
      <MobileHistory open={mobileList} onClose={() => setMobileList(false)}>
        {list}
      </MobileHistory>
    </div>
  );
}

const WARNING_BANNERS: Partial<Record<WarningLevel, { className: string; text: string }>> = {
  WARNING: {
    className: "border-yellow-line/40 bg-yellow-bg text-yellow-ink",
    text: "Nội dung cần lưu ý thận trọng. Vui lòng đối chiếu thêm với bác sĩ hoặc dược sĩ trước khi áp dụng.",
  },
  CRITICAL: {
    className: "border-red-line/40 bg-red-bg text-red-ink",
    text: "Cảnh báo mức nghiêm trọng — vui lòng trao đổi ngay với bác sĩ hoặc dược sĩ trước khi dùng chung hoặc áp dụng.",
  },
};

function Bubble({
  m,
  feedbackPending,
  resendDisabled,
  onCite,
  onResend,
  onFeedback,
}: {
  m: Msg;
  feedbackPending: boolean;
  resendDisabled: boolean;
  onCite: (citations: ChatCitation[], focus: number) => void;
  onResend: (id: string) => void;
  onFeedback: (id: string, rating: FeedbackRating) => void;
}) {
  if (m.kind === "user")
    return (
      <div className="flex flex-col items-end">
        <div
          className={cn(
            "max-w-[85%] rounded-2xl rounded-tr-md px-4 py-2.5 text-[15px] whitespace-pre-line",
            m.failed
              ? "border border-dashed border-ink-400 bg-surface text-ink-900"
              : "bg-brand-600 text-white",
          )}
        >
          {m.text}
        </div>
        {m.failed && (
          <div role="alert" className="mt-1.5 flex items-center gap-2 text-[13px] text-ink-900">
            <span className="text-red-ink">
              {m.errorMsg || "Không gửi được. Tin nhắn của bạn vẫn được giữ."}
            </span>
            <Button
              size="sm"
              variant="ghost"
              disabled={resendDisabled}
              icon={<RefreshCw size={14} aria-hidden />}
              onClick={() => onResend(m.id)}
              className="h-8"
            >
              Gửi lại
            </Button>
          </div>
        )}
      </div>
    );

  if (m.kind === "emergency")
    return (
      <div role="alert" className="rounded-2xl bg-red-fill p-5 text-white shadow-e2 sm:p-6">
        <div className="flex items-center gap-2.5">
          <Siren size={24} aria-hidden />
          <p className="text-lg font-bold">Đây có thể là tình huống khẩn cấp</p>
        </div>
        <p className="mt-2 text-[15px] whitespace-pre-line">
          {m.text || "Hãy gọi 115 hoặc đến cơ sở y tế gần nhất ngay."}
        </p>
        <a
          href="tel:115"
          className="mt-5 flex h-14 w-full items-center justify-center gap-2.5 rounded-xl bg-surface text-lg font-bold text-red-ink transition-colors hover:bg-red-bg focus-visible:outline-white"
        >
          <Phone size={22} aria-hidden />
          Gọi <span className="font-mono">115</span>
        </a>
      </div>
    );

  const citationById = new Map(
    m.kind === "assistant" ? m.citations.map((c) => [c.citation_id, c]) : [],
  );

  return (
    <div className="flex items-start gap-2">
      <Mark size={28} className="mt-1 shrink-0" />
      {m.kind === "refusal" ? (
        <div className="max-w-[85%] rounded-2xl rounded-tl-md border border-gray-line/40 bg-gray-bg px-4 py-3 text-[15px] text-gray-ink">
          <p className="flex gap-2.5">
            <Info size={18} className="mt-0.5 shrink-0" aria-hidden />
            <span className="whitespace-pre-line">
              {m.text ||
                "Mình không thể chẩn đoán, đổi liều hay khuyên ngừng thuốc. Hãy hỏi bác sĩ hoặc dược sĩ của bạn."}
            </span>
          </p>
        </div>
      ) : m.kind === "insufficient" ? (
        <div className="max-w-[85%] rounded-2xl rounded-tl-md border border-gray-line/40 bg-gray-bg px-4 py-3 text-[15px] text-gray-ink">
          <p className="flex gap-2.5">
            <CircleHelp size={18} className="mt-0.5 shrink-0" aria-hidden />
            <span className="whitespace-pre-line">
              {m.text || (
                <>
                  VitaP chưa đủ dữ liệu xác thực cho câu hỏi này.{" "}
                  <strong className="font-semibold text-ink-900">
                    Nếu bạn đang gặp bất kỳ triệu chứng bất thường nào sau khi dùng thuốc, vui lòng
                    liên hệ ngay bác sĩ điều trị hoặc cơ sở y tế gần nhất.
                  </strong>
                </>
              )}
            </span>
          </p>
        </div>
      ) : m.kind === "assistant" ? (
        <Card className="max-w-[85%] rounded-2xl rounded-tl-md px-4 py-3 text-[15px] leading-6 text-ink-900">
          {WARNING_BANNERS[m.warningLevel] && (
            <div
              role="note"
              className={cn(
                "mb-2.5 flex items-start gap-2 rounded-lg border px-3 py-2 text-xs font-medium",
                WARNING_BANNERS[m.warningLevel]!.className,
              )}
            >
              <AlertTriangle size={15} className="mt-0.5 shrink-0" aria-hidden />
              <span>{WARNING_BANNERS[m.warningLevel]!.text}</span>
            </div>
          )}

          <p className="whitespace-pre-line">
            {m.parts.map((p, i) => {
              if (typeof p === "string") return <span key={i}>{p}</span>;
              const cit = citationById.get(p.cite);
              if (!cit) return <span key={i}>[{p.cite}]</span>;
              return (
                <button
                  key={i}
                  type="button"
                  onClick={() => onCite(m.citations, p.cite)}
                  aria-label={`Nguồn ${p.cite}: ${cit.source_title || cit.citation_type}`}
                  className="mx-0.5 inline-flex h-6 min-w-6 items-center justify-center rounded-full bg-brand-50 px-1.5 align-[1px] font-mono text-xs font-semibold text-brand-ink hover:bg-brand-100"
                >
                  {p.cite}
                </button>
              );
            })}
          </p>

          {m.personalContextUsed.length > 0 && (
            <div className="mt-2.5 flex flex-wrap items-center gap-1.5 text-xs text-ink-600">
              <span>Đã đối chiếu:</span>
              {m.personalContextUsed.map((ctx) => (
                <span
                  key={ctx}
                  className="inline-flex items-center rounded-full bg-line-100 px-2 py-0.5 text-[11px] font-medium text-ink-900"
                >
                  {PERSONAL_CONTEXT_LABELS[ctx] ?? ctx}
                </span>
              ))}
            </div>
          )}

          {(m.citations.length > 0 || !m.isMockLocal) && (
            <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line-200 pt-2.5">
              <div className="flex flex-wrap gap-1.5">
                {m.citations.map((c) => (
                  <button
                    key={c.citation_id}
                    type="button"
                    onClick={() => onCite(m.citations, c.citation_id)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-full border border-line-200 px-2.5 text-[12px] text-ink-600 hover:border-brand-600 hover:text-brand-ink"
                    aria-label={`Mở nguồn ${c.citation_id}: ${c.source_title || c.citation_type}`}
                  >
                    <span className="font-mono font-semibold text-brand-ink">[{c.citation_id}]</span>
                    <span className="max-w-48 truncate">
                      {c.source_title || CITATION_TYPE_LABELS[c.citation_type] || c.citation_type}
                    </span>
                  </button>
                ))}
              </div>

              {!m.isMockLocal && (
                <div className="flex items-center gap-1" role="group" aria-label="Đánh giá câu trả lời">
                  <button
                    type="button"
                    disabled={feedbackPending}
                    aria-pressed={m.feedback === "THUMBS_UP"}
                    aria-label="Hữu ích"
                    onClick={() => onFeedback(m.id, "THUMBS_UP")}
                    className={cn(
                      "inline-flex h-7 w-7 items-center justify-center rounded-md border transition-colors disabled:opacity-50",
                      m.feedback === "THUMBS_UP"
                        ? "border-brand-600 bg-brand-50 text-brand-ink"
                        : "border-transparent text-ink-600 hover:bg-line-100 hover:text-ink-900",
                    )}
                  >
                    <ThumbsUp size={14} aria-hidden />
                  </button>
                  <button
                    type="button"
                    disabled={feedbackPending}
                    aria-pressed={m.feedback === "THUMBS_DOWN"}
                    aria-label="Chưa hữu ích"
                    onClick={() => onFeedback(m.id, "THUMBS_DOWN")}
                    className={cn(
                      "inline-flex h-7 w-7 items-center justify-center rounded-md border transition-colors disabled:opacity-50",
                      m.feedback === "THUMBS_DOWN"
                        ? "border-red-line bg-red-bg text-red-ink"
                        : "border-transparent text-ink-600 hover:bg-line-100 hover:text-ink-900",
                    )}
                  >
                    <ThumbsDown size={14} aria-hidden />
                  </button>
                </div>
              )}
            </div>
          )}
        </Card>
      ) : null}
    </div>
  );
}

function CitationDrawer({
  data,
  onClose,
}: {
  data: { citations: ChatCitation[]; focus: number } | null;
  onClose: () => void;
}) {
  const id = useId();
  const sorted = data
    ? [...data.citations].sort((a, b) => a.citation_id - b.citation_id)
    : [];

  return (
    <Modal open={!!data} onClose={onClose} labelledBy={id} variant="side" width={420}>
      <div className="flex items-center justify-between px-5 pt-4 pb-3 sm:px-6">
        <h2 id={id} className="text-lg font-semibold text-ink-900">
          Nguồn dẫn
        </h2>
        <IconButton label="Đóng" onClick={onClose} className="-mr-2">
          <X size={20} />
        </IconButton>
      </div>
      <div className="flex-1 space-y-3 overflow-y-auto px-5 pb-6 sm:px-6">
        {sorted.length === 0 && (
          <p className="text-sm text-ink-600">Không có chi tiết nguồn trích dẫn.</p>
        )}
        {sorted.map((c) => {
          const focused = data?.focus === c.citation_id;
          const title = c.source_title || CITATION_TYPE_LABELS[c.citation_type] || c.citation_type;
          const typeLabel = CITATION_TYPE_LABELS[c.citation_type] || c.citation_type;
          return (
            <article
              key={c.citation_id}
              className={cn(
                "rounded-xl border p-4",
                focused ? "border-brand-600 bg-brand-50/50" : "border-line-200",
              )}
            >
              <p className="font-mono text-[12px] font-semibold text-brand-ink">
                [{c.citation_id}]
              </p>
              <h3 className="mt-1 text-[15px] font-semibold text-ink-900">{title}</h3>
              <p className="text-[12px] text-ink-600">{typeLabel}</p>
              {c.excerpt && (
                <blockquote className="mt-3 border-l-2 border-line-200 pl-3 text-sm text-ink-900">
                  “{c.excerpt}”
                </blockquote>
              )}
              {isSafeHttpUrl(c.source_url) && (
                <a
                  href={c.source_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="mt-3 inline-flex items-center gap-1 text-xs font-medium text-brand-ink hover:underline"
                >
                  Xem tài liệu gốc <ExternalLink size={12} aria-hidden />
                </a>
              )}
            </article>
          );
        })}
      </div>
    </Modal>
  );
}

function SessionList({
  sessions,
  activeId,
  loading,
  deletingIds,
  onOpen,
  onNew,
  onRemove,
}: {
  sessions: Session[];
  activeId: string;
  loading: boolean;
  deletingIds: Record<string, boolean>;
  onOpen: (id: string) => void;
  onNew: () => void;
  onRemove: (id: string) => void;
}) {
  const groups = (["today", "week", "older"] as const)
    .map((g) => ({ g, items: sessions.filter((x) => x.group === g) }))
    .filter((x) => x.items.length);
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="p-3">
        <Button
          block
          variant="secondary"
          icon={<Plus size={18} aria-hidden />}
          onClick={onNew}
          className={cn(activeId === "new" && "border-brand-600 text-brand-fg")}
        >
          Phiên mới
        </Button>
      </div>
      <nav aria-label="Các phiên trò chuyện" className="flex-1 overflow-y-auto px-3 pb-4">
        {loading && (
          <p className="px-3 py-6 text-center text-sm text-ink-600">Đang tải lịch sử…</p>
        )}
        {!loading && groups.length === 0 && (
          <p className="px-3 py-6 text-center text-sm text-ink-600">
            Chưa có phiên trò chuyện nào.
          </p>
        )}
        {groups.map(({ g, items }) => (
          <div key={g} className="mb-4">
            <p className="px-3 pb-1.5 text-[12px] font-semibold tracking-wide text-ink-600">
              {GROUP_LABEL[g]}
            </p>
            <ul className="space-y-0.5">
              {items.map((it) => {
                const current = it.id === activeId;
                const emergency = it.msgs.some((m) => m.kind === "emergency");
                return (
                  <li key={it.id} className="group relative">
                    <button
                      type="button"
                      onClick={() => onOpen(it.id)}
                      aria-current={current ? "true" : undefined}
                      className={cn(
                        "flex w-full flex-col rounded-lg py-2 pr-10 pl-3 text-left transition-colors",
                        current ? "bg-brand-50" : "hover:bg-line-100",
                      )}
                    >
                      <span
                        className={cn(
                          "truncate text-sm font-medium",
                          current ? "text-brand-ink" : "text-ink-900",
                        )}
                      >
                        {it.title}
                      </span>
                      <span className="flex items-center gap-1.5 text-[12px] text-ink-600">
                        {it.date}
                        {emergency && (
                          <span className="inline-flex items-center gap-1 text-red-ink">
                            · <Siren size={11} aria-hidden /> Khẩn cấp
                          </span>
                        )}
                      </span>
                    </button>
                    <button
                      type="button"
                      disabled={Boolean(deletingIds[it.id])}
                      onClick={() => onRemove(it.id)}
                      aria-label={`Xóa phiên “${it.title}”`}
                      className="absolute top-1/2 right-1 flex h-8 w-8 -translate-y-1/2 items-center justify-center rounded-md text-ink-600 opacity-0 transition-opacity group-hover:opacity-100 hover:bg-line-200 focus-visible:opacity-100 disabled:pointer-events-none disabled:opacity-40 max-lg:opacity-100"
                    >
                      <Trash2 size={15} />
                    </button>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </nav>
    </div>
  );
}

function MobileHistory({
  open,
  onClose,
  children,
}: {
  open: boolean;
  onClose: () => void;
  children: React.ReactNode;
}) {
  const id = useId();
  return (
    <Modal open={open} onClose={onClose} labelledBy={id} variant="drawer-left" width={320}>
      <div className="flex items-center justify-between px-5 pt-4 pb-1">
        <h2 id={id} className="text-lg font-semibold text-ink-900">
          Lịch sử trò chuyện
        </h2>
        <IconButton label="Đóng" onClick={onClose} className="-mr-2">
          <X size={20} />
        </IconButton>
      </div>
      {children}
    </Modal>
  );
}
