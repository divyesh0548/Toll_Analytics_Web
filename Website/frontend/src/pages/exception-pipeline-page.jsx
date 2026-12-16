import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowLeft, Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Dialog } from '@/components/ui/dialog'
import { PageHeader } from '@/components/ui/page-header'
import { SearchableSelect } from '@/components/ui/searchable-select'
import { MappingConfigDialog } from '@/components/mapping-config-dialog'
import { PlazaReferenceFilesDialog } from '@/components/plaza-reference-files-dialog'
import { IdrFetchDialog } from '@/components/idr-fetch-dialog'
import { LocalOutputDownloads } from '@/components/local-output-downloads'
import { useAuth } from '@/components/auth-provider'
import { useToast } from '@/components/toast-provider'
import {
  createExceptionPipelineBatch,
  deleteExceptionPipelineInput,
  downloadExceptionPipelineInput,
  getExceptionPipelineBatch,
  getAnnexureServerDefaults,
  getExceptionPipelineCatalog,
  getExceptionPipelinePeriod,
  getExceptionPipelinePeriods,
  listExceptionPipelineBatches,
  listPlazas,
  startExceptionPipelineBatch,
  stopExceptionPipelineBatch,
  resumeInterruptedPipelineBatch,
  uploadExceptionPipelineInput,
} from '@/lib/api'
import { formatRuntimeHoursMinutes } from '@/lib/utils'

function batchIsActive(batch) {
  if (!batch) return false
  if (['queued', 'running'].includes(String(batch.status || ''))) return true
  return ['queued', 'running'].includes(String(batch.analytics?.status || ''))
}

function pickBatchForPeriod(batches, year, month) {
  const y = Number(year)
  const m = Number(month)
  const matches = (Array.isArray(batches) ? batches : []).filter((b) => {
    if (Number(b.year) !== y || Number(b.month) !== m) return false
    return batchIsActive(b) || String(b.status || '') === 'interrupted'
  })
  if (!matches.length) return null
  return matches[0]
}

function monthPeriodKey(year, month) {
  return `${Number(year)}-${String(Number(month)).padStart(2, '0')}`
}

function formatCoverageDuration(periods) {
  const byYear = new Map()
  for (const period of periods || []) {
    const year = Number(period.year)
    const month = Number(period.month)
    if (!byYear.has(year)) byYear.set(year, [])
    byYear.get(year).push(month)
  }
  return Array.from(byYear.entries())
    .sort(([left], [right]) => left - right)
    .map(([year, months]) => {
      const ordered = Array.from(new Set(months)).sort((a, b) => a - b)
      const ranges = []
      let start = ordered[0]
      let end = start
      for (const month of ordered.slice(1)) {
        if (month === end + 1) {
          end = month
          continue
        }
        ranges.push(start === end ? MONTHS[start - 1].label : `${MONTHS[start - 1].label}–${MONTHS[end - 1].label}`)
        start = end = month
      }
      if (start != null) {
        ranges.push(start === end ? MONTHS[start - 1].label : `${MONTHS[start - 1].label}–${MONTHS[end - 1].label}`)
      }
      return `${ranges.join(', ')} ${year}`
    })
    .join(' · ')
}

const FULL_EXEMPT_CODE = 'full_exempt_e1_e2_e3_e13_e14'
const E15_CODE = 'e15'

const MONTHS = [
  { value: 1, label: 'Jan' },
  { value: 2, label: 'Feb' },
  { value: 3, label: 'Mar' },
  { value: 4, label: 'Apr' },
  { value: 5, label: 'May' },
  { value: 6, label: 'Jun' },
  { value: 7, label: 'Jul' },
  { value: 8, label: 'Aug' },
  { value: 9, label: 'Sep' },
  { value: 10, label: 'Oct' },
  { value: 11, label: 'Nov' },
  { value: 12, label: 'Dec' },
]

