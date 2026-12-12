import { useState, type ReactNode } from 'react'
import { ChevronDown } from 'lucide-react'

import { cn } from '@/lib/utils'

export const inputClass =
  'h-9 w-full min-w-0 rounded-md border border-input bg-card px-3 text-sm shadow-xs outline-none transition-[color,box-shadow] placeholder:text-muted-foreground focus-visible:border-primary focus-visible:ring-[3px] focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 aria-[invalid=true]:border-destructive'

export function Section({
  title,
  hint,
  action,
  defaultOpen = true,
  children,
}: {
  title: string
  hint?: string
  action?: ReactNode
  defaultOpen?: boolean
  children: ReactNode
}) {
  const [open, setOpen] = useState(defaultOpen)
  return (
    <section className="border-b last:border-b-0">
      <div className="flex items-center gap-2 px-4 py-2.5">
        <button
          type="button"
          onClick={() => setOpen(!open)}
          aria-expanded={open}
          className="flex min-w-0 flex-1 items-center gap-2 text-left outline-none focus-visible:underline"
        >
          <ChevronDown className={cn('size-4 shrink-0 text-muted-foreground transition-transform', !open && '-rotate-90')} />
          <span className="text-sm font-semibold">{title}</span>
          {hint && <span className="truncate text-xs text-muted-foreground">{hint}</span>}
        </button>
        {action}
      </div>
      {open && <div className="flex flex-col gap-3 px-4 pb-4">{children}</div>}
    </section>
  )
}

export function Field({ label, htmlFor, hint, children }: { label: string; htmlFor?: string; hint?: string; children: ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <label htmlFor={htmlFor} className="text-xs font-medium text-muted-foreground">
        {label}
      </label>
      {children}
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
    </div>
  )
}

export function Notice({
  tone,
  title,
  children,
  action,
}: {
  tone: 'error' | 'warning' | 'info'
  title?: string
  children?: ReactNode
  action?: ReactNode
}) {
  const style = {
    error: 'border-destructive/30 bg-destructive-soft text-destructive-soft-foreground',
    warning: 'border-warning/40 bg-warning-soft text-warning-soft-foreground',
    info: 'border-info/30 bg-info-soft text-info-soft-foreground',
  }[tone]
  return (
    <div role={tone === 'error' ? 'alert' : 'status'} className={cn('flex items-start gap-3 rounded-md border px-3 py-2 text-sm', style)}>
      <div className="min-w-0 flex-1">
        {title && <div className="font-medium">{title}</div>}
        {children && <div className={cn('break-words', title && 'mt-0.5 text-[0.8125rem] opacity-90')}>{children}</div>}
      </div>
      {action}
    </div>
  )
}
