import { cn } from '@/lib/utils'

export function Switch({ checked, onCheckedChange, disabled, className, ...props }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={Boolean(checked)}
      disabled={disabled}
      onClick={() => onCheckedChange?.(!checked)}
      className={cn('relative h-6 w-11 rounded-full border border-border transition-colors disabled:cursor-not-allowed disabled:opacity-50', checked ? 'bg-primary' : 'bg-muted', className)}
      {...props}
    >
      <span className={cn('absolute top-0.5 h-5 w-5 rounded-full bg-background shadow-sm transition-transform', checked ? 'translate-x-[22px]' : 'translate-x-0.5')} />
    </button>
  )
}