export function ExceptionPipelinePage() {
  const { showToast } = useToast()
  const { canWrite, publishExceptionResults } = useAuth()
  const [configOpen, setConfigOpen] = useState(false)
  const [filesOpen, setFilesOpen] = useState(false)
  const [idrOpen, setIdrOpen] = useState(false)
  const now = new Date()
  const [plazas, setPlazas] = useState([])
  const [catalog, setCatalog] = useState(null)
  const [plazaIdentifier, setPlazaIdentifier] = useState('')
  const [year, setYear] = useState(now.getFullYear())
  const [month, setMonth] = useState(now.getMonth() + 1)
  const [selectedMonths, setSelectedMonths] = useState([now.getMonth() + 1])
  const [coverage, setCoverage] = useState([])
  const [periodsByMonth, setPeriodsByMonth] = useState({})
  const [referenceStatuses, setReferenceStatuses] = useState({})
  const [selectedCodes, setSelectedCodes] = useState([])
  const [runAnalytics, setRunAnalytics] = useState(true)
  const [runDisplayName, setRunDisplayName] = useState('')
  const [pendingByMonth, setPendingByMonth] = useState({})
  const [pendingRemoveIds, setPendingRemoveIds] = useState(() => new Set())
  const [runs, setRuns] = useState([])
  const [actionBatchUuid, setActionBatchUuid] = useState('')
  const [busy, setBusy] = useState(false)
  const [starting, setStarting] = useState(false)
  const [periodLoading, setPeriodLoading] = useState(false)
  const [stopConfirmOpen, setStopConfirmOpen] = useState(false)
  const [exemptPromptOpen, setExemptPromptOpen] = useState(false)
  const [startAfterExemptPrompt, setStartAfterExemptPrompt] = useState(false)
  const [error, setError] = useState('')
  const selectedMonthsKey = selectedMonths.join(',')

  const uploadSlots = useMemo(
    () => (catalog?.input_slots || []).filter((s) => s.user_upload),
    [catalog],
  )
  const selectedPeriodData = selectedMonths
    .map((selectedMonth) => periodsByMonth[monthPeriodKey(year, selectedMonth)])
    .filter(Boolean)
  const period = periodsByMonth[monthPeriodKey(year, month)] || null
  const programs = useMemo(() => {
    if (!selectedMonths.length || selectedPeriodData.length !== selectedMonths.length) {
      return []
    }
    const first = selectedPeriodData[0]?.programs || []
    return first.map((program) => {
      const versions = selectedPeriodData
        .map((data) => (data.programs || []).find((item) => item.code === program.code))
        .filter(Boolean)
      return {
        ...program,
        enabled:
          versions.length === selectedMonths.length &&
          versions.every((item) => item.enabled),
        missing_slots: Array.from(
          new Set(versions.flatMap((item) => item.missing_slots || [])),
        ),
      }
    })
  }, [selectedMonths, selectedPeriodData])
  const pendingEntries = useMemo(
    () =>
      Object.entries(pendingByMonth).flatMap(([periodMonth, slots]) =>
        Object.entries(slots || {})
          .filter(([, files]) => Array.isArray(files) && files.length > 0)
          .map(([slotKey, files]) => ({ periodMonth, slotKey, files })),
      ),
    [pendingByMonth],
  )
  const pendingCount = pendingEntries.reduce(
    (sum, entry) => sum + entry.files.length,
    0,
  )
  const activePendingBySlot = pendingByMonth[monthPeriodKey(year, month)] || {}
  const removeCount = pendingRemoveIds.size
  const hasUnsavedChanges = pendingCount > 0 || removeCount > 0
  const selectedRunBatches = runs.filter(
    (run) => Number(run.year) === Number(year) && selectedMonths.includes(Number(run.month)),
  )
  const selectedRunActive = selectedRunBatches.some(batchIsActive)
  const selectedRunInterrupted = selectedRunBatches.some(
    (run) => String(run.status || '') === 'interrupted',
  )

  useEffect(() => {
    let active = true
    ;(async () => {
      try {
        const [plazaRes, cat] = await Promise.all([
          listPlazas(),
          getExceptionPipelineCatalog(),
        ])
        if (!active) return
        setPlazas(plazaRes.plazas || plazaRes || [])
        setCatalog(cat)
      } catch (err) {
        if (active) setError(err.message || 'Failed to load catalog')
      }
    })()
    return () => {
      active = false
    }
  }, [])

  useEffect(() => {
    setPendingByMonth({})
    setPendingRemoveIds(new Set())
    setPeriodsByMonth({})
    setRuns([])
    setActionBatchUuid('')
  }, [plazaIdentifier])

  useEffect(() => {
    if (!plazaIdentifier) {
      setCoverage([])
      return undefined
    }
    let active = true
    getExceptionPipelinePeriods(plazaIdentifier)
      .then((data) => {
        if (active) setCoverage(data.periods || [])
      })
      .catch(() => {
        if (active) setCoverage([])
      })
    return () => {
      active = false
    }
  }, [plazaIdentifier])

  useEffect(() => {
    if (!plazaIdentifier || !selectedMonths.length) {
      setPeriodsByMonth({})
      setRuns([])
      setPeriodLoading(false)
      return undefined
    }
    let active = true
    setPeriodLoading(true)
    ;(async () => {
      try {
        // Skip ETC scrape-count work on the first paint — that download/parse
        // can take many seconds. Load it in the background after the page is usable.
        const [periodResults, batchesRes] = await Promise.all([
          Promise.all(
            selectedMonths.map((selectedMonth) =>
              getExceptionPipelinePeriod({
                plazaIdentifier,
                year,
                month: selectedMonth,
                pruneMissing: true,
                includeScrapePreview: false,
              }),
            ),
          ),
          listExceptionPipelineBatches({ plazaIdentifier }),
        ])
        if (!active) return
        setPeriodsByMonth((prev) => ({
          ...prev,
          ...Object.fromEntries(
            periodResults.map((data) => [monthPeriodKey(data.year, data.month), data]),
          ),
        }))
        const restoredRuns = selectedMonths
          .map((selectedMonth) =>
            pickBatchForPeriod(batchesRes?.batches, year, selectedMonth),
          )
          .filter(Boolean)
        setRuns(restoredRuns)
        const availableByMonth = periodResults.map(
          (data) => new Set((data.programs || []).filter((p) => p.enabled).map((p) => p.code)),
        )
        const commonAvailable = availableByMonth.length
          ? Array.from(availableByMonth[0]).filter((code) =>
              availableByMonth.every((codes) => codes.has(code)),
            )
          : []
        setSelectedCodes((prev) => {
          const retained = prev.filter((code) => commonAvailable.includes(code))
          return retained.length ? retained : commonAvailable
        })
        const restored = restoredRuns[0]
        if (restored) {
          setRunDisplayName(restored.display_name || '')
          setRunAnalytics(Boolean(restored.analytics_job_uuid || restored.analytics))
        }
        setError('')
        const prunedCount = periodResults.reduce(
          (sum, data) => sum + Number(data.pruned_missing_files || 0),
          0,
        )
        if (prunedCount > 0) {
          showToast(
            `${prunedCount} stored file${
              prunedCount === 1 ? ' was' : 's were'
            } removed because the object is no longer in storage. Re-upload those slots.`,
            'error',
          )
          getExceptionPipelinePeriods(plazaIdentifier)
            .then((data) => {
              if (active) setCoverage(data.periods || [])
            })
            .catch(() => {})
        }
      } catch (err) {
        if (active) {
          setPeriodsByMonth({})
          setError(err.message || 'Failed to load period')
        }
      } finally {
        if (active) setPeriodLoading(false)
      }
      if (!active) return
      try {
        const previewData = await getExceptionPipelinePeriod({
          plazaIdentifier,
          year,
          month,
          pruneMissing: false,
          includeScrapePreview: true,
        })
        if (!active) return
        setPeriodsByMonth((prev) => {
          const key = monthPeriodKey(year, month)
          const current = prev[key]
          if (!current) return prev
          if (
            Number(current.year) !== Number(year) ||
            Number(current.month) !== Number(month) ||
            current.plaza_identifier !== plazaIdentifier
          ) {
            return prev
          }
          return {
            ...prev,
            [key]: {
              ...current,
              scrape_preview: previewData.scrape_preview || {},
            },
          }
        })
      } catch {
        /* scrape counts are optional UI text */
      }
    })()
    return () => {
      active = false
    }
  }, [plazaIdentifier, year, selectedMonthsKey, month, showToast])

  useEffect(() => {
    const activeRuns = runs.filter(batchIsActive)
    if (!activeRuns.length) return undefined
    const timer = setInterval(async () => {
      try {
        const updatedRuns = await Promise.all(
          activeRuns.map((run) => getExceptionPipelineBatch(run.batch_uuid)),
        )
        const runMap = new Map(updatedRuns.map((data) => [data.batch.batch_uuid, data.batch]))
        setRuns((prev) => prev.map((run) => runMap.get(run.batch_uuid) || run))
        if (plazaIdentifier) {
          const periodResults = await Promise.all(
            selectedMonths.map((selectedMonth) =>
              getExceptionPipelinePeriod({
                plazaIdentifier,
                year,
                month: selectedMonth,
                pruneMissing: false,
                includeScrapePreview: false,
              }),
            ),
          )
          setPeriodsByMonth((prev) => ({
            ...prev,
            ...Object.fromEntries(
              periodResults.map((data) => [
                monthPeriodKey(data.year, data.month),
                {
                  ...data,
                  scrape_preview:
                    prev[monthPeriodKey(data.year, data.month)]?.scrape_preview ||
                    data.scrape_preview || {},
                },
              ]),
            ),
          }))
        }
      } catch {
        /* ignore poll errors */
      }
    }, 1500)
    return () => clearInterval(timer)
  }, [
    runs.map((run) => `${run.batch_uuid}:${run.status}:${run.analytics?.status || ''}`).join(','),
    plazaIdentifier,
    year,
    selectedMonthsKey,
  ])

  async function refreshPeriod({ includeScrapePreview = false } = {}) {
    if (!plazaIdentifier) return
    const monthsToRefresh = selectedMonths.length ? selectedMonths : [month]
    const results = await Promise.all(
      monthsToRefresh.map((selectedMonth) =>
        getExceptionPipelinePeriod({
          plazaIdentifier,
          year,
          month: selectedMonth,
          pruneMissing: false,
          includeScrapePreview: includeScrapePreview && selectedMonth === month,
        }),
      ),
    )
    setPeriodsByMonth((prev) => ({
      ...prev,
      ...Object.fromEntries(
        results.map((data) => [
          monthPeriodKey(data.year, data.month),
          {
            ...data,
            scrape_preview:
              Number(data.month) === Number(month)
                ? data.scrape_preview ||
                  prev[monthPeriodKey(data.year, data.month)]?.scrape_preview ||
                  {}
                : prev[monthPeriodKey(data.year, data.month)]?.scrape_preview || {},
          },
        ]),
      ),
    }))
    return results.find((data) => Number(data.month) === Number(month)) || results[0]
  }

  function fileKey(file) {
    return `${file.name}::${file.size}::${file.lastModified}`
  }

  function stageFiles(slotKey, fileList) {
    const incoming = Array.from(fileList || [])
    if (!incoming.length) return
    const periodKey = monthPeriodKey(year, month)
    setPendingByMonth((prev) => {
      const slots = prev[periodKey] || {}
      const existing = slots[slotKey] || []
      const seen = new Set(existing.map(fileKey))
      const merged = [...existing]
      for (const file of incoming) {
        const key = fileKey(file)
        if (seen.has(key)) continue
        seen.add(key)
        merged.push(file)
      }
      return { ...prev, [periodKey]: { ...slots, [slotKey]: merged } }
    })
    setError('')
  }

  function removePendingFile(slotKey, file) {
    const periodKey = monthPeriodKey(year, month)
    setPendingByMonth((prev) => {
      const slots = prev[periodKey] || {}
      const existing = slots[slotKey] || []
      const nextFiles = existing.filter((f) => fileKey(f) !== fileKey(file))
      const nextSlots = { ...slots }
      if (nextFiles.length) nextSlots[slotKey] = nextFiles
      else delete nextSlots[slotKey]
      const next = { ...prev }
      if (Object.keys(nextSlots).length) next[periodKey] = nextSlots
      else delete next[periodKey]
      return next
    })
  }

  function stageRemoveUploaded(fileId) {
    setPendingRemoveIds((prev) => {
      const next = new Set(prev)
      next.add(fileId)
      return next
    })
    setError('')
  }

  function undoRemoveUploaded(fileId) {
    setPendingRemoveIds((prev) => {
      const next = new Set(prev)
      next.delete(fileId)
      return next
    })
  }

  async function handleDownloadUploaded(fileId) {
    setError('')
    try {
      const data = await downloadExceptionPipelineInput(fileId)
      if (data?.download_url) {
        window.open(data.download_url, '_blank', 'noopener,noreferrer')
      } else {
        setError('Download URL missing')
      }
    } catch (err) {
      setError(err.message || 'Download failed')
    }
  }

  async function handleSaveChanges() {
    if (!plazaIdentifier || !hasUnsavedChanges) return
    setBusy(true)
    setError('')
    try {
      let removed = 0
      let uploaded = 0
      for (const fileId of pendingRemoveIds) {
        await deleteExceptionPipelineInput(fileId)
        removed += 1
      }
      for (const entry of pendingEntries) {
        const [uploadYear, uploadMonth] = entry.periodMonth.split('-').map(Number)
        for (const file of entry.files) {
          await uploadExceptionPipelineInput({
            plazaIdentifier,
            year: uploadYear,
            month: uploadMonth,
            slot: entry.slotKey,
            file,
          })
          uploaded += 1
        }
      }
      setPendingByMonth({})
      setPendingRemoveIds(new Set())
      await refreshPeriod()
      const coverageData = await getExceptionPipelinePeriods(plazaIdentifier)
      setCoverage(coverageData.periods || [])
      const bits = []
      if (uploaded) {
        bits.push(
          uploaded === 1 ? 'uploaded 1 file' : `uploaded ${uploaded} files`,
        )
      }
      if (removed) {
        bits.push(
          removed === 1 ? 'removed 1 file' : `removed ${removed} files`,
        )
      }
      showToast(
        bits.length
          ? `Saved: ${bits.join(', ')}. Choose checks below, then start the process.`
          : 'Saved.',
      )
    } catch (err) {
      setError(err.message || 'Save failed')
    } finally {
      setBusy(false)
    }
  }

  const hasExemptFinal =
    selectedPeriodData.length === selectedMonths.length &&
    selectedPeriodData.every((data) =>
      (data.files || []).some((f) => f.slot === 'full_exempt_final'),
    )
  const fullExemptProgram = programs.find((p) => p.code === FULL_EXEMPT_CODE)

  function scrapeVehicleText(code) {
    const preview = period?.scrape_preview
    const row = code === 'e05' ? preview?.e05 : code === 'e06' ? preview?.e06 : null
    if (!row) return ''
    if (row.error) return row.error
    if (row.vehicles == null || row.vehicles === undefined) return ''
    const count = Number(row.vehicles || 0).toLocaleString()
    if (!row.live) {
      return code === 'e05'
        ? 'Scraped file uploaded — no live IHMCL scrape.'
        : 'Scraped file uploaded — no live permit scrape.'
    }
    if (code === 'e06') {
      const hits = Number(row.cache_hits || 0)
      if (hits > 0) {
        return `Live permit scrape: ${count} vehicles (${hits.toLocaleString()} already stored).`
      }
      return `Live permit scrape: ${count} vehicles.`
    }
    if (row.basis === 'two_axle') {
      return `Live IHMCL scrape: ${count} unique vehicles (2-axle and above).`
    }
    return `Live IHMCL scrape: up to ${count} unique vehicles from the ETC file. The invalid 2-axle rows are the ones scraped.`
  }

  function slotLabel(slot) {
    const match = (catalog?.input_slots || []).find((s) => s.key === slot)
    return match?.label || slot
  }

  function e15CanBeChosen(program) {
    if (!program) return false
    const missing = program.missing_slots || []
    if (program.enabled) return true
    return missing.length > 0 && missing.every((slot) => slot === 'full_exempt_final')
  }

  function openExemptPrompt(thenStart) {
    setStartAfterExemptPrompt(Boolean(thenStart))
    setExemptPromptOpen(true)
  }

  function closeExemptPrompt() {
    setExemptPromptOpen(false)
    setStartAfterExemptPrompt(false)
  }

  function toggleProgram(code, enabled) {
    if (code === E15_CODE) {
      const program = programs.find((p) => p.code === E15_CODE)
      if (selectedCodes.includes(E15_CODE)) {
        setSelectedCodes((prev) => prev.filter((c) => c !== E15_CODE))
        return
      }
      if (!e15CanBeChosen(program)) return
      if (!hasExemptFinal && !selectedCodes.includes(FULL_EXEMPT_CODE)) {
        openExemptPrompt(false)
        return
      }
      setSelectedCodes((prev) => [...prev, E15_CODE])
      return
    }
    if (!enabled) return
    setSelectedCodes((prev) =>
      prev.includes(code) ? prev.filter((c) => c !== code) : [...prev, code],
    )
  }

  const analyticsReady =
    selectedPeriodData.length === selectedMonths.length &&
    selectedPeriodData.every((data) => Boolean(data.analytics_ready))
  const shouldRunAnalytics = runAnalytics && analyticsReady
  const fullExemptSelected = selectedCodes.includes(FULL_EXEMPT_CODE)
  const ratesBlockRun = Boolean(
    fullExemptSelected &&
      selectedMonths.some((selectedMonth) => {
        const monthData = periodsByMonth[monthPeriodKey(year, selectedMonth)]
        const hasUploadedRates = (monthData?.present_slots || []).includes('rates')
        return (
          !hasUploadedRates &&
          referenceStatuses[String(selectedMonth)] &&
          !referenceStatuses[String(selectedMonth)].rates?.exists
        )
      }),
  )
  const referenceBlockMessage = ratesBlockRun
    ? 'A Rates workbook covering each selected month is required. Upload or attach one with Configure rates and other files.'
      : ''
  const canStart =
    Boolean(plazaIdentifier) &&
    selectedMonths.length > 0 &&
    selectedPeriodData.length === selectedMonths.length &&
    Boolean(runDisplayName.trim()) &&
    !periodLoading &&
    !hasUnsavedChanges &&
    !referenceBlockMessage &&
    !selectedRunActive &&
    !selectedRunInterrupted &&
    (selectedCodes.length > 0 || shouldRunAnalytics)
  const mappedPipelineKey =
    catalog?.plaza_identifier_to_pipeline_key?.[plazaIdentifier] || ''

  useEffect(() => {
    if (!plazaIdentifier || !mappedPipelineKey || !selectedMonths.length) {
      setReferenceStatuses({})
      return undefined
    }
    let cancelled = false
    Promise.all(
      selectedMonths.map(async (selectedMonth) => ({
        month: selectedMonth,
        data: await getAnnexureServerDefaults(
          mappedPipelineKey,
          plazaIdentifier,
          year,
          selectedMonth,
        ),
      })),
    )
      .then((results) => {
        if (!cancelled) {
          setReferenceStatuses(
            Object.fromEntries(results.map(({ month: m, data }) => [String(m), data])),
          )
        }
      })
      .catch(() => {
        if (!cancelled) setReferenceStatuses({})
      })
    return () => {
      cancelled = true
    }
  }, [plazaIdentifier, mappedPipelineKey, year, selectedMonthsKey, filesOpen])
  const actionRun = runs.find((run) => run.batch_uuid === actionBatchUuid)

  const selectableProgramCodes = programs.flatMap((program) => {
    if (program.code === E15_CODE) return []
    return program.enabled ? [program.code] : []
  })
  const e15Program = programs.find((program) => program.code === E15_CODE)
  if (
    e15Program &&
    e15CanBeChosen(e15Program) &&
    (hasExemptFinal || selectableProgramCodes.includes(FULL_EXEMPT_CODE))
  ) {
    selectableProgramCodes.push(E15_CODE)
  }
  const allQueriesSelected =
    selectableProgramCodes.length > 0 &&
    selectableProgramCodes.every((code) => selectedCodes.includes(code))

  function toggleAllQueries() {
    setSelectedCodes(allQueriesSelected ? [] : selectableProgramCodes)
    setError('')
  }

  function stepStatusText(step) {
    const progress = String(step?.progress_message || '').trim()
    const status = String(step?.status || '')
    if (['queued', 'starting'].includes(status)) {
      return /download/i.test(progress) ? progress : 'Downloading input files…'
    }
    if (status === 'running' && /download/i.test(progress)) return progress
    return status
  }

  async function startWithCodes(codes) {
    if (!runDisplayName.trim()) {
      setError('Enter a name for this run.')
      return
    }
    if (!selectedMonths.length) {
      setError('Select at least one month.')
      return
    }
    setBusy(true)
    setStarting(true)
    setError('')
    setRuns((prev) =>
      prev.filter(
        (run) =>
          Number(run.year) !== Number(year) ||
          !selectedMonths.includes(Number(run.month)) ||
          batchIsActive(run) ||
          String(run.status || '') === 'interrupted',
      ),
    )
    const launched = []
    try {
      for (const selectedMonth of selectedMonths) {
        const placeholderUuid = `starting-${year}-${selectedMonth}`
        setRuns((prev) => [
          ...prev,
          {
            batch_uuid: placeholderUuid,
            year,
            month: selectedMonth,
            display_name: runDisplayName.trim(),
            status: 'starting',
            progress_message: 'Starting process… Downloading input files…',
            steps: codes.map((code) => ({
              program_code: code,
              status: 'queued',
              progress_message: 'Downloading input files…',
            })),
            analytics: shouldRunAnalytics
              ? {
                  label: period?.analytics_label || 'Plaza analytics (VRN / ETC)',
                  status: 'queued',
                  progress_message: 'Downloading input files…',
                }
              : null,
          },
        ])
        const created = await createExceptionPipelineBatch({
          plaza_identifier: plazaIdentifier,
          display_name: runDisplayName.trim(),
          year,
          month: selectedMonth,
          program_codes: codes,
          continue_on_failure: true,
          run_analytics: shouldRunAnalytics,
        })
        const started = await startExceptionPipelineBatch(created.batch.batch_uuid, {
          shouldRunAnalytics,
        })
        launched.push(started.batch)
        setRuns((prev) => [
          ...prev.filter((run) => run.batch_uuid !== placeholderUuid),
          started.batch,
        ])
      }
      showToast(
        `Started ${launched.length} monthly run${launched.length === 1 ? '' : 's'}${
          codes.length ? ` with ${codes.length} exception check${codes.length === 1 ? '' : 's'}` : ''
        }${shouldRunAnalytics ? ' and plaza analytics' : ''}.`,
      )
    } catch (err) {
      setRuns((prev) => prev.filter((run) => run.status !== 'starting'))
      if (launched.length) {
        showToast(`Started ${launched.length} monthly run(s); another month could not start.`, 'warning')
      }
      setError(err.message || 'Could not start processing')
    } finally {
      setBusy(false)
      setStarting(false)
    }
  }

  async function handleStart() {
    if (!canStart) return
    if (
      selectedCodes.includes(E15_CODE) &&
      !hasExemptFinal &&
      !selectedCodes.includes(FULL_EXEMPT_CODE)
    ) {
      openExemptPrompt(true)
      return
    }
    await startWithCodes(selectedCodes)
  }

  function confirmRunFullExemptWithE15() {
    if (!fullExemptProgram?.enabled) return
    const codes = Array.from(
      new Set([...selectedCodes, FULL_EXEMPT_CODE, E15_CODE]),
    )
    setSelectedCodes(codes)
    const shouldStart = startAfterExemptPrompt
    closeExemptPrompt()
    if (shouldStart) {
      void startWithCodes(codes)
    }
  }

  async function handleResumeInterrupted(batchUuid) {
    if (!batchUuid) return
    setBusy(true)
    setError('')
    try {
      const data = await resumeInterruptedPipelineBatch(batchUuid)
      setRuns((prev) => prev.map((run) => (run.batch_uuid === batchUuid ? data.batch : run)))
      showToast(`Process for ${data.batch.year}-${String(data.batch.month).padStart(2, '0')} queued again.`)
    } catch (err) {
      setError(err.message || 'Could not run the interrupted process')
    } finally {
      setBusy(false)
    }
  }

  async function handleRemoveInterrupted(batchUuid) {
    if (!batchUuid) return
    setBusy(true)
    setError('')
    try {
      const data = await stopExceptionPipelineBatch(batchUuid)
      setRuns((prev) => prev.map((run) => (run.batch_uuid === batchUuid ? data.batch : run)))
      showToast('Interrupted process removed. Uploaded files were kept.', 'warning')
      await refreshPeriod()
    } catch (err) {
      setError(err.message || 'Could not remove the interrupted process')
    } finally {
      setBusy(false)
    }
  }

  async function handleStopConfirm() {
    if (!actionBatchUuid) return
    setBusy(true)
    setError('')
    setStopConfirmOpen(false)
    try {
      const data = await stopExceptionPipelineBatch(actionBatchUuid)
      setRuns((prev) => prev.map((run) => (run.batch_uuid === actionBatchUuid ? data.batch : run)))
      showToast(
        'Process stopped. Run progress was discarded; uploaded input files are unchanged.',
        'warning',
      )
      await refreshPeriod()
      setActionBatchUuid('')
    } catch (err) {
      setError(err.message || 'Could not stop the process')
    } finally {
      setBusy(false)
    }
  }

  const years = useMemo(() => {
    const y = now.getFullYear()
    return Array.from(
      new Set([
        y,
        y - 1,
        y - 2,
        y - 3,
        y - 4,
        ...coverage.map((periodRow) => Number(periodRow.year)),
      ]),
    ).sort((left, right) => right - left)
  }, [now, coverage])

  return (
    <section className="space-y-6">
      <PageHeader
        eyebrow={
          <div className="space-y-1">
            <Button asChild variant="ghost" size="sm" className="-ml-2">
              <Link to="/portfolio">
                <ArrowLeft className="h-4 w-4" />
                Portfolio
              </Link>
            </Button>
            <p className="text-small uppercase tracking-[0.14em] text-muted-foreground">
              Toll operations
            </p>
          </div>
        }
        title="File Upload"
        description="Select a plaza and multiple months. Manage files separately for each month, then run the selected exception checks across those months. Each month uses its own saved inputs and follows the standard job processing and output publishing flow."
        actions={
          canWrite ? (
            <div className="flex flex-wrap gap-2">
              <Button type="button" variant="outline" onClick={() => setConfigOpen(true)}>
                Config
              </Button>
              <Button type="button" variant="outline" onClick={() => setFilesOpen(true)}>
                Configure rates and other files
              </Button>
              <Button
                type="button"
                variant="outline"
                disabled={!plazaIdentifier}
                onClick={() => setIdrOpen(true)}
              >
                Fetch from IDR
              </Button>
            </div>
          ) : null
        }
      />
      {canWrite ? (
        <>
          <MappingConfigDialog open={configOpen} onClose={() => setConfigOpen(false)} />
          <PlazaReferenceFilesDialog
            open={filesOpen}
            onClose={() => setFilesOpen(false)}
            plazas={plazas}
            initialPlazaIdentifier={plazaIdentifier}
          />
          {idrOpen ? (
            <IdrFetchDialog
              open={idrOpen}
              onClose={() => setIdrOpen(false)}
              plazaIdentifier={plazaIdentifier}
              plazaLabel={
                (Array.isArray(plazas) ? plazas : []).find(
                  (p) => p.plaza_identifier === plazaIdentifier,
                )?.plaza_name || plazaIdentifier
              }
              year={year}
              month={month}
              uploadSlots={uploadSlots}
              onImported={(result) => {
                if (result?.period) {
                  setPeriodsByMonth((prev) => ({
                    ...prev,
                    [monthPeriodKey(year, month)]: result.period,
                  }))
                  getExceptionPipelinePeriods(plazaIdentifier)
                    .then((data) => setCoverage(data.periods || []))
                    .catch(() => {})
                }
                const count = (result?.imported || []).length
                const skipped = (result?.skipped || []).length
                const messages = []
                if (count) {
                  messages.push(
                    count === 1
                      ? 'Imported 1 file from IDR'
                      : `Imported ${count} files from IDR`,
                  )
                }
                if (skipped) {
                  messages.push(`skipped ${skipped} already imported`)
                }
                showToast(
                  messages.join('; ') || 'No new files imported',
                )
              }}
            />
          ) : null}
        </>
      ) : null}

      {error ? (
        <p className="rounded-sm border border-destructive/40 bg-destructive/10 px-3 py-2 text-body">
          {error}
        </p>
      ) : null}
      <Card>
        <CardContent className="flex flex-wrap items-end gap-3 pt-6">
          <label className="w-[16rem] max-w-full space-y-1">
            <span className="block text-small text-muted-foreground">Plaza</span>
            <SearchableSelect
              options={(Array.isArray(plazas) ? plazas : []).map((p) => ({
                value: p.plaza_identifier,
                label: p.plaza_name || p.plaza_identifier,
              }))}
              value={plazaIdentifier}
              onChange={(value) => {
                setPlazaIdentifier(value)
                setRunDisplayName('')
              }}
              placeholder="Select plaza…"
              searchPlaceholder="Search plaza…"
            />
          </label>
          <label className="w-[7rem] space-y-1">
            <span className="block text-small text-muted-foreground">Year</span>
            <SearchableSelect
              options={years.map((y) => ({ value: String(y), label: String(y) }))}
              value={String(year)}
              onChange={(value) => {
                setYear(Number(value))
                setSelectedMonths([month])
                setRuns([])
                setRunDisplayName('')
              }}
              placeholder="Year"
              searchPlaceholder="Search year…"
            />
          </label>
          <div className="w-full space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-small text-muted-foreground">
                Months to include for {year} (select one or more)
              </span>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={!coverage.some((item) => Number(item.year) === Number(year))}
                onClick={() => {
                  const stored = coverage
                    .filter((item) => Number(item.year) === Number(year))
                    .map((item) => Number(item.month))
                  if (stored.length) {
                    setSelectedMonths(stored)
                    setMonth(stored[0])
                  }
                }}
              >
                Select months with files
              </Button>
            </div>
            <div className="flex flex-wrap gap-2">
              {MONTHS.map((item) => {
                const selected = selectedMonths.includes(item.value)
                const stored = coverage.find(
                  (entry) =>
                    Number(entry.year) === Number(year) &&
                    Number(entry.month) === item.value,
                )
                return (
                  <Button
                    key={item.value}
                    type="button"
                    size="sm"
                    variant={selected ? 'default' : 'outline'}
                    aria-pressed={selected}
                    onClick={() => {
                      if (selected) {
                        if (selectedMonths.length === 1) return
                        const next = selectedMonths.filter((value) => value !== item.value)
                        setSelectedMonths(next)
                        if (month === item.value) setMonth(next[0])
                      } else {
                        setMonth(item.value)
                        setSelectedMonths(
                          [...selectedMonths, item.value].sort((left, right) => left - right),
                        )
                      }
                      setRunDisplayName('')
                    }}
                  >
                    {item.label}
                    {stored ? ` · ${stored.file_count}` : ''}
                  </Button>
                )
              })}
            </div>
            {plazaIdentifier ? (
              <p className="text-small text-muted-foreground">
                {coverage.length
                  ? `Stored files span ${formatCoverageDuration(coverage)} (${coverage.reduce((sum, item) => sum + Number(item.file_count || 0), 0)} files).`
                  : 'No stored monthly files for this plaza yet.'}
              </p>
            ) : null}
            {selectedMonths.length ? (
              <div className="flex flex-wrap items-center gap-2 border-t border-border pt-2">
                <span className="text-small text-muted-foreground">Manage files for:</span>
                {selectedMonths.map((selectedMonth) => (
                  <Button
                    key={selectedMonth}
                    type="button"
                    size="sm"
                    variant={month === selectedMonth ? 'secondary' : 'ghost'}
                    onClick={() => setMonth(selectedMonth)}
                  >
                    {MONTHS[selectedMonth - 1].label} {year}
                  </Button>
                ))}
              </div>
            ) : null}
          </div>
          {plazaIdentifier && periodLoading ? (
            <p className="flex items-center gap-2 text-small text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" />
              Loading files for the selected months…
            </p>
          ) : null}
          {plazaIdentifier && !periodLoading ? (
            <p className="w-full text-small text-muted-foreground">
              {mappedPipelineKey
                ? `Full Exempt key: ${mappedPipelineKey} (from plaza)`
                : 'No Full Exempt program key is configured for this plaza yet. Edit the plaza to set it.'}
            </p>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Shared input files</CardTitle>
          <CardDescription>
            Files are stored against the month shown in “Manage files for”.
            Upload the corresponding month&apos;s inputs in each selected month,
            then Save. Fetch from IDR also applies to the active month. Scraped
            vehicle/permit is optional. To-plaza VRN is separate from this
            plaza&apos;s VRN.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {!plazaIdentifier ? (
            <p className="text-small text-muted-foreground">
              Select a plaza and month or months to load existing files.
            </p>
          ) : null}
          {plazaIdentifier && periodLoading ? (
            <div className="flex flex-col items-center justify-center gap-3 py-10 text-muted-foreground">
              <Loader2 className="h-8 w-8 animate-spin text-primary" />
              <p className="text-body">Fetching saved files for the selected months…</p>
            </div>
          ) : null}
          {plazaIdentifier && !periodLoading
            ? uploadSlots.map((slot) => {
            const uploaded = (period?.files || []).filter((f) => f.slot === slot.key)
            const pending = activePendingBySlot[slot.key] || []
            return (
              <div key={slot.key} className="rounded-sm border border-border p-3">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <p className="text-body font-medium">{slot.label}</p>
                    <p className="text-small text-muted-foreground">{slot.description}</p>
                    <p className="text-small text-muted-foreground">{slot.required_hint}</p>
                  </div>
                  <label className="cursor-pointer">
                    <span className="inline-flex h-9 items-center rounded-sm border border-input px-3 text-small">
                      {pending.length ? 'Add more files' : 'Select files'}
                    </span>
                    <input
                      type="file"
                      className="hidden"
                      multiple
                      accept={slot.accept}
                      disabled={busy || !plazaIdentifier || periodLoading}
                      onChange={(e) => {
                        stageFiles(slot.key, e.target.files)
                        e.target.value = ''
                      }}
                    />
                  </label>
                </div>
                {pending.length ? (
                  <ul className="mt-2 space-y-1">
                    {pending.map((file) => (
                      <li
                        key={`${slot.key}-${fileKey(file)}`}
                        className="flex flex-wrap items-center justify-between gap-2 text-small"
                      >
                        <span>
                          {file.name}{' '}
                          <span className="text-muted-foreground">(will upload on Save)</span>
                        </span>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          onClick={() => removePendingFile(slot.key, file)}
                        >
                          Remove
                        </Button>
                      </li>
                    ))}
                  </ul>
                ) : null}
                {uploaded.length ? (
                  <ul className="mt-2 space-y-1">
                    {uploaded.map((f) => {
                      const markedRemove = pendingRemoveIds.has(f.id)
                      return (
                        <li
                          key={f.id}
                          className="flex flex-wrap items-center justify-between gap-2 text-small"
                        >
                          <span className={markedRemove ? 'text-muted-foreground line-through' : ''}>
                            {f.original_file_name}
                            {f.source === 'pipeline_output'
                              ? ' (auto)'
                              : f.source === 'idr'
                                ? markedRemove
                                  ? ' (from IDR, will remove on Save)'
                                  : ' (from IDR)'
                                : markedRemove
                                  ? ' (will remove on Save)'
                                  : ' (uploaded)'}
                          </span>
                          <div className="flex flex-wrap items-center gap-1">
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              disabled={busy}
                              onClick={() => handleDownloadUploaded(f.id)}
                            >
                              Download
                            </Button>
                            {f.source !== 'pipeline_output' ? (
                              <Button
                                type="button"
                                size="sm"
                                variant="ghost"
                                disabled={busy}
                                onClick={() =>
                                  markedRemove
                                    ? undoRemoveUploaded(f.id)
                                    : stageRemoveUploaded(f.id)
                                }
                              >
                                {markedRemove ? 'Undo' : 'Remove'}
                              </Button>
                            ) : null}
                          </div>
                        </li>
                      )
                    })}
                  </ul>
                ) : !pending.length ? (
                  <p className="mt-2 text-small text-muted-foreground">No files yet.</p>
                ) : null}
              </div>
            )
          })
            : null}
          {plazaIdentifier && !periodLoading ? (
            <>
              {(period?.files || []).some((f) => f.slot === 'full_exempt_final') ? (
                <p className="text-small text-muted-foreground">
                  Full Exempt final is registered for {MONTHS[month - 1].label} {year}.
                </p>
              ) : null}
              <Button
                type="button"
                disabled={busy || !plazaIdentifier || !hasUnsavedChanges}
                onClick={handleSaveChanges}
              >
                {busy && hasUnsavedChanges
                  ? 'Saving…'
                  : hasUnsavedChanges
                    ? `Save${
                        pendingCount || removeCount
                          ? ` (${[
                              pendingCount
                                ? `+${pendingCount}`
                                : null,
                              removeCount
                                ? `−${removeCount}`
                                : null,
                            ]
                              .filter(Boolean)
                              .join(', ')})`
                          : ''
                      }`
                    : 'Save'}
              </Button>
            </>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
          <div className="space-y-1">
            <CardTitle>Checks to run</CardTitle>
            <CardDescription>
              Save files first. Each check unlocks when its required files for
              every selected month are present. Plaza analytics runs once per
              selected month when VRN/ETC files are available.
            </CardDescription>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={busy || periodLoading || !selectableProgramCodes.length}
            onClick={toggleAllQueries}
          >
            {allQueriesSelected ? 'Deselect all' : 'Select all'}
          </Button>
        </CardHeader>
        <CardContent className="space-y-3">
          {periodLoading ? (
            <div className="flex items-center gap-2 py-6 text-muted-foreground">
              <Loader2 className="h-5 w-5 animate-spin text-primary" />
              <span className="text-small">Loading available checks…</span>
            </div>
          ) : (
            <>
              {scrapeVehicleText('e05') || scrapeVehicleText('e06') ? (
                <div className="rounded-sm border border-border bg-muted/40 px-3 py-2 text-small">
                  <p className="font-medium">Vehicles to scrape</p>
                  {scrapeVehicleText('e05') ? (
                    <p className="mt-1 text-muted-foreground">
                      E05 — {scrapeVehicleText('e05')}
                    </p>
                  ) : null}
                  {scrapeVehicleText('e06') ? (
                    <p className="mt-1 text-muted-foreground">
                      E06 — {scrapeVehicleText('e06')}
                    </p>
                  ) : null}
                </div>
              ) : null}
              <label
                className={`flex items-start gap-3 rounded-sm border border-border p-3 ${
                  analyticsReady ? '' : 'opacity-55'
                }`}
              >
                <input
                  type="checkbox"
                  className="mt-1"
                  checked={runAnalytics && analyticsReady}
                  disabled={!analyticsReady || busy || !plazaIdentifier}
                  onChange={(e) => setRunAnalytics(Boolean(e.target.checked))}
                />
                <span>
                  <span className="block text-body font-medium">
                    {period?.analytics_label || 'Plaza analytics (VRN / ETC)'}
                  </span>
                  <span className="text-small text-muted-foreground">
                    {analyticsReady
                      ? runAnalytics
                        ? 'Will run in parallel when you start (same VRN/ETC files).'
                        : 'Skipped for this run.'
                      : 'Upload VRN and/or ETC above to enable plaza analytics.'}
                  </span>
                </span>
              </label>
              {programs.map((p) => {
                const choosable = p.code === E15_CODE ? e15CanBeChosen(p) : p.enabled
                const e15NeedsExempt = p.code === E15_CODE && !hasExemptFinal
                const e15MissingOther = e15NeedsExempt
                  ? (p.missing_slots || []).filter((slot) => slot !== 'full_exempt_final')
                  : []
                let statusText = 'Ready'
                if (e15NeedsExempt && e15MissingOther.length) {
                  statusText = `Missing: ${e15MissingOther.map(slotLabel).join(', ')}. No Full Exempt file for one or more selected months.`
                } else if (
                  e15NeedsExempt &&
                  selectedCodes.includes(E15_CODE) &&
                  selectedCodes.includes(FULL_EXEMPT_CODE)
                ) {
                  statusText = 'E15 will run after Full Exempt finishes for each selected month.'
                } else if (e15NeedsExempt && !fullExemptProgram?.enabled) {
                  const need = (fullExemptProgram?.missing_slots || [])
                    .map(slotLabel)
                    .join(', ')
                  statusText = need
                    ? `No Full Exempt file for one or more selected months. Full Exempt also needs: ${need}`
                    : 'No Full Exempt file for one or more selected months. Run Exempt Query — Full Process as well.'
                } else if (e15NeedsExempt) {
                  statusText =
                    'No Full Exempt file for one or more selected months. Select E15 to run Full Exempt as well.'
                } else if (!p.enabled) {
                  statusText = `Missing: ${(p.missing_slots || []).map(slotLabel).join(', ') || 'inputs'}`
                } else if (p.code === FULL_EXEMPT_CODE && ratesBlockRun) {
                  statusText =
                    'A Rates workbook covering every selected month is required. Upload or attach one with Configure rates and other files.'
                } else if (
                  p.code === 'e05' &&
                  !(period?.files || []).some((f) => f.slot === 'scraped') &&
                  !scrapeVehicleText('e05')
                ) {
                  statusText =
                    'Ready. No scraped file — IHMCL will be scraped live when this check runs.'
                }
                const scrapeText = scrapeVehicleText(p.code)
                if (scrapeText) {
                  statusText = p.enabled ? scrapeText : `${statusText} ${scrapeText}`
                }
                return (
                <label
                  key={p.code}
                  className={`flex items-start gap-3 rounded-sm border border-border p-3 ${
                    choosable &&
                    !(p.code === FULL_EXEMPT_CODE && ratesBlockRun)
                      ? ''
                      : 'opacity-55'
                  }`}
                >
                  <input
                    type="checkbox"
                    className="mt-1"
                    checked={selectedCodes.includes(p.code)}
                    disabled={
                      busy ||
                      (!choosable && !selectedCodes.includes(p.code)) ||
                      (p.code === FULL_EXEMPT_CODE &&
                        ratesBlockRun &&
                        !selectedCodes.includes(p.code))
                    }
                    onChange={() => {
                      if (
                        p.code === FULL_EXEMPT_CODE &&
                        ratesBlockRun &&
                        !selectedCodes.includes(p.code)
                      ) {
                        return
                      }
                      toggleProgram(p.code, p.enabled)
                    }}
                  />
                  <span>
                    <span className="block text-body font-medium">{p.label}</span>
                    <span className="text-small text-muted-foreground">{statusText}</span>
                  </span>
                </label>
                )
              })}
              {hasUnsavedChanges ? (
                <p className="text-small text-muted-foreground">
                  Click Save above before starting the process. Unsaved adds and
                  removals do not change which checks are unlocked.
                </p>
              ) : null}
              {referenceBlockMessage ? (
                <p className="rounded-sm border border-destructive/40 bg-destructive/10 px-3 py-2 text-body">
                  {referenceBlockMessage}
                </p>
              ) : null}
              <label className="block max-w-xl space-y-1">
                <span className="block text-small text-muted-foreground">Run name</span>
                <input
                  id="pipeline-run-name"
                  type="text"
                  required
                  maxLength={160}
                  value={runDisplayName}
                  onChange={(event) => setRunDisplayName(event.target.value)}
                  disabled={busy || selectedRunActive || selectedRunInterrupted}
                  placeholder="Enter a name to identify this run"
                  className="h-10 w-full rounded-sm border border-input bg-background px-3 text-body"
                />
                <span className="block text-small text-muted-foreground">
                  Child jobs include this name; their UUIDs stay unchanged.
                </span>
              </label>
              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  disabled={busy || !canStart || periodLoading}
                  onClick={handleStart}
                >
                  {starting ? (
                    <span className="inline-flex items-center gap-2">
                      <Loader2 className="h-4 w-4 animate-spin" />
                      Starting process…
                    </span>
                  ) : (
                    'Start process'
                  )}
                </Button>
              </div>
            </>
          )}
        </CardContent>
      </Card>

      {selectedRunBatches.length ? (
        <div className="space-y-3">
          {selectedRunBatches.map((run) => {
            const runActive = batchIsActive(run)
            const runInterrupted = String(run.status || '') === 'interrupted'
            return (
              <Card key={run.batch_uuid}>
                <CardHeader>
                  <CardTitle>
                    Run status — {MONTHS[Number(run.month) - 1]?.label} {run.year}
                  </CardTitle>
                  <CardDescription>
                    {run.display_name ? `${run.display_name} · ` : ''}
                    {run.batch_uuid} · {run.status}
                  </CardDescription>
                </CardHeader>
                <CardContent className="space-y-2">
                  {starting || run.status === 'starting' ? (
                    <p className="flex items-center gap-2 text-body">
                      <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
                      Starting process… Downloading input files…
                    </p>
                  ) : (
                    <p className="text-body">{run.progress_message}</p>
                  )}
                  {run.analytics ? (
                    <div className="rounded-sm border border-border/70 bg-muted/30 px-3 py-2 text-small">
                      <p className="flex items-center gap-2 font-medium">
                        {['queued', 'running'].includes(String(run.analytics.status || '')) ? (
                          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
                        ) : null}
                        <span>
                          {run.analytics.label || 'Plaza analytics'}: {stepStatusText(run.analytics)}
                          {run.analytics.error_message ? ` — ${run.analytics.error_message}` : ''}
                          {formatRuntimeHoursMinutes(run.analytics.total_runtime_seconds)
                            ? ` · Runtime ${formatRuntimeHoursMinutes(run.analytics.total_runtime_seconds)}`
                            : ''}
                        </span>
                      </p>
                    </div>
                  ) : null}
                  {(run.steps || []).map((step) => {
                    const stepBusy = ['queued', 'running', 'starting'].includes(String(step.status || ''))
                    return (
                      <div key={step.program_code} className="space-y-2 text-small">
                        <p className="flex items-center gap-2">
                          {stepBusy ? <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" /> : null}
                          <span>
                            {step.program_code}: {stepStatusText(step)}
                            {step.error_message ? ` — ${step.error_message}` : ''}
                            {formatRuntimeHoursMinutes(step.total_runtime_seconds)
                              ? ` · Runtime ${formatRuntimeHoursMinutes(step.total_runtime_seconds)}`
                              : ''}
                          </span>
                        </p>
                        {step.status === 'succeeded' && step.child_job_uuid && !publishExceptionResults ? (
                          <LocalOutputDownloads
                            jobUuid={step.child_job_uuid}
                            enabled
                            title={`${step.program_code} output files`}
                          />
                        ) : null}
                      </div>
                    )
                  })}
                  <div className="flex flex-wrap gap-2">
                    {runInterrupted ? (
                      <>
                        <Button type="button" variant="outline" disabled={busy} onClick={() => handleRemoveInterrupted(run.batch_uuid)}>
                          Remove run
                        </Button>
                        <Button type="button" disabled={busy} onClick={() => handleResumeInterrupted(run.batch_uuid)}>
                          Run again
                        </Button>
                      </>
                    ) : null}
                    {runActive ? (
                      <Button
                        type="button"
                        variant="outline"
                        disabled={busy}
                        onClick={() => {
                          setActionBatchUuid(run.batch_uuid)
                          setStopConfirmOpen(true)
                        }}
                      >
                        Stop
                      </Button>
                    ) : null}
                  </div>
                </CardContent>
              </Card>
            )
          })}
        </div>
      ) : null}

      <Dialog
        open={stopConfirmOpen}
        onClose={() => {
          if (!busy) setStopConfirmOpen(false)
        }}
        title="Stop this process?"
        description={`In-progress work for ${actionRun ? `${MONTHS[Number(actionRun.month) - 1]?.label} ${actionRun.year}` : 'this run'} will be discarded. Uploaded input files will remain available.`}
      >
        <div className="flex flex-wrap justify-end gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={() => setStopConfirmOpen(false)}
          >
            Cancel
          </Button>
          <Button type="button" disabled={busy} onClick={handleStopConfirm}>
            Stop this monthly run
          </Button>
        </div>
      </Dialog>

      <Dialog
        open={exemptPromptOpen}
        onClose={() => {
          if (!busy) closeExemptPrompt()
        }}
        title="Run Full Exempt for the selected months?"
        description={
          fullExemptProgram?.enabled
            ? 'At least one selected month has no Full Exempt file. E15 needs a file for every month. Run Exempt Query — Full Process in this process. E15 will start after it finishes.'
            : `At least one selected month has no Full Exempt file. E15 needs a file for every month. Upload the Full Exempt files first${
                (fullExemptProgram?.missing_slots || []).length
                  ? `: ${(fullExemptProgram?.missing_slots || []).map(slotLabel).join(', ')}`
                  : ''
              }.`
        }
      >
        <div className="flex flex-wrap justify-end gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={closeExemptPrompt}
          >
            Cancel
          </Button>
          {fullExemptProgram?.enabled ? (
            <Button type="button" disabled={busy} onClick={confirmRunFullExemptWithE15}>
              {startAfterExemptPrompt ? 'Run Full Exempt too' : 'Add Full Exempt'}
            </Button>
          ) : null}
        </div>
      </Dialog>
    </section>
  )
}
