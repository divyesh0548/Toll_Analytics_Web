import { cn } from '@/lib/utils'

export function SegmentedControl({ options = [], value, onChange, className, disabled = false }) {
  return (
    <div className={cn('inline-flex rounded-sm border border-border bg-muted p-1', className)}>
      {options.map((option) => (
        <button
          key={String(option.value)}
          type="button"
          disabled={disabled}
          onClick={() => onChange?.(option.value)}
          className={cn(
            'rounded-sm px-3 py-1.5 text-body transition-colors disabled:opacity-50',
            String(value) === String(option.value) ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground',
          )}
        >
          {option.label}
        </button>
      ))}
    </div>
  )
}
