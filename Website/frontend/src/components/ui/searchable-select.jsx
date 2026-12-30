import { useEffect, useMemo, useState } from 'react'
import { cn } from '@/lib/utils'

export function SearchableSelect({
  options = [],
  value = '',
  onChange,
  placeholder = 'Select...',
  disabled = false,
  className,
  name,
}) {
  const [query, setQuery] = useState('')
  const [open, setOpen] = useState(false)
  const selected = options.find((option) => String(option.value) === String(value))
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase()
    if (!needle) return options
    return options.filter((option) =>
      `${option.label || ''} ${option.meta || ''}`.toLowerCase().includes(needle),
    )
  }, [options, query])

  useEffect(() => {
    setQuery('')
  }, [value])

  return (
    <div className={cn('relative', className)}>
      <input
        type="text"
        role="combobox"
        aria-expanded={open}
        value={query || (selected ? selected.label : '')}
        placeholder={placeholder}
        disabled={disabled}
        name={name}
        onChange={(event) => {
          const nextQuery = event.target.value
          setQuery(nextQuery)
          setOpen(true)
          const exact = options.find(
            (option) => String(option.label).toLowerCase() === nextQuery.trim().toLowerCase(),
          )
          if (!nextQuery) onChange?.('')
          if (exact) onChange?.(exact.value)
        }}
        onFocus={() => setOpen(true)}
        onBlur={() => setTimeout(() => setOpen(false), 100)}
        className="h-9 w-full rounded-sm border border-input bg-background px-3 py-1 text-body shadow-sm outline-none placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
      />
      {open ? (
        <div className="absolute z-50 mt-1 max-h-56 w-full overflow-y-auto rounded-sm border border-border bg-popover p-1 shadow-lg">
          {filtered.length ? filtered.map((option) => (
            <button
              key={String(option.value)}
              type="button"
              className={cn(
                'flex w-full items-center justify-between rounded-sm px-3 py-2 text-left text-body hover:bg-muted',
                String(option.value) === String(value) ? 'bg-muted' : '',
              )}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => {
                setQuery('')
                setOpen(false)
                onChange?.(option.value)
              }}
            >
              <span>{option.label}</span>
              {option.meta ? <span className="ml-2 text-small text-muted-foreground">{option.meta}</span> : null}
            </button>
          )) : (
            <p className="px-3 py-2 text-small text-muted-foreground">No matches</p>
          )}
        </div>
      ) : null}
    </div>
  )
}
