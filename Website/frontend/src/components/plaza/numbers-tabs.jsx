import { cn } from '@/lib/utils'

export function Kpi({ label, value, accent = 'neutral', className = '' }) {
  const accentClass =
    accent === 'traffic'
      ? 'text-primary'
      : accent === 'revenue'
        ? 'text-revenue'
        : 'text-foreground'

  return (
    <div className={cn('rounded-sm border border-border bg-card p-4', className)}>
      <p className="text-small text-muted-foreground">{label}</p>
      <p className={cn('mt-2 text-header tabular-nums', accentClass)}>{value ?? '—'}</p>
    </div>
  )
}
