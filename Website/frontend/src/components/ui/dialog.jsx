import { X } from 'lucide-react'
import { cn } from '@/lib/utils'

export function Dialog({ open, onClose, title, description, children, className }) {
  if (!open) return null
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <button type="button" className="absolute inset-0 bg-black/50" aria-label="Close dialog" onClick={onClose} />
      <div className={cn('relative z-10 max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-sm border border-border bg-card p-6 shadow-lg', className)}>
        <div className="mb-4 pr-8">
          {title ? <h2 className="text-header">{title}</h2> : null}
          {description ? <p className="mt-1 text-body text-muted-foreground">{description}</p> : null}
        </div>
        {onClose ? (
          <button type="button" className="absolute right-4 top-4 rounded-sm p-1 text-muted-foreground hover:bg-muted hover:text-foreground" onClick={onClose} aria-label="Close">
            <X className="h-4 w-4" />
          </button>
        ) : null}
        {children}
      </div>
    </div>
  )
}
