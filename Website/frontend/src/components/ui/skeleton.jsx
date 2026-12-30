export function Skeleton({ className = '' }) {
  return <div className={`animate-pulse rounded-sm bg-muted ${className}`} />
}

export function DashboardSkeleton({ kpis = 3 }) {
  return (
    <div className="grid gap-3" style={{ gridTemplateColumns: `repeat(${kpis}, minmax(0, 1fr))` }}>
      {Array.from({ length: kpis }).map((_, index) => (
        <div key={index} className="rounded-sm border border-border bg-card p-4">
          <Skeleton className="h-3 w-24" />
          <Skeleton className="mt-3 h-7 w-32" />
        </div>
      ))}
    </div>
  )
}
