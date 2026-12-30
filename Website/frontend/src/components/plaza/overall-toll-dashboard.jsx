import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Kpi } from '@/components/plaza/numbers-tabs'

function numberValue(value) {
  const number = Number(value)
  return Number.isFinite(number) ? number.toLocaleString('en-IN') : '—'
}

export function canShowYoy(data) {
  return Boolean(data?.yoy || data?.year_over_year || data?.comparison)
}

export function OverallTollDashboard({ data, showYoy = false, period }) {
  const summary = data?.summary || {}
  return (
    <div className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Kpi label="Transactions" value={numberValue(summary.total_transactions)} accent="traffic" />
        <Kpi label="Revenue" value={numberValue(summary.total_revenue)} accent="revenue" />
        <Kpi label="Paid transactions" value={numberValue(summary.paid_transactions)} />
        <Kpi label="Average ticket" value={numberValue(summary.average_ticket)} />
      </div>
      {showYoy ? (
        <Card>
          <CardHeader><CardTitle>Year-on-year comparison</CardTitle></CardHeader>
          <CardContent><p className="text-body text-muted-foreground">Comparison data is available in the selected period.</p></CardContent>
        </Card>
      ) : null}
      {period ? <p className="text-small text-muted-foreground">Period: {period}</p> : null}
    </div>
  )
}
