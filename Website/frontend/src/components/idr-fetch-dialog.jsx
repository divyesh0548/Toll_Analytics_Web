import { useEffect, useMemo, useState } from 'react'
import { Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Dialog } from '@/components/ui/dialog'
import { SearchableSelect } from '@/components/ui/searchable-select'
import {
  getIdrStatus,
  importIdrDocuments,
  listIdrDocuments,
  listIdrIntervals,
  listIdrPlazas,
  listIdrScopes,
} from '@/lib/api'

const MONTH_NAMES = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
]

function formatTargetMonth(year, month) {
  const name = MONTH_NAMES[Number(month) - 1] || String(month)
  return `${name} ${year}`
}

function formatModified(value) {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('en-IN', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function monthOptionKey(interval, monthRow) {
  return [
    interval?.req_id || '',
    String(monthRow?.year || ''),
    String(monthRow?.month || ''),
  ].join('|')
}

function monthDocumentKey(month, documentId) {
  if (!month) return String(documentId)
  return `${month.key}|${documentId}`
}

export function IdrFetchDialog({
  open,
  onClose,
  plazaIdentifier,
  plazaLabel,
  year,
  month,
  jobUuid,
  inputSetUuid,
  rangeLabel,
  uploadSlots = [],
  onImported,
}) {
  const [configured, setConfigured] = useState(null)
  const [loadingMeta, setLoadingMeta] = useState(true)
  const [loadingIntervals, setLoadingIntervals] = useState(false)
  const [loadingDocuments, setLoadingDocuments] = useState(false)
  const [importing, setImporting] = useState(false)
  const [importProgress, setImportProgress] = useState(null)
  const [error, setError] = useState('')
  const [plazas, setPlazas] = useState([])
  const [scopes, setScopes] = useState([])
  const [idrPlaza, setIdrPlaza] = useState('')
  const [idrScope, setIdrScope] = useState('')
  const [monthKey, setMonthKey] = useState('')
  const [monthOptions, setMonthOptions] = useState([])
  const [documents, setDocuments] = useState([])
  const [selected, setSelected] = useState({})

  const slotOptions = useMemo(
    () =>
      (Array.isArray(uploadSlots) ? uploadSlots : []).map((slot) => ({
        value: slot.key,
        label: slot.label || slot.key,
      })),
    [uploadSlots],
  )

  const selectedMonth = useMemo(
    () => monthOptions.find((row) => row.key === monthKey) || null,
    [monthOptions, monthKey],
  )

  const selectedItems = useMemo(
    () =>
      Object.entries(selected)
        .filter(([, row]) => row?.checked && row?.slot)
        .map(([documentId, row]) => ({
          document_id: Number(row.document_id || documentId),
          slot: row.slot,
          file_name: row.file_name || '',
        })),
    [selected],
  )

  useEffect(() => {
    if (!open) return undefined
    let cancelled = false

    ;(async () => {
      try {
        const status = await getIdrStatus()
        if (cancelled) return
        const isConfigured = Boolean(status?.configured)
        setConfigured(isConfigured)
        if (!isConfigured) return
        const [plazaPayload, scopePayload] = await Promise.all([
          listIdrPlazas(),
          listIdrScopes(),
        ])
        if (cancelled) return
        setPlazas(Array.isArray(plazaPayload?.plazas) ? plazaPayload.plazas : [])
        setScopes(Array.isArray(scopePayload?.scopes) ? scopePayload.scopes : [])
      } catch (err) {
        if (cancelled) return
        setConfigured(false)
        setError(err?.message || 'Could not reach IDR integration')
      } finally {
        if (!cancelled) setLoadingMeta(false)
      }
    })()

    return () => {
      cancelled = true
    }
  }, [open])

  useEffect(() => {
    if (!open || !idrPlaza || !idrScope) {
      setLoadingIntervals(false)
      setMonthOptions([])
      setMonthKey('')
      setDocuments([])
      setSelected({})
      return undefined
    }
    let cancelled = false
    setLoadingIntervals(true)
    setError('')
    setMonthKey('')
    setDocuments([])
    setSelected({})
    listIdrIntervals({ plazaName: idrPlaza, scopeName: idrScope })
      .then((payload) => {
        if (cancelled) return
        const intervals = Array.isArray(payload?.intervals) ? payload.intervals : []
        const options = []
        for (const interval of intervals) {
          const months = Array.isArray(interval?.months) ? interval.months : []
          for (const monthRow of months) {
            const yearValue = String(monthRow?.year || '').trim()
            const monthValue = String(monthRow?.month || '').trim()
            if (!yearValue || !monthValue) continue
            const count = Number(monthRow?.uploaded_count)
            const countLabel = Number.isFinite(count)
              ? `${count} document${count === 1 ? '' : 's'}`
              : 'documents unknown'
            options.push({
              key: monthOptionKey(interval, monthRow),
              value: monthOptionKey(interval, monthRow),
              label: `${monthRow?.label || `${yearValue}-${monthValue}`} · ${countLabel}`,
              year: yearValue,
              month: monthValue,
              req_id: interval?.req_id || '',
              uploaded_count: Number.isFinite(count) ? count : null,
            })
          }
        }
        setMonthOptions(options)
      })
      .catch((err) => {
        if (cancelled) return
        setMonthOptions([])
        setError(err?.message || 'Could not load IDR months')
      })
      .finally(() => {
        if (!cancelled) setLoadingIntervals(false)
      })
    return () => {
      cancelled = true
    }
  }, [open, idrPlaza, idrScope])

  useEffect(() => {
    if (!open || !idrPlaza || !idrScope || !selectedMonth) {
      setLoadingDocuments(false)
      setDocuments([])
      return undefined
    }
    let cancelled = false
    setLoadingDocuments(true)
    setError('')
    setDocuments([])
    listIdrDocuments({
      plazaName: idrPlaza,
      scopeName: idrScope,
      year: selectedMonth.year,
      month: selectedMonth.month,
      reqId: selectedMonth.req_id || undefined,
    })
      .then((payload) => {
        if (cancelled) return
        const rows = Array.isArray(payload?.documents) ? payload.documents : []
        setDocuments(rows)
        setSelected((prev) => {
          const next = { ...prev }
          for (const row of rows) {
            const key = monthDocumentKey(selectedMonth, row.id)
            if (!next[key]) {
              next[key] = {
                document_id: Number(row.id),
                checked: false,
                slot: '',
                file_name: row.file_name || '',
                month_label: selectedMonth.label,
              }
            }
          }
          return next
        })
      })
      .catch((err) => {
        if (cancelled) return
        setDocuments([])
        setError(err?.message || 'Could not load IDR documents')
      })
      .finally(() => {
        if (!cancelled) setLoadingDocuments(false)
      })
    return () => {
      cancelled = true
    }
  }, [open, idrPlaza, idrScope, selectedMonth])

  function toggleDocument(documentKey, checked) {
    setSelected((prev) => {
      const current = prev[String(documentKey)] || {
        checked: false,
        slot: '',
        file_name: '',
      }
      return {
        ...prev,
        [String(documentKey)]: { ...current, checked },
      }
    })
  }

  function setDocumentSlot(documentKey, slot) {
    setSelected((prev) => {
      const current = prev[String(documentKey)] || {
        checked: false,
        slot: '',
        file_name: '',
      }
      return {
        ...prev,
        [String(documentKey)]: {
          ...current,
          slot,
          checked: Boolean(slot) ? true : current.checked,
        },
      }
    })
  }

  async function handleImport() {
    if (!plazaIdentifier) {
      setError('Select a File Upload plaza first')
      return
    }
    if (!selectedItems.length) {
      setError('Select at least one document and assign a File Upload slot')
      return
    }
    setImporting(true)
    setImportProgress({ current: 0, total: selectedItems.length })
    setError('')
    const imported = []
    const skipped = []
    const errors = []
    let latestResult = null

    try {
      for (let index = 0; index < selectedItems.length; index += 1) {
        const item = selectedItems[index]
        setImportProgress({ current: index + 1, total: selectedItems.length })
        const result = await importIdrDocuments({
          plazaIdentifier,
          year: inputSetUuid ? selectedMonth?.year : year || selectedMonth?.year,
          month: inputSetUuid ? selectedMonth?.month : month || selectedMonth?.month,
          jobUuid,
          inputSetUuid,
          items: [item],
        })
        latestResult = result
        imported.push(...(result?.imported || []))
        skipped.push(...(result?.skipped || []))
        errors.push(...(Array.isArray(result?.errors) ? result.errors : []))

        if ((result?.imported || []).length || (result?.skipped || []).length) {
          const importedId = Number(item.document_id)
          setSelected((prev) =>
            Object.fromEntries(
              Object.entries(prev).map(([key, row]) => [
                key,
                Number(row.document_id) === importedId
                  ? { ...row, checked: false }
                  : row,
              ]),
            ),
          )
        }
      }

      const finalResult = { ...latestResult, imported, skipped, errors }
      onImported?.(finalResult)
      if (errors.length) {
        setError(
          `Imported ${imported.length}; skipped ${skipped.length} already imported. Some failed: ${errors.slice(0, 3).join('; ')}`,
        )
      } else {
        onClose?.()
      }
    } catch (err) {
      if (latestResult) onImported?.({ ...latestResult, imported, skipped, errors })
      const message = err?.message || 'Import failed'
      setError(
        imported.length || skipped.length
          ? `Imported ${imported.length}; skipped ${skipped.length} already imported before the next import failed: ${message}`
          : message,
      )
    } finally {
      setImporting(false)
      setImportProgress(null)
    }
  }

  const canBrowse = configured === true && !loadingMeta
  const busy = loadingMeta || loadingIntervals || loadingDocuments || importing

  return (
    <Dialog
      open={open}
      onClose={importing ? undefined : onClose}
      title="Fetch from IDR"
      description="Browse IDR Portal plazas, scopes, and months as shown there. Assign each file to a File Upload slot. Local upload stays available."
      className="max-w-4xl"
    >
      <div className="space-y-4">
        <p className="text-small text-muted-foreground">
          Attach into File Upload:{' '}
          <span className="text-foreground">
            {plazaLabel || plazaIdentifier || '—'} · {rangeLabel || formatTargetMonth(year, month)}
          </span>
        </p>

        {loadingMeta ? (
          <p className="flex items-center gap-2 text-small text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" />
            Checking IDR connection…
          </p>
        ) : null}

        {configured === false && !loadingMeta ? (
          <p className="rounded-sm border border-destructive/40 bg-destructive/10 px-3 py-2 text-body">
            {error ||
              'IDR is not configured on the server. Set IDR_BASE_URL and IDR_API_KEY.'}
          </p>
        ) : null}

        {error && configured !== false ? (
          <p className="rounded-sm border border-destructive/40 bg-destructive/10 px-3 py-2 text-body">
            {error}
          </p>
        ) : null}

        {canBrowse ? (
          <>
            <div className="flex flex-wrap items-end gap-3">
              <label className="min-w-[14rem] flex-1 space-y-1">
                <span className="block text-small text-muted-foreground">IDR plaza</span>
                <SearchableSelect
                  options={plazas.map((row) => ({
                    value: row.plaza_name,
                    label: row.plaza_name,
                  }))}
                  value={idrPlaza}
                  onChange={setIdrPlaza}
                  placeholder="Select IDR plaza…"
                  searchPlaceholder="Search IDR plaza…"
                  disabled={busy}
                />
              </label>
              <label className="min-w-[14rem] flex-1 space-y-1">
                <span className="block text-small text-muted-foreground">IDR scope</span>
                <SearchableSelect
                  options={scopes.map((row) => ({
                    value: row.scope_name,
                    label: row.scope_name,
                  }))}
                  value={idrScope}
                  onChange={setIdrScope}
                  placeholder="Select IDR scope…"
                  searchPlaceholder="Search IDR scope…"
                  disabled={busy}
                />
              </label>
              <label className="min-w-[16rem] flex-1 space-y-1">
                <span className="block text-small text-muted-foreground">IDR month</span>
                <SearchableSelect
                  options={monthOptions}
                  value={monthKey}
                  onChange={setMonthKey}
                  placeholder={
                    loadingIntervals
                      ? 'Loading months…'
                      : idrPlaza && idrScope
                        ? 'Select month…'
                        : 'Select plaza and scope first'
                  }
                  searchPlaceholder="Search month…"
                  disabled={busy || !monthOptions.length}
                  emptyText={
                    idrPlaza && idrScope && !loadingIntervals
                      ? 'No months listed for this plaza and scope'
                      : 'No matches'
                  }
                />
              </label>
            </div>

            {selectedMonth && selectedMonth.uploaded_count === 0 ? (
              <p className="text-small text-muted-foreground">
                IDR reports zero documents for this month. You can still browse; the
                list below will be empty until files are uploaded in IDR.
              </p>
            ) : null}

            {loadingDocuments ? (
              <p className="flex items-center gap-2 text-small text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" />
                Loading documents…
              </p>
            ) : null}

            {!loadingDocuments && selectedMonth && documents.length === 0 ? (
              <p className="text-small text-muted-foreground">
                No documents available for this IDR month.
              </p>
            ) : null}

            {documents.length ? (
              <div className="overflow-x-auto rounded-sm border border-border">
                <table className="w-full min-w-[40rem] text-left text-small">
                  <thead className="border-b border-border bg-muted/40 text-muted-foreground">
                    <tr>
                      <th className="px-3 py-2 font-medium">Use</th>
                      <th className="px-3 py-2 font-medium">Document category</th>
                      <th className="px-3 py-2 font-medium">File</th>
                      <th className="px-3 py-2 font-medium">Modified</th>
                      <th className="px-3 py-2 font-medium">File Upload slot</th>
                    </tr>
                  </thead>
                  <tbody>
                    {documents.map((doc) => {
                      const documentKey = monthDocumentKey(selectedMonth, doc.id)
                      const state = selected[documentKey] || {
                        checked: false,
                        slot: '',
                      }
                      return (
                        <tr key={doc.id} className="border-b border-border last:border-0">
                          <td className="px-3 py-2 align-top">
                            <input
                              type="checkbox"
                              checked={Boolean(state.checked)}
                              disabled={importing}
                              onChange={(event) =>
                                toggleDocument(documentKey, event.target.checked)
                              }
                            />
                          </td>
                          <td className="px-3 py-2 align-top">
                            {doc.document_type || '—'}
                          </td>
                          <td className="px-3 py-2 align-top break-all">
                            {doc.file_name || `document ${doc.id}`}
                          </td>
                          <td className="px-3 py-2 align-top whitespace-nowrap text-muted-foreground">
                            {formatModified(doc.modified_time)}
                          </td>
                          <td className="px-3 py-2 align-top">
                            <SearchableSelect
                              options={slotOptions}
                              value={state.slot || ''}
                              onChange={(value) => setDocumentSlot(documentKey, value)}
                              placeholder="Assign slot…"
                              searchPlaceholder="Search slot…"
                              disabled={importing || !slotOptions.length}
                              className="min-w-[12rem]"
                            />
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            ) : null}

            <div className="flex flex-wrap items-center justify-end gap-2 pt-1">
              {selectedItems.length ? (
                <p className="mr-auto text-small text-muted-foreground">
                  Selected across months: {selectedItems.length} file
                  {selectedItems.length === 1 ? '' : 's'}
                </p>
              ) : null}
              <Button type="button" variant="outline" disabled={importing} onClick={onClose}>
                Cancel
              </Button>
              <Button
                type="button"
                disabled={
                  importing ||
                  !plazaIdentifier ||
                  !selectedItems.length ||
                  !slotOptions.length
                }
                onClick={handleImport}
              >
                {importing ? (
                  <span className="inline-flex items-center gap-2">
                    <Loader2 className="h-4 w-4 animate-spin" />
                    Importing {importProgress?.current || 0}/
                    {importProgress?.total || selectedItems.length}…
                  </span>
                ) : (
                  `Import selected (${selectedItems.length})`
                )}
              </Button>
            </div>
          </>
        ) : null}
      </div>
    </Dialog>
  )
}
