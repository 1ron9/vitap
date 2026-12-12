import { useEffect, useId, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import { Check, ScanLine, Search } from "lucide-react";
import { useApp } from "@/app/state";
import type { Route } from "@/app/variants";
import { SCREEN_LABEL } from "@/app/variants";
import { BackButton, Button, Modal, PageHeader } from "@/components/ui";
import { OCR_ROWS, PRESCRIPTIONS, RESULT_SCENARIOS, type ResultDrug, rxByScenario, useDataSafe } from "@/data/db";
import type { DrugRow, Pair } from "@/data/drugs";
import { cn } from "@/lib/cn";
import { Confirm } from "./Confirm";
import { Lookup, LOOKUP_PRESETS } from "./Lookup";
import { emptyRow, ocrResult } from "./model";
import type { PaperLine } from "./Prescription";
import { Result, sortPairs } from "./Result";
import { Processing, Upload } from "./Upload";
import {
  checkDrugInteractions,
  processPrescriptionImage,
  savePrescription,
  type InteractionReportApi,
  type OcrItem,
  type OcrJob,
} from "@/api/ocr";
import type { InteractionStatus, Severity } from "@/components/status";

type Step3 = {
  step: 3;
  rows: DrugRow[];
  lines: PaperLine[];
  manual: boolean;
  saveFailed?: boolean;
  jobId?: string;
  prescriptionId?: string;
  image?: string;
};
export type ScanState =
  | { step: 1; error?: "invalid" | "expired" }
  | { step: 2; phase: "running" | "slow" | "failed"; image?: string; file?: File; error?: string }
  | Step3
  | { step: 4; drugs: ResultDrug[]; prev?: Step3; rxId?: string; realOcr?: boolean; realPairs?: Pair[]; ddiError?: string };

function mapApiReportToPairs(report: InteractionReportApi, labelBySel: Map<string, string>): Pair[] {
  const mapped: Pair[] = report.pairs.map((p) => {
    const statusMap: Record<string, InteractionStatus> = {
      INTERACTION_FOUND: "INTERACTION_FOUND",
      NO_KNOWN_INTERACTION_IN_DATABASE: "NO_KNOWN_INTERACTION",
      NO_INTERACTION_RECORDED: "NO_KNOWN_INTERACTION",
      NO_KNOWN_INTERACTION: "NO_KNOWN_INTERACTION",
      INSUFFICIENT_DATA: "INSUFFICIENT_DATA",
      UNRESOLVED_DRUG: "UNRESOLVED_DRUG",
    };
    const status = statusMap[p.status] ?? "INSUFFICIENT_DATA";
    const sevRaw = (p.highest_severity || p.findings[0]?.severity || "").toLowerCase();
    const severity: Severity | undefined =
      sevRaw === "contraindicated" || sevRaw === "major"
        ? "major"
        : sevRaw === "moderate"
          ? "moderate"
          : sevRaw === "minor"
            ? "minor"
            : undefined;
    const first = p.findings[0];
    const text =
      first?.description ||
      (status === "NO_KNOWN_INTERACTION"
        ? "Cơ sở dữ liệu chưa ghi nhận tương tác giữa hai thuốc này."
        : status === "UNRESOLVED_DRUG"
          ? "Không thể kiểm tra vì một thuốc trong cặp chưa được định danh. Hãy sửa lại đúng tên thuốc."
          : "Cơ sở dữ liệu hiện chưa có đủ bằng chứng về cặp thuốc này để đưa ra kết luận.");
    return {
      a: labelBySel.get(p.selection_a) ?? p.selection_a,
      b: labelBySel.get(p.selection_b) ?? p.selection_b,
      status,
      severity,
      text,
      plain: first?.recommendation || undefined,
      sources: [],
      evidenceSources: (p.sources ?? []).map((src) => ({
        source_name: src.source_name,
        version: src.version,
        excerpt: first?.evidence_locator || null,
      })),
    };
  });
  return sortPairs(mapped);
}

function rowsFromOcrItems(items: OcrItem[]): DrugRow[] {
  return items.map((item) => {
    const confidence = Math.max(0, Math.min(100, Math.round((item.confidence ?? 0) * 100)));
    const row = emptyRow();
    return {
      ...row,
      id: item.id,
      drugId: item.candidate_drug_id ?? undefined,
      resolutionStatus: item.resolution_status,
      candidates: item.candidates ?? undefined,
      name: item.extracted_name ?? "",
      strength: item.extracted_strength ?? "",
      dose: item.extracted_dosage ?? "",
      freq: item.frequency ?? item.instructions ?? "",
      instructions: item.instructions ?? "",
      freqIsInstructions: !item.frequency && Boolean(item.instructions),
      duration: item.duration_days ? `${item.duration_days} ngày` : "",
      conf: { name: confidence, strength: confidence, dose: confidence, freq: confidence },
      verified: false,
      confirmed: [],
      line: item.item_order - 1,
      raw: [item.extracted_name ?? "", item.extracted_strength ?? ""],
      unresolved: item.resolution_status === "UNRESOLVED_DRUG" || item.resolution_status === "AMBIGUOUS",
    };
  });
}

/** Rebuild editable rows from a saved result so "Quay lại chỉnh sửa" works for history items too. */
function rowsFromDrugs(drugs: ResultDrug[]): Step3 {
  const rows = drugs.map((d) => {
    const ocr = Object.values(OCR_ROWS).find((r) => r.name === d.name);
    return {
      ...(ocr ?? emptyRow()),
      ...(ocr ? {} : { name: d.name, strength: d.strength }),
      id: `r-${d.name}`,
      line: -1,
      unresolved: d.unresolved,
      verified: true,
      confirmed: [],
      conf: {},
    };
  });
  return { step: 3, rows, lines: [], manual: true };
}

function resolveTargetPrescription(
  target: string | undefined,
  prescriptions: Array<{ id: string; scenario?: string; drugs: ResultDrug[] }>,
  isGuest?: boolean,
): { drugs: ResultDrug[]; rxId?: string } | null {
  if (!target) return null;
  const rx = prescriptions.find((p) => p.id === target || p.scenario === target);
  if (rx) {
    return { drugs: rx.drugs, rxId: rx.id };
  }
  if (isGuest) {
    const sampleRx = PRESCRIPTIONS.find((p) => p.id === target || p.scenario === target);
    if (sampleRx) {
      return { drugs: sampleRx.drugs, rxId: sampleRx.id };
    }
    if (RESULT_SCENARIOS[target]) {
      return { drugs: RESULT_SCENARIOS[target], rxId: rxByScenario(target)?.id };
    }
  }
  return null;
}

const STEPS = ["Tải ảnh", "Đọc đơn", "Xác nhận", "Kết quả"];
type Mode = "scan" | "lookup";

export function Scan() {
  return <ScanInner />;
}

/** The scan flow for embedding in the public Onboarding page. Allows switching to lookup when allowLookup is true. */
export function ScanFlow({ allowLookup = true }: { allowLookup?: boolean } = {}) {
  return <ScanInner embedded allowLookup={allowLookup} />;
}

function ScanInner({
  embedded = false,
  allowLookup = false,
}: {
  embedded?: boolean;
  allowLookup?: boolean;
}) {
  const { origin, go, variant, isGuest } = useApp();
  const location = useLocation();
  const locState = (location.state as { from?: Route; target?: string; rxId?: string; scenario?: string } | null) ?? null;
  const data = useDataSafe();
  const prescriptions = data?.prescriptions ?? [];

  const [mode, setMode] = useState<Mode>("scan");
  const targetId = locState?.target || locState?.rxId || locState?.scenario || (!embedded ? variant("scan") : undefined);
  const initialResolved = resolveTargetPrescription(targetId, prescriptions, isGuest || embedded);
  const [s, setS] = useState<ScanState>(
    initialResolved ? { step: 4, drugs: initialResolved.drugs, rxId: initialResolved.rxId } : { step: 1 }
  );
  const ocrTask = useRef<{ file: File; promise: Promise<OcrJob> } | null>(null);
  const objectUrlRef = useRef<string | null>(null);

  useEffect(() => {
    const nextUrl = (s.step === 2 || s.step === 3) && s.image?.startsWith("blob:") ? s.image : null;
    if (objectUrlRef.current && objectUrlRef.current !== nextUrl) {
      URL.revokeObjectURL(objectUrlRef.current);
    }
    objectUrlRef.current = nextUrl;
  }, [s]);

  useEffect(() => {
    return () => {
      if (objectUrlRef.current) {
        URL.revokeObjectURL(objectUrlRef.current);
        objectUrlRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    const currentTarget = locState?.target || locState?.rxId || locState?.scenario;
    if (currentTarget) {
      const resolved = resolveTargetPrescription(currentTarget, prescriptions, isGuest || embedded);
      if (resolved) {
        setS({ step: 4, drugs: resolved.drugs, rxId: resolved.rxId });
      }
    }
  }, [locState?.target, locState?.rxId, locState?.scenario, prescriptions, isGuest, embedded]);

  useEffect(() => {
    if (s.step !== 2 || s.phase !== "running" || !s.file) return;
    const file = s.file;
    const image = s.image;
    const controller = new AbortController();
    const promise = processPrescriptionImage(file, isGuest, () => undefined, controller.signal);
    ocrTask.current = { file, promise };
    promise
      .then((job) => {
        if (controller.signal.aborted || ocrTask.current?.file !== file) return;
        if (!job.items.length) {
          setS((prev) =>
            prev.step === 2 ? { ...prev, phase: "failed", error: "PaddleOCR hoàn tất nhưng không tìm thấy dòng thuốc trong ảnh." } : prev
          );
          return;
        }
        setS({
          step: 3,
          rows: rowsFromOcrItems(job.items),
          lines: [],
          manual: false,
          jobId: job.id,
          prescriptionId: job.prescription_id,
          image,
        });
        window.scrollTo({ top: 0 });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || (error instanceof DOMException && error.name === "AbortError")) return;
        if (ocrTask.current?.file === file) {
          setS((prev) =>
            prev.step === 2 ? { ...prev, phase: "failed", error: error instanceof Error ? error.message : "Lỗi xử lý OCR." } : prev
          );
        }
      });
    return () => {
      controller.abort();
      if (ocrTask.current?.file === file) ocrTask.current = null;
    };
  }, [s.step === 2 ? s.phase : null, s.step === 2 ? s.file : null, s.step === 2 ? s.image : null, isGuest]);

  const [confirmLeave, setConfirmLeave] = useState(false);
  const leaveId = useId();
  const tabs = useRef<Array<HTMLButtonElement | null>>([]);
  const top = useRef<HTMLDivElement>(null);

  const set = (n: ScanState) => {
    setS(n);
    // Embedded in Onboarding, the page scrolls inside its own container rather than the window.
    const scroller = embedded ? top.current?.closest<HTMLElement>("[data-scroll]") : null;
    if (scroller) scroller.scrollTo({ top: 0 });
    else window.scrollTo({ top: 0 });
  };

  // Leaving step 3 discards edits, so ask first when there is something to lose.
  const backFromConfirm = () => {
    if (s.step !== 3) return;
    const touched =
      s.rows.some((r) => r.name || r.strength) &&
      (s.manual ? true : s.rows.some((r) => r.verified || r.confirmed.length > 0 || r.marked));
    if (touched) setConfirmLeave(true);
    else set({ step: 1 });
  };

  const fromHistory = !embedded && s.step === 4 && !s.prev && origin && origin !== "scan";

  const modes: { id: Mode; label: string; icon: typeof ScanLine }[] = [
    { id: "scan", label: "Quét đơn", icon: ScanLine },
    { id: "lookup", label: "Tra cứu tương tác", icon: Search },
  ];

  // From step 2 on, the intro is collapsed so the flow itself gets the space.
  const compact = mode === "scan" && s.step > 1;

  return (
    <div ref={top}>
      {!embedded && (
        compact ? (
          <h1 className="mb-4 text-base font-semibold text-ink-900">
            Quét đơn · Bước <span className="font-mono">{s.step}/4</span>
          </h1>
        ) : (
          <PageHeader
            title="Kiểm tra thuốc"
            sub={
              mode === "scan"
                ? "Đọc đơn thuốc từ ảnh và kiểm tra tương tác giữa các thuốc"
                : "Nhập tên thuốc và hàm lượng để kiểm tra tương tác, không cần ảnh đơn"
            }
          />
        )
      )}

      {(!embedded || allowLookup) && (
        <div
          role="tablist"
          aria-label="Chế độ"
          className="mb-6 inline-flex max-w-full gap-1 rounded-xl border border-line-200 bg-line-100 p-1"
        >
          {modes.map((m, i) => {
            const selected = mode === m.id;
            return (
              <button
                key={m.id}
                ref={(el) => {
                  tabs.current[i] = el;
                }}
                role="tab"
                id={`tab-${m.id}`}
                aria-selected={selected}
                aria-controls={`panel-${m.id}`}
                tabIndex={selected ? 0 : -1}
                onClick={() => setMode(m.id)}
                onKeyDown={(e) => {
                  if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
                    const n = (i + 1) % 2;
                    setMode(modes[n].id);
                    tabs.current[n]?.focus();
                  }
                }}
                className={cn(
                  "flex h-11 items-center gap-2 rounded-lg px-3 text-[15px] font-medium whitespace-nowrap transition-colors duration-150 sm:px-4",
                  selected
                    ? "bg-brand-600 text-white shadow-e1"
                    : "text-ink-600 hover:bg-surface hover:text-ink-900",
                )}
              >
                <m.icon size={18} aria-hidden />
                {m.label}
              </button>
            );
          })}
        </div>
      )}

      {(!embedded || allowLookup) && (
        <div
          id="panel-lookup"
          role="tabpanel"
          aria-labelledby="tab-lookup"
          hidden={mode !== "lookup"}
        >
          <Lookup preset={LOOKUP_PRESETS.lookup} />
        </div>
      )}

      <div
        id="panel-scan"
        role={embedded && !allowLookup ? undefined : "tabpanel"}
        aria-labelledby={embedded && !allowLookup ? undefined : "tab-scan"}
        hidden={mode !== "scan"}
      >
        <Stepper current={s.step} />
        <div className="mt-6">
          {s.step === 1 && (
            <Upload
              error={s.error}
              onImage={(file, image) => set({ step: 2, phase: "running", image, file })}
              onManual={() => set({ step: 3, rows: [emptyRow()], lines: [], manual: true })}
              onError={(error) => set({ step: 1, error })}
            />
          )}
          {s.step === 2 && (
            <>
              <BackButton onClick={() => set({ step: 1 })} className="mb-3">
                Hủy và chọn ảnh khác
              </BackButton>
              <Processing
                key={s.phase}
                phase={s.phase}
                image={s.image}
                error={s.error}
                onRetake={() => set({ step: 1 })}
                onManual={() => set({ step: 3, rows: [emptyRow()], lines: [], manual: true })}
              />
            </>
          )}
          {s.step === 3 && (
            <>
              <BackButton onClick={backFromConfirm} className="mb-3">
                {s.manual ? "Quay lại tải ảnh" : "Quay lại, chụp ảnh khác"}
              </BackButton>
              <Confirm
                state={s}
                onChange={(rows) => setS({ ...s, rows })}
                onSaveFailed={(saveFailed) => setS({ ...s, saveFailed })}
                jobId={s.jobId}
                image={s.image}
                onDone={async (drugs) => {
                  const prev: Step3 = { ...s, saveFailed: false };
                  const isRealOcr = Boolean(s.jobId && s.prescriptionId);
                  let realPairs: Pair[] | undefined;
                  let ddiError: string | undefined;
                  if (isRealOcr && s.prescriptionId) {
                    if (!isGuest) {
                      try {
                        await savePrescription(s.prescriptionId);
                      } catch {
                        // Already confirmed or guest flow; proceed to interaction check.
                      }
                    }
                    // Build unique selection list (deduplicate drug_id; include unresolved_name so backend reports UNRESOLVED_DRUG)
                    const seenDrugIds = new Set<string>();
                    const checkItems: Array<{ selection_id: string; drug_id?: string; unresolved_name?: string; name: string }> = [];
                    s.rows.forEach((r, idx) => {
                      const trimmedName = r.name.trim();
                      if (!trimmedName) return;
                      if (!r.unresolved && r.drugId) {
                        if (seenDrugIds.has(r.drugId)) return;
                        seenDrugIds.add(r.drugId);
                        checkItems.push({ selection_id: `sel-${idx}`, drug_id: r.drugId, name: trimmedName });
                      } else {
                        checkItems.push({ selection_id: `sel-${idx}`, unresolved_name: trimmedName, name: trimmedName });
                      }
                    });
                    if (checkItems.length > 10) {
                      ddiError = "Đơn thuốc có hơn 10 thuốc khác nhau; hệ thống hỗ trợ kiểm tra tương tác tối đa 10 thuốc mỗi lần. Hãy quay lại chỉnh sửa bớt danh sách.";
                    } else if (checkItems.length >= 2) {
                      try {
                        const labelBySel = new Map(checkItems.map((x) => [x.selection_id, x.name]));
                        const report = await checkDrugInteractions(
                          checkItems.map(({ selection_id, drug_id, unresolved_name }) => ({
                            selection_id,
                            ...(drug_id ? { drug_id } : { unresolved_name }),
                          })),
                        );
                        realPairs = mapApiReportToPairs(report, labelBySel);
                      } catch (err) {
                        ddiError = err instanceof Error ? err.message : "Không thể kiểm tra tương tác thuốc lúc này. Vui lòng thử lại.";
                      }
                    } else {
                      realPairs = [];
                    }
                  }
                  set({ step: 4, drugs, prev, rxId: s.prescriptionId, realOcr: isRealOcr, realPairs, ddiError });
                }}
                embedded={embedded}
              />
            </>
          )}
          {s.step === 4 && (
            <Result
              drugs={s.drugs}
              rxId={s.rxId}
              realOcr={s.realOcr}
              realPairs={s.realPairs}
              ddiError={s.ddiError}
              backLabel={
                fromHistory
                  ? `Quay lại ${SCREEN_LABEL[origin!]}`
                  : "Quay lại chỉnh sửa danh sách thuốc"
              }
              onBack={() => (fromHistory ? go(origin!) : set(s.prev ?? rowsFromDrugs(s.drugs)))}
              onFix={() => set(s.prev ?? { step: 3, ...ocrResult("unresolved"), manual: false })}
              onRestart={() => set({ step: 1 })}
            />
          )}
        </div>
      </div>

      <Modal
        open={confirmLeave}
        onClose={() => setConfirmLeave(false)}
        labelledBy={leaveId}
        width={400}
        role="alertdialog"
      >
        <div className="px-5 pt-5 pb-5 sm:px-6 sm:pt-6">
          <h2 id={leaveId} className="text-lg font-semibold text-ink-900">
            Bỏ danh sách thuốc đang sửa?
          </h2>
          <p className="mt-1 text-sm text-ink-600">
            Những chỉnh sửa và mục đã đối chiếu sẽ không được giữ lại.
          </p>
          <div className="mt-6 flex gap-3">
            <Button
              variant="secondary"
              className="flex-1"
              onClick={() => setConfirmLeave(false)}
              data-autofocus
            >
              Ở lại
            </Button>
            <Button
              className="flex-1"
              onClick={() => {
                setConfirmLeave(false);
                set({ step: 1 });
              }}
            >
              Bỏ và quay lại
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
}

function Stepper({ current }: { current: number }) {
  return (
    <>
      <p className="mb-2 text-sm sm:hidden" aria-hidden>
        <span className="font-mono text-ink-600">Bước {current}/4</span> ·{" "}
        <span className="font-semibold text-ink-900">{STEPS[current - 1]}</span>
      </p>
      <ol className="grid grid-cols-4 gap-2" aria-label="Các bước quét đơn">
        {STEPS.map((label, i) => {
          const n = i + 1;
          const done = n < current;
          const active = n === current;
          return (
            <li key={label} aria-current={active ? "step" : undefined} className="min-w-0">
              <div
                className={cn("h-1 rounded-full", done || active ? "bg-brand-600" : "bg-line-200")}
                aria-hidden
              />
              <div className="mt-2 flex items-center gap-2">
                <span
                  className={cn(
                    "flex h-6 w-6 shrink-0 items-center justify-center rounded-full font-mono text-[12px] font-semibold",
                    active
                      ? "bg-brand-600 text-white"
                      : done
                        ? "bg-brand-50 text-brand-ink"
                        : "bg-line-100 text-ink-600",
                  )}
                >
                  {done ? <Check size={14} strokeWidth={2.5} aria-hidden /> : n}
                </span>
                <span
                  className={cn(
                    "truncate text-sm max-sm:sr-only",
                    active ? "font-semibold text-ink-900" : done ? "text-ink-900" : "text-ink-600",
                  )}
                >
                  {label}
                </span>
                <span className="sr-only">
                  {done ? "(đã xong)" : active ? "(đang thực hiện)" : ""}
                </span>
              </div>
            </li>
          );
        })}
      </ol>
    </>
  );
}
