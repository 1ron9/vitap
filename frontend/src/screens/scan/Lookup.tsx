import { useEffect, useId, useRef, useState } from 'react'
import { BadgeQuestionMark, ChevronDown, History, Info, Loader2, Pencil, Pill, Search, X } from 'lucide-react'
import { mockMode } from '@/api/client'
import { checkDrugInteractions, searchCatalogDrugs, type CatalogDrugHit } from '@/api/ocr'
import { useApp } from '@/app/state'
import { Banner, Button, Card, EmptyState, Mono } from '@/components/ui'
import type { ResultDrug } from '@/data/db'
import { NAMES_KNOWN, type Pair, STRENGTHS, SUGGESTIONS } from '@/data/drugs'
import { cn } from '@/lib/cn'
import { setChatDraft } from '@/screens/Chat'
import { UNRESOLVED_BANNER } from './Confirm'
import { buildPairs, mapApiReportToPairs, PairCard } from './Result'

type Item = { id: string; drugId?: string; name: string; genericName?: string; strength: string; unresolved: boolean }

const KNOWN = new Set([...SUGGESTIONS, ...NAMES_KNOWN])
const STRENGTH_RE = /\s+(\d+(?:[.,]\d+)?(?:\/\d+(?:[.,]\d+)?)?)\s*(mg|g|mcg|µg|ml)\s*$/i

let seq = 0
const mk = (name: string, strength = '', drugId?: string, genericName?: string): Item => ({
  id: `d${++seq}`,
  drugId,
  name,
  genericName,
  strength,
  unresolved: drugId ? false : !KNOWN.has(name),
})

const RECENT_KEY = 'vitap-recent-lookups'

type RecentRecord = {
  id: string
  label: string
  drugs: ([string, string] | [string, string, string])[]
  at: string
}

function getRecentLookups(): RecentRecord[] {
  if (typeof window === 'undefined') return []
  try {
    const raw = localStorage.getItem(RECENT_KEY)
    return raw ? JSON.parse(raw) : []
  } catch {
    return []
  }
}

function saveRecentLookup(item: RecentRecord) {
  if (typeof window === 'undefined') return
  try {
    const current = getRecentLookups().filter((x) => x.label !== item.label)
    const next = [item, ...current].slice(0, 5)
    localStorage.setItem(RECENT_KEY, JSON.stringify(next))
  } catch {
    // ignore
  }
}

export const LOOKUP_PRESETS: Record<string, { items: Item[]; checked: boolean }> = {
  lookup: { items: [], checked: false },
  lookupFilled: { items: [mk('Amlodipin', '5 mg'), mk('Simvastatin', '20 mg'), mk('Clarithromycin')], checked: false },
  lookupResult: { items: [mk('Amlodipin', '5 mg'), mk('Simvastatin', '20 mg'), mk('Clarithromycin', '500 mg')], checked: true },
  lookupUnresolved: { items: [mk('Amlodipin', '5 mg'), mk('Paracetamol', '500 mg'), mk('Glucofag', '750 mg')], checked: true },
}

