import { cn } from '@/lib/cn'

export function RouteFallback({ full = false }: { full?: boolean }) {
  return (
    <div
      role="status"
      aria-live="polite"
      className={cn(
        'mx-auto flex max-w-[1160px] items-center justify-center px-6 py-16',
        full ? 'min-h-dvh' : 'min-h-[40vh]',
      )}
    >
      <div className="flex items-center gap-3 rounded-2xl border border-line-200/80 bg-surface px-5 py-3.5 text-sm font-medium text-ink-600 shadow-e1">
        <span className="h-4 w-4 animate-spin rounded-full border-2 border-brand-100 border-t-brand-600" aria-hidden />
        Đang tải nội dung…
      </div>
    </div>
  )
}
