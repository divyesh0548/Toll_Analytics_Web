export function ChartInset({ children, className = '' }) {
  return <div className={`rounded-sm border border-border bg-card p-3 ${className}`}>{children}</div>
}
