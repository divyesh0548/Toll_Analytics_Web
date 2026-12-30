import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { SearchableSelect } from '@/components/ui/searchable-select'
import { Kpi } from '@/components/plaza/numbers-tabs'

const PERIODS = [
  { value: 'mtd', label: 'MTD' },
  { value: 'ytd', label: 'YTD' },
  { value: 'fy', label: 'FY' },
  { value: 'custom', label: 'Custom' },
]

function compactNumber(value) {
  const number = Number(value)
  return Number.isFinite(number) ? number.toLocaleString('en-IN') : '—'
}

export function PeriodRangeControls({
  period,
  appliedPeriod,
  onPeriodChange,
  draft,
  appliedRange,
  onDraftChange,
  onApply,
  availability,
  disabled = false,
}) {
  const defaults = availability?.defaults?.[period]
  const start = draft?.start ?? defaults?.start ?? ''
  const end = draft?.end ?? defaults?.end ?? ''

  return (
    <div className="flex flex-wrap items-end gap-3 rounded-sm border border-border bg-muted/40 p-3">
      <label className="w-40 space-y-1">
        <span className="block text-small text-muted-foreground">Period</span>
        <SearchableSelect
          options={PERIODS}
          value={period}
          onChange={onPeriodChange}
          disabled={disabled}
        />
      </label>
      {period === 'custom' ? (
        <>
          <label className="space-y-1">
            <span className="block text-small text-muted-foreground">Start</span>
            <input
              type="date"
              value={start}
              disabled={disabled}
              onChange={(event) => onDraftChange?.({ start: event.target.value, end })}
              className="h-9 rounded-sm border border-input bg-background px-3 text-body"
            />
          </label>
          <label className="space-y-1">
            <span className="block text-small text-muted-foreground">End</span>
            <input
              type="date"
              value={end}
              disabled={disabled}
              onChange={(event) => onDraftChange?.({ start, end: event.target.value })}
              className="h-9 rounded-sm border border-input bg-background px-3 text-body"
            />
          </label>
          <Button type="button" disabled={disabled || !start || !end} onClick={onApply}>
            Apply
          </Button>
        </>
      ) : appliedPeriod ? (
        <p className="pb-2 text-small text-muted-foreground">
          Applied: {PERIODS.find((item) => item.value === appliedPeriod)?.label || appliedPeriod}
          {appliedRange?.start && appliedRange?.end ? ` · ${appliedRange.start} to ${appliedRange.end}` : ''}
        </p>
      ) : null}
    </div>
  )
}

export function PlazaNumbersDashboard({
  data,
  period,
  appliedPeriod,
  onPeriodChange,
  rangeDraft,
  appliedRange,
  onRangeDraftChange,
  onApplyRange,
  layout,
  onLayoutChange,
  loading = false,
}) {
  const summary = data?.summary || {}

  return (
    <div className="space-y-3">
      <PeriodRangeControls
        period={period}
        appliedPeriod={appliedPeriod}
        onPeriodChange={onPeriodChange}
        draft={rangeDraft}
        appliedRange={appliedRange}
        onDraftChange={onRangeDraftChange}
        onApply={onApplyRange}
        availability={data?.availability}
        disabled={loading}
      />
      <div className="flex justify-end">
        <div className="flex gap-1 rounded-sm border border-border p-1">
          {['overview', 'detail'].map((option) => (
            <button
              key={option}
              type="button"
              onClick={() => onLayoutChange?.(option)}
              className={`rounded-sm px-3 py-1 text-small ${layout === option ? 'bg-muted text-foreground' : 'text-muted-foreground'}`}
            >
              {option === 'overview' ? 'Overview' : 'Detail'}
            </button>
          ))}
        </div>
      </div>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Kpi label="Transactions" value={compactNumber(summary.total_transactions)} accent="traffic" />
        <Kpi label="Revenue" value={compactNumber(summary.total_revenue)} accent="revenue" />
        <Kpi label="Paid transactions" value={compactNumber(summary.paid_transactions)} />
        <Kpi label="Average ticket" value={compactNumber(summary.average_ticket)} />
      </div>
      {data?.daily_trend?.length ? (
        <Card>
          <CardHeader>
            <CardTitle>Daily trend</CardTitle>
          </CardHeader>
          <CardContent>
            <div className="max-h-72 overflow-auto">
              <table className="dashboard-table">
                <thead><tr><th>Date</th><th className="num">Transactions</th><th className="num">Revenue</th></tr></thead>
                <tbody>
                  {data.daily_trend.map((row, index) => (
                    <tr key={`${row.date || row.label || index}`}>
                      <td>{row.date || row.label || '—'}</td>
                      <td className="num">{compactNumber(row.transactions ?? row.txn_count)}</td>
                      <td className="num">{compactNumber(row.revenue)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </CardContent>
        </Card>
      ) : null}
    </div>
  )
}
