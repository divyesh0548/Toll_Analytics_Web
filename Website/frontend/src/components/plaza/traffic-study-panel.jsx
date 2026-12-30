import { SearchableSelect } from '@/components/ui/searchable-select'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Button } from '@/components/ui/button'

export function defaultTrafficMonth() {
  const now = new Date()
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`
}

export function monthBounds(monthValue) {
  const [year, month] = String(monthValue || '').split('-').map(Number)
  if (!year || !month) return { start: '', end: '' }
  const end = new Date(year, month, 0).getDate()
  return { start: `${year}-${String(month).padStart(2, '0')}-01`, end: `${year}-${String(month).padStart(2, '0')}-${String(end).padStart(2, '0')}` }
}

export function resolveTrafficMonth(availability, previous) {
  const months = availability?.months || []
  if (months.includes(previous)) return previous
  return months[0] || previous || defaultTrafficMonth()
}

export function TrafficStudyPanel({
  events = [],
  loading,
  error,
  monthValue,
  onMonthChange,
  availableMonths = [],
  dailyTrend = [],
  hourlyAvgProfile = [],
  weekdayAvgProfile = [],
  trafficLoading,
  onRefresh,
}) {
  const monthOptions = availableMonths.map((month) => ({ value: month, label: month }))
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-end gap-3">
        <label className="w-48 space-y-1">
          <span className="block text-small text-muted-foreground">Month</span>
          <SearchableSelect
            options={monthOptions.length ? monthOptions : [{ value: monthValue, label: monthValue }]}
            value={monthValue}
            onChange={onMonthChange}
          />
        </label>
        <Button type="button" variant="outline" onClick={onRefresh} disabled={loading || trafficLoading}>
          Refresh
        </Button>
      </div>
      {error ? <p className="text-body text-destructive">{error}</p> : null}
      <div className="grid gap-3 lg:grid-cols-3">
        <Card><CardHeader><CardTitle>Daily trend</CardTitle></CardHeader><CardContent>{dailyTrend.length ? `${dailyTrend.length} days` : 'No data'}</CardContent></Card>
        <Card><CardHeader><CardTitle>Hourly average</CardTitle></CardHeader><CardContent>{hourlyAvgProfile.length ? `${hourlyAvgProfile.length} hours` : 'No data'}</CardContent></Card>
        <Card><CardHeader><CardTitle>Weekday average</CardTitle></CardHeader><CardContent>{weekdayAvgProfile.length ? `${weekdayAvgProfile.length} weekdays` : 'No data'}</CardContent></Card>
      </div>
      {events.length ? (
        <Card><CardHeader><CardTitle>Calendar events</CardTitle></CardHeader><CardContent>{events.length} events</CardContent></Card>
      ) : null}
    </div>
  )
}