export function Lookup({ preset }: { preset: { items: Item[]; checked: boolean } }) {
  const { isGuest, go, openAuth } = useApp()
  const [items, setItems] = useState<Item[]>(preset.items)
  const [checked, setChecked] = useState<ResultDrug[] | null>(preset.checked ? toDrugs(preset.items) : null)
  const [realPairs, setRealPairs] = useState<Pair[] | null>(null)
  const [checking, setChecking] = useState(false)
  const [ddiError, setDdiError] = useState<string | null>(null)
  const [remoteHits, setRemoteHits] = useState<CatalogDrugHit[]>([])
  const [searching, setSearching] = useState(false)
  const [searchError, setSearchError] = useState<string | null>(null)
  const [recentLookups, setRecentLookups] = useState<RecentRecord[]>(() => getRecentLookups())
  const [q, setQ] = useState('')
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(0)
  const inputRef = useRef<HTMLInputElement>(null)
  const topRef = useRef<HTMLDivElement>(null)
  const id = useId()

  const update = (next: Item[]) => {
    setItems(next)
    setChecked(null) // results are stale once the list changes
    setRealPairs(null)
    setDdiError(null)
  }

  // Split a trailing strength ("Amlodipin 5mg") off the query.
  const m = q.match(STRENGTH_RE)
  const typedStrength = m ? `${m[1]} ${m[2].toLowerCase()}` : ''
  const typedName = (m ? q.slice(0, m.index) : q).trim()

  useEffect(() => {
    if (mockMode || !open || typedName.length < 2) {
      setRemoteHits([])
      setSearching(false)
      setSearchError(null)
      return
    }
    const ctrl = new AbortController()
    setRemoteHits([])
    setSearchError(null)
    setSearching(true)
    const timer = window.setTimeout(() => {
      searchCatalogDrugs(typedName, ctrl.signal)
        .then((hits) => {
          setRemoteHits(hits)
          setSearchError(null)
          setActive(0)
        })
        .catch(() => {
          if (!ctrl.signal.aborted) {
            setRemoteHits([])
            setSearchError('Không thể tra cứu cơ sở dữ liệu thuốc lúc này. Vui lòng thử lại.')
          }
        })
        .finally(() => {
          if (!ctrl.signal.aborted) setSearching(false)
        })
    }, 200)
    return () => {
      window.clearTimeout(timer)
      ctrl.abort()
    }
  }, [open, typedName])

  const executeCheck = async (targetItems: Item[]) => {
    const drugsList = toDrugs(targetItems)
    setOpen(false)
    setDdiError(null)

    if (targetItems.length >= 2) {
      const label = targetItems.map((i) => i.name).join(' + ')
      const record: RecentRecord = {
        id: `lk-${Date.now()}`,
        label,
        drugs: targetItems.map((i) => (i.drugId ? ([i.name, i.strength, i.drugId] as [string, string, string]) : ([i.name, i.strength] as [string, string]))),
        at: new Date().toLocaleTimeString('vi-VN', { hour: '2-digit', minute: '2-digit' }),
      }
      saveRecentLookup(record)
      setRecentLookups(getRecentLookups())
    }

    if (mockMode) {
      setChecked(drugsList)
      setRealPairs(null)
      return
    }

    // Real API mode: dedup by drugId, enforce <= 10 limit, never silently fall back to mock PAIRS
    const seenDrugIds = new Set<string>()
    const payload: Array<{ selection_id: string; drug_id?: string; unresolved_name?: string }> = []
    const labelBySel = new Map<string, string>()

    targetItems.forEach((it, idx) => {
      if (it.drugId) {
        if (seenDrugIds.has(it.drugId)) return
        seenDrugIds.add(it.drugId)
        const selId = `s${idx + 1}`
        payload.push({ selection_id: selId, drug_id: it.drugId })
        labelBySel.set(selId, it.name)
      } else {
        const selId = `u${idx + 1}`
        payload.push({ selection_id: selId, unresolved_name: it.name.trim() })
        labelBySel.set(selId, it.name)
      }
    })

    if (payload.length > 10) {
      setChecked(drugsList)
      setRealPairs(null)
      setDdiError('Mỗi lần kiểm tra tối đa 10 thuốc. Vui lòng bớt thuốc rồi thử lại.')
      return
    }

    if (payload.length < 2) {
      setChecked(drugsList)
      setRealPairs([])
      return
    }

    setChecking(true)
    try {
      const report = await checkDrugInteractions(payload)
      setRealPairs(mapApiReportToPairs(report, labelBySel))
      setChecked(drugsList)
    } catch (err) {
      setChecked(drugsList)
      setRealPairs(null)
      setDdiError(err instanceof Error ? err.message : 'Không thể gọi API kiểm tra tương tác. Vui lòng thử lại.')
    } finally {
      setChecking(false)
    }
  }

  const applyLookup = (drugs: ([string, string] | [string, string, string])[]) => {
    const next = drugs.map(([n, s, did]) => mk(n, s, did))
    setItems(next)
    void executeCheck(next)
  }

  const alreadyIds = new Set(items.map((i) => i.drugId).filter(Boolean))
  const alreadyNames = new Set(items.map((i) => i.name.toLowerCase()))

  type Option = { key: string; name: string; genericName?: string; strength?: string; drugId?: string; free?: boolean }
  const options: Option[] = (() => {
    if (!mockMode) {
      const remoteOpts: Option[] = remoteHits
        .filter((h) => !alreadyIds.has(h.id))
        .map((h) => ({
          key: h.id,
          name: h.brand_name,
          genericName: h.generic_name ?? undefined,
          strength: h.strength ?? undefined,
          drugId: h.id,
        }))
      const exactRemote = remoteOpts.some((o) => o.name.toLowerCase() === typedName.toLowerCase())
      if (typedName && !exactRemote && !alreadyNames.has(typedName.toLowerCase()) && !searching && !searchError) {
        remoteOpts.push({ key: `${typedName}-free`, name: typedName, free: true })
      }
      return remoteOpts
    }
    const matches = typedName ? SUGGESTIONS.filter((s) => s.toLowerCase().includes(typedName.toLowerCase()) && !alreadyNames.has(s.toLowerCase())).slice(0, 6) : []
    const exact = matches.some((s) => s.toLowerCase() === typedName.toLowerCase())
    return [
      ...matches.map((name) => ({ key: name, name })),
      ...(typedName && !exact && !alreadyNames.has(typedName.toLowerCase()) ? [{ key: `${typedName}-free`, name: typedName, free: true }] : []),
    ]
  })()

  const addOption = (opt: Option) => {
    if (!mockMode && opt.drugId) {
      update([...items, mk(opt.name, opt.strength || typedStrength || '', opt.drugId, opt.genericName)])
    } else if (!mockMode && opt.free) {
      update([...items, { id: `d${++seq}`, name: opt.name, strength: typedStrength, unresolved: true }])
    } else {
      const canonical = SUGGESTIONS.find((s) => s.toLowerCase() === opt.name.toLowerCase()) ?? opt.name
      const strengths = STRENGTHS[canonical] ?? []
      update([...items, mk(canonical, typedStrength || (strengths.length === 1 ? strengths[0] : ''))])
    }
    setQ('')
    setRemoteHits([])
    setSearchError(null)
    setActive(0)
    inputRef.current?.focus()
  }

  const run = () => {
    if (checking || items.length < 2) return
    void executeCheck(items)
  }

  const editList = () => {
    topRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' })
    inputRef.current?.focus({ preventScroll: true })
  }

  const mockResult = mockMode && checked ? buildPairs(checked) : null
  const displayPairs: Pair[] | null = mockMode ? (mockResult?.pairs ?? null) : realPairs
  const resolvedCount = checked?.filter((d) => !d.unresolved).length ?? 0
  const anyUnresolved = !!checked?.some((d) => d.unresolved)

  return (
    <div className="space-y-6">
      <Card className="scroll-mt-[136px] p-5 sm:p-6 lg:scroll-mt-[96px]">
        <div ref={topRef} className="scroll-mt-[136px] lg:scroll-mt-[96px]" />
        <label htmlFor={id} className="text-base font-semibold text-ink-900">
          Nhập các thuốc cần kiểm tra
        </label>
        <p className="mt-0.5 text-sm text-ink-600">Gõ tên thuốc, có thể kèm hàm lượng (ví dụ “Amlodipin 5mg”), rồi nhấn Enter.</p>

        <div className="relative mt-4">
          <div
            onClick={() => inputRef.current?.focus()}
            className="flex min-h-14 cursor-text flex-wrap items-center gap-2 rounded-xl border border-line-200 bg-surface p-2 pl-3 transition-colors focus-within:border-brand-600 focus-within:ring-2 focus-within:ring-brand-600/20 hover:border-ink-400"
          >
            <Search size={18} className="shrink-0 text-ink-600" aria-hidden />
            <ul className="contents" aria-label="Thuốc đã thêm">
              {items.map((it) => (
                <DrugTag
                  key={it.id}
                  item={it}
                  onStrength={(strength) => update(items.map((x) => (x.id === it.id ? { ...x, strength } : x)))}
                  onRemove={() => update(items.filter((x) => x.id !== it.id))}
                />
              ))}
            </ul>
            <input
              ref={inputRef}
              id={id}
              role="combobox"
              aria-expanded={open && options.length > 0}
              aria-controls={`${id}-list`}
              aria-autocomplete="list"
              aria-activedescendant={open && options[active] ? `${id}-${active}` : undefined}
              value={q}
              onChange={(e) => {
                setQ(e.target.value)
                setOpen(true)
                setActive(0)
              }}
              onFocus={() => setOpen(true)}
              onBlur={() => setTimeout(() => setOpen(false), 120)}
              onKeyDown={(e) => {
                if (e.key === 'ArrowDown') (e.preventDefault(), setOpen(true), setActive((a) => Math.min(options.length - 1, a + 1)))
                if (e.key === 'ArrowUp') (e.preventDefault(), setActive((a) => Math.max(0, a - 1)))
                if (e.key === 'Enter') {
                  e.preventDefault()
                  if (options[active]) addOption(options[active])
                  else if (!q && items.length >= 2) run()
                }
                if (e.key === 'Escape') setOpen(false)
                if (e.key === 'Backspace' && !q && items.length) update(items.slice(0, -1))
              }}
              placeholder={items.length ? 'Thêm thuốc…' : 'Tìm tên thuốc, ví dụ: Amlodipin 5mg'}
              className="h-9 min-w-[180px] flex-1 bg-transparent text-base text-ink-900 outline-none placeholder:text-ink-400"
            />
          </div>

          {open && (options.length > 0 || searching || Boolean(searchError)) && (
            <ul id={`${id}-list`} role="listbox" className="absolute inset-x-0 top-full z-30 mt-1 overflow-hidden rounded-xl border border-line-200 bg-surface p-1 shadow-e2">
              {searching && options.length === 0 && (
                <li className="flex min-h-11 items-center gap-2.5 px-3 py-2 text-sm text-ink-600">
                  <Loader2 size={16} className="animate-spin text-brand-600" aria-hidden />
                  Đang tìm trong cơ sở dữ liệu thuốc…
                </li>
              )}
              {searchError && !searching && (
                <li role="alert" className="flex min-h-11 items-center gap-2.5 px-3 py-2 text-sm text-red-ink">
                  {searchError}
                </li>
              )}
              {options.map((o, i) => (
                <li
                  key={o.key}
                  id={`${id}-${i}`}
                  role="option"
                  aria-selected={i === active}
                  onMouseDown={(e) => (e.preventDefault(), addOption(o))}
                  onMouseEnter={() => setActive(i)}
                  className={cn('flex min-h-11 cursor-pointer items-center gap-3 rounded-lg px-3 py-2 text-sm', i === active ? 'bg-brand-50' : '')}
                >
                  {o.free ? <BadgeQuestionMark size={16} className="shrink-0 text-yellow-ink" aria-hidden /> : <Pill size={16} className="shrink-0 text-ink-600" aria-hidden />}
                  <span className="min-w-0 flex-1">
                    {o.free ? (
                      <>
                        Thêm “<span className="font-medium text-ink-900">{o.name}</span>”{' '}
                        <span className="text-ink-600">· chưa có trong cơ sở dữ liệu</span>
                      </>
                    ) : (
                      <>
                        <span className={cn('font-medium', i === active ? 'text-brand-ink' : 'text-ink-900')}>{o.name}</span>
                        {o.genericName && <span className="ml-1.5 text-xs text-ink-500">({o.genericName})</span>}
                      </>
                    )}
                  </span>
                  {o.strength ? (
                    <Mono className="text-[12px] text-ink-600">{o.strength}</Mono>
                  ) : typedStrength ? (
                    <Mono className="text-[12px] text-ink-600">{typedStrength}</Mono>
                  ) : (
                    !o.free && STRENGTHS[o.name] && <Mono className="text-[12px] text-ink-600">{STRENGTHS[o.name].join(' · ')}</Mono>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>

        <div className="mt-5 flex flex-col-reverse gap-2 border-t border-line-200 pt-4 sm:flex-row sm:items-center sm:justify-between">
          <p className="text-sm text-ink-600" aria-live="polite">
            {items.length < 2 ? (
              'Thêm ít nhất 2 thuốc để kiểm tra'
            ) : (
              <>
                <Mono>{items.length}</Mono> thuốc · <Mono>{(items.length * (items.length - 1)) / 2}</Mono> cặp sẽ được kiểm tra
              </>
            )}
          </p>
          <div className="flex gap-2">
            {items.length > 0 && (
              <Button variant="ghost" onClick={() => update([])}>
                Xóa tất cả
              </Button>
            )}
            <Button onClick={run} disabled={items.length < 2 || checking} className="flex-1 sm:flex-none sm:min-w-[200px]">
              {checking ? 'Đang kiểm tra…' : 'Kiểm tra tương tác'}
            </Button>
          </div>
        </div>
      </Card>

      {checked ? (
        <section aria-labelledby="lookup-res" className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 id="lookup-res" className="text-lg font-semibold text-ink-900">
              Kết quả kiểm tra
            </h2>
            <Button variant="ghost" size="sm" icon={<Pencil size={16} aria-hidden />} onClick={editList}>
              Sửa danh sách
            </Button>
          </div>

          {ddiError && (
            <Banner
              tone="error"
              title="Không thể kiểm tra tương tác thuốc"
              action={
                <Button size="sm" variant="secondary" onClick={run} disabled={checking}>
                  Thử lại
                </Button>
              }
            >
              {ddiError}
            </Banner>
          )}

          {anyUnresolved && (
            <Banner
              tone="warning"
              icon={<BadgeQuestionMark size={20} />}
              action={
                <Button size="sm" variant="secondary" className="border-yellow-line" icon={<Pencil size={16} aria-hidden />} onClick={editList}>
                  Sửa tên thuốc
                </Button>
              }
            >
              {UNRESOLVED_BANNER}
            </Banner>
          )}

          {!ddiError && (mockMode ? resolvedCount < 2 : !displayPairs || displayPairs.length === 0) ? (
            <Banner tone="info" title="Cần ít nhất 2 thuốc đã nhận diện để kiểm tra tương tác.">
              Hiện có <Mono>{resolvedCount}</Mono> thuốc đã nhận diện.
            </Banner>
          ) : !ddiError && displayPairs ? (
            <ul className="space-y-3">
              {displayPairs.map((p) => (
                <PairCard
                  key={p.a + p.b}
                  pair={p}
                  locked={anyUnresolved}
                  sa={checked.find((d) => d.name === p.a)?.strength}
                  sb={checked.find((d) => d.name === p.b)?.strength}
                  onAsk={() => {
                    if (isGuest) {
                      openAuth({ variant: 'guestGate', gate: 'Đăng ký để hỏi trợ lý AI chi tiết về tương tác thuốc' })
                      return
                    }
                    setChatDraft(`Giải thích giúp tôi về tương tác giữa ${p.a} và ${p.b} và tôi cần lưu ý gì?`)
                    go('chat', 'conversation')
                  }}
                />
              ))}
            </ul>
          ) : null}

          <p className="flex gap-2.5 rounded-xl border border-line-200 bg-surface p-4 text-sm text-ink-900">
            <Info size={18} className="mt-0.5 shrink-0 text-ink-600" aria-hidden />
            Kết quả chỉ mang tính tham khảo. Hãy hỏi bác sĩ hoặc dược sĩ trước khi thay đổi cách dùng thuốc.
          </p>
        </section>
      ) : (
        <div className="space-y-4">
          {items.length >= 2 && (
            <Card>
              <EmptyState icon={<Search size={22} />} title="Sẵn sàng kiểm tra" body="Bấm “Kiểm tra tương tác” để đối chiếu từng cặp thuốc với cơ sở dữ liệu có nguồn dẫn." />
            </Card>
          )}

          {recentLookups.length > 0 && (
            <Card className="p-5 sm:p-6">
              <div className="flex items-center justify-between pb-3 border-b border-line-200">
                <div className="flex items-center gap-2">
                  <History size={18} className="text-brand-600" aria-hidden />
                  <h3 className="font-semibold text-ink-900">Tương tác đã tra gần đây</h3>
                </div>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    localStorage.removeItem(RECENT_KEY)
                    setRecentLookups([])
                  }}
                  className="text-xs text-ink-500 hover:text-ink-900"
                >
                  Xóa lịch sử
                </Button>
              </div>
              <div className="mt-3 divide-y divide-line-100">
                {recentLookups.map((rec) => (
                  <div key={rec.id} className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 py-3">
                    <div>
                      <p className="font-medium text-ink-900 text-sm">{rec.label}</p>
                      <span className="text-xs text-ink-500">Tra cứu lúc {rec.at}</span>
                    </div>
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => applyLookup(rec.drugs)}
                      className="self-start sm:self-auto shrink-0"
                    >
                      Xem lại kết quả
                    </Button>
                  </div>
                ))}
              </div>
            </Card>
          )}
        </div>
      )}
    </div>
  )
}

function toDrugs(items: Item[]): ResultDrug[] {
  return items.map((i) => ({ name: i.name, strength: i.strength, unresolved: i.unresolved }))
}

function DrugTag({ item, onStrength, onRemove }: { item: Item; onStrength: (s: string) => void; onRemove: () => void }) {
  const list = STRENGTHS[item.name] ?? []
  const opts = item.strength && !list.includes(item.strength) ? [item.strength, ...list] : list
  const u = item.unresolved
  return (
    <li className={cn('inline-flex h-9 items-stretch overflow-hidden rounded-full border text-sm', u ? 'border-yellow-line bg-yellow-bg text-yellow-ink' : 'border-brand-100 bg-brand-50 text-brand-ink')}>
      <span className="flex items-center gap-1.5 pl-3 pr-2 font-medium">
        {u ? <BadgeQuestionMark size={15} aria-label="Thuốc chưa nhận diện được" /> : <Pill size={15} aria-hidden />}
        {item.name}
      </span>
      <span className={cn('relative flex items-center border-l', u ? 'border-yellow-line/50' : 'border-brand-100')}>
        <label className="sr-only" htmlFor={`s-${item.id}`}>
          Hàm lượng của {item.name}
        </label>
        <select
          id={`s-${item.id}`}
          value={item.strength}
          onChange={(e) => onStrength(e.target.value)}
          onClick={(e) => e.stopPropagation()}
          className={cn('h-full cursor-pointer appearance-none bg-transparent pr-7 pl-2.5 font-mono text-[13px] outline-none', !item.strength && 'text-ink-600')}
        >
          <option value="">Liều?</option>
          {opts.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <ChevronDown size={14} className="pointer-events-none absolute right-2" aria-hidden />
      </span>
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation()
          onRemove()
        }}
        aria-label={`Bỏ ${item.name}`}
        className={cn('flex w-8 items-center justify-center border-l', u ? 'border-yellow-line/50 hover:bg-yellow-line/20' : 'border-brand-100 hover:bg-brand-100')}
      >
        <X size={14} />
      </button>
    </li>
  )
}
