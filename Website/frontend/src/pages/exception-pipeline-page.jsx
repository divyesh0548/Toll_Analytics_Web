import { E15MatchHoursInput } from '../components/e15-match-hours-input'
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
  attachPipelineRangeRates,
  createExceptionPipelineBatch,
  createExceptionPipelineInputRange,
  deleteExceptionPipelineInput,
  downloadExceptionPipelineInput,
  getExceptionPipelineBatch,
  getExceptionPipelineInputRange,
  getExceptionPipelineCatalog,
  listExceptionPipelineInputRanges,
  listExceptionPipelineBatches,
  listPlazas,
  startExceptionPipelineBatch,
  stopExceptionPipelineBatch,
  resumeInterruptedPipelineBatch,
  uploadExceptionPipelineRangeInput,
} from '@/lib/api'
import { formatRuntimeHoursMinutes } from '@/lib/utils'

function batchIsActive(batch) {
  if (!batch) return false
  if (['queued', 'running'].includes(String(batch.status || ''))) return true
  return ['queued', 'running'].includes(String(batch.analytics?.status || ''))
}

function pickBatchForInputSet(batches, inputSetUuid) {
  const matches = (Array.isArray(batches) ? batches : []).filter((b) => {
    return String(b.input_set_uuid || '') === String(inputSetUuid || '')
  })
  if (!matches.length) return null
  return matches.find((batch) => batchIsActive(batch) || batch.status === 'interrupted') || matches[0]
}

const FULL_EXEMPT_CODE = 'full_exempt_e1_e2_e3_e13_e14'
const E15_CODE = 'e15'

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
  const [loadingInputRanges, setLoadingInputRanges] = useState(false)
  const [inputRanges, setInputRanges] = useState([])
  const [selectedRangeUuid, setSelectedRangeUuid] = useState('')
  const [createRangeOpen, setCreateRangeOpen] = useState(false)
  const [draftRangeUuid, setDraftRangeUuid] = useState('')
  const [rangeStart, setRangeStart] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`)
  const [rangeEnd, setRangeEnd] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`)
  const [period, setPeriod] = useState(null)
  const [rateReferenceId, setRateReferenceId] = useState('')
  const [selectedCodes, setSelectedCodes] = useState([])
  const [runAnalytics, setRunAnalytics] = useState(true)
  const [runDisplayName, setRunDisplayName] = useState('')
  const [e15Hours, setE15Hours] = useState('')
  const [pendingBySlot, setPendingBySlot] = useState({})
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
  const uploadSlots = useMemo(
    () => (catalog?.input_slots || []).filter((s) => s.user_upload),
    [catalog],
  )
  const programs = period?.programs || []
  const pendingEntries = useMemo(
    () =>
      Object.entries(pendingBySlot).filter(
        ([, files]) => Array.isArray(files) && files.length > 0,
      ),
    [pendingBySlot],
  )
  const pendingCount = pendingEntries.reduce(
    (sum, [, files]) => sum + files.length,
    0,
  )
  const removeCount = pendingRemoveIds.size
  const hasUnsavedChanges = pendingCount > 0 || removeCount > 0
  const selectedRunBatches = runs.filter(
    (run) => String(run.input_set_uuid || '') === String(selectedRangeUuid || ''),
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
    setInputRanges([])
    setSelectedRangeUuid('')
    setPeriod(null)
    setRateReferenceId('')
    setCreateRangeOpen(false)
    setDraftRangeUuid('')
    setPendingBySlot({})
    setPendingRemoveIds(new Set())
    setRuns([])
    setActionBatchUuid('')
  }, [plazaIdentifier])

  useEffect(() => {
    if (!plazaIdentifier) return undefined
    let active = true
    listExceptionPipelineInputRanges(plazaIdentifier)
      .then((data) => {
        if (!active) return
        const ranges = data.ranges || []
        setInputRanges(ranges)
        setSelectedRangeUuid((current) =>
          ranges.some((row) => row.input_set_uuid === current)
            ? current
            : ranges[0]?.input_set_uuid || '',
        )
        setCreateRangeOpen((current) => current || ranges.length === 0)
      })
      .catch((err) => {
        if (active) setError(err.message || 'Could not load saved month ranges')
      })
      .finally(() => {
        if (active) setLoadingInputRanges(false)
      })
    return () => {
      active = false
    }
  }, [plazaIdentifier])

  useEffect(() => {
    if (!plazaIdentifier || !selectedRangeUuid) {
      setPeriod(null)
      setRuns([])
      setPeriodLoading(false)
      return undefined
    }
    let active = true
    setPeriodLoading(true)
    ;(async () => {
      try {
        const [data, batchesRes] = await Promise.all([
          getExceptionPipelineInputRange(selectedRangeUuid, { includeScrapePreview: false }),
          listExceptionPipelineBatches({ plazaIdentifier }),
        ])
        if (!active) return
        setPeriod(data)
        const restored = pickBatchForInputSet(batchesRes?.batches, selectedRangeUuid)
        setRuns(restored ? [restored] : [])
        const available = (data.programs || []).filter((program) => program.enabled).map((program) => program.code)
        setSelectedCodes((previous) => {
          const retained = previous.filter((code) => available.includes(code))
          return retained.length ? retained : available
        })
        const previousE15 = restored?.steps?.find((step) => step.program_code === E15_CODE)
        setE15Hours(previousE15?.e15_match_max_hours?.toString() ?? '')
        if (restored) {
          setRunDisplayName(restored.display_name || '')
          setRunAnalytics(Boolean(restored.analytics_job_uuid || restored.analytics))
        } else {
          setRunDisplayName('')
          setRunAnalytics(true)
        }
        setError('')
      } catch (err) {
        if (active) {
          setPeriod(null)
          setError(err.message || 'Could not load this month range')
        }
      } finally {
        if (active) setPeriodLoading(false)
      }
    })()
    return () => {
      active = false
    }
  }, [plazaIdentifier, selectedRangeUuid])

  useEffect(() => {
    const activeRuns = runs.filter(batchIsActive)
    if (!activeRuns.length) return undefined
    const timer = setInterval(async () => {
      try {
        const updates = await Promise.all(
          activeRuns.map((run) => getExceptionPipelineBatch(run.batch_uuid)),
        )
        const byUuid = new Map(updates.map((item) => [item.batch.batch_uuid, item.batch]))
        setRuns((previous) => previous.map((run) => byUuid.get(run.batch_uuid) || run))
        if (selectedRangeUuid) {
          const latest = await getExceptionPipelineInputRange(selectedRangeUuid, {
            includeScrapePreview: false,
          })
          setPeriod((previous) => ({
            ...latest,
            scrape_preview: previous?.scrape_preview || latest.scrape_preview || {},
          }))
        }
      } catch {
        /* Ignore transient polling errors. */
      }
    }, 1500)
    return () => clearInterval(timer)
  }, [
    runs.map((run) => `${run.batch_uuid}:${run.status}:${run.analytics?.status || ''}`).join(','),
    selectedRangeUuid,
  ])

  async function refreshPeriod({ includeScrapePreview = false } = {}) {
    if (!selectedRangeUuid) return null
    const data = await getExceptionPipelineInputRange(selectedRangeUuid, {
      includeScrapePreview,
    })
    setPeriod(data)
    return data
  }

  async function attachSelectedRatesReference() {
    if (!selectedRangeUuid || !rateReferenceId) return
    setBusy(true)
    setError('')
    try {
      const result = await attachPipelineRangeRates(selectedRangeUuid, rateReferenceId)
      setPeriod(result.range)
      setRateReferenceId('')
      const rangesData = await listExceptionPipelineInputRanges(plazaIdentifier)
      setInputRanges(rangesData.ranges || [])
      showToast('Selected Rates workbook attached to this saved range.')
    } catch (err) {
      setError(err.message || 'Could not select this Rates workbook')
    } finally {
      setBusy(false)
    }
  }

  async function handleOpenIdr() {
    if (!plazaIdentifier) {
      setError('Select a plaza before fetching files from IDR.')
      return
    }
    if (loadingInputRanges) return
    if (selectedRangeUuid) {
      setIdrOpen(true)
      return
    }

    setBusy(true)
    setError('')
    try {
      let targetRangeUuid = draftRangeUuid
      if (!targetRangeUuid) {
        const [startYear, startMonth] = rangeStart.split('-').map(Number)
        const [endYear, endMonth] = rangeEnd.split('-').map(Number)
        const created = await createExceptionPipelineInputRange({
          plaza_identifier: plazaIdentifier,
          start_year: startYear,
          start_month: startMonth,
          end_year: endYear,
          end_month: endMonth,
        })
        targetRangeUuid = created.input_range.input_set_uuid
        setInputRanges((previous) => [
          created.input_range,
          ...previous.filter(
            (range) => range.input_set_uuid !== targetRangeUuid,
          ),
        ])
      }

      setSelectedRangeUuid(targetRangeUuid)
      setDraftRangeUuid('')
      setCreateRangeOpen(false)
      setIdrOpen(true)
    } catch (err) {
      setError(err.message || 'Could not prepare month range for IDR import')
    } finally {
      setBusy(false)
    }
  }

  function handlePlazaChange(value) {
    setLoadingInputRanges(Boolean(value))
    setPlazaIdentifier(value)
    setRunDisplayName('')
  }

  function fileKey(file) {
    return `${file.name}::${file.size}::${file.lastModified}`
  }

  function stageFiles(slotKey, fileList) {
    const incoming = Array.from(fileList || [])
    if (!incoming.length) return
    const slot = uploadSlots.find((item) => item.key === slotKey)
    setPendingBySlot((prev) => {
      if (slot && !slot.multiple) {
        return { ...prev, [slotKey]: [incoming[incoming.length - 1]] }
      }
      const existing = prev[slotKey] || []
      const seen = new Set(existing.map(fileKey))
      const merged = [...existing]
      for (const file of incoming) {
        const key = fileKey(file)
        if (seen.has(key)) continue
        seen.add(key)
        merged.push(file)
      }
      return { ...prev, [slotKey]: merged }
    })
    setError('')
  }

  function removePendingFile(slotKey, file) {
    setPendingBySlot((prev) => {
      const existing = prev[slotKey] || []
      const nextFiles = existing.filter((f) => fileKey(f) !== fileKey(file))
      const next = { ...prev }
      if (nextFiles.length) next[slotKey] = nextFiles
      else delete next[slotKey]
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
    let targetRangeUuid = selectedRangeUuid
    try {
      let removed = 0
      let uploaded = 0
      if ((pendingBySlot.rates || []).length) {
        const savedRates = (period?.files || []).filter(
          (item) => item.slot === 'rates' && !pendingRemoveIds.has(item.id),
        )
        for (const item of savedRates) {
          await deleteExceptionPipelineInput(item.id)
          removed += 1
        }
      }
      if (createRangeOpen && !draftRangeUuid) {
        if (!pendingCount) {
          throw new Error('Select at least one input file for the new month range.')
        }
        const [startYear, startMonth] = rangeStart.split('-').map(Number)
        const [endYear, endMonth] = rangeEnd.split('-').map(Number)
        const created = await createExceptionPipelineInputRange({
          plaza_identifier: plazaIdentifier,
          start_year: startYear,
          start_month: startMonth,
          end_year: endYear,
          end_month: endMonth,
        })
        targetRangeUuid = created.input_range.input_set_uuid
        setDraftRangeUuid(targetRangeUuid)
        setSelectedRangeUuid(targetRangeUuid)
      } else if (createRangeOpen) {
        targetRangeUuid = draftRangeUuid
      }
      for (const fileId of pendingRemoveIds) {
        await deleteExceptionPipelineInput(fileId)
        removed += 1
      }
      for (const [slotKey, files] of pendingEntries) {
        for (const file of files) {
          await uploadExceptionPipelineRangeInput({
            inputSetUuid: targetRangeUuid,
            slot: slotKey,
            file,
          })
          uploaded += 1
          setPendingBySlot((previous) => {
            const remaining = (previous[slotKey] || []).filter(
              (item) => fileKey(item) !== fileKey(file),
            )
            const next = { ...previous }
            if (remaining.length) next[slotKey] = remaining
            else delete next[slotKey]
            return next
          })
        }
      }
      setPendingBySlot({})
      setPendingRemoveIds(new Set())
      if (createRangeOpen) {
        setCreateRangeOpen(false)
        setDraftRangeUuid('')
      }
      const [rangesData, rangeData] = await Promise.all([
        listExceptionPipelineInputRanges(plazaIdentifier),
        targetRangeUuid
          ? getExceptionPipelineInputRange(targetRangeUuid, { includeScrapePreview: false })
          : Promise.resolve(null),
      ])
      setInputRanges(rangesData.ranges || [])
      if (rangeData) setPeriod(rangeData)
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
      if (createRangeOpen) {
        listExceptionPipelineInputRanges(plazaIdentifier)
          .then((data) => {
            setInputRanges(data.ranges || [])
            if (targetRangeUuid) setSelectedRangeUuid(targetRangeUuid)
          })
          .catch(() => {})
      }
      setError(err.message || 'Save failed')
    } finally {
      setBusy(false)
    }
  }

  const hasExemptFinal = (period?.files || []).some((file) => file.slot === 'full_exempt_final')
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

  const analyticsReady = Boolean(period?.analytics_ready)
  const shouldRunAnalytics = runAnalytics && analyticsReady
  const ratesAvailable = Boolean(
    period?.rates?.exists || (period?.present_slots || []).includes('rates'),
  )
  const ratesBlockRun = Boolean(
    selectedCodes.some((code) => code === FULL_EXEMPT_CODE || code === 'e05') &&
      !ratesAvailable,
  )
  const referenceBlockMessage = ratesBlockRun
    ? 'E05 and Full Exempt need a Rates workbook. Upload one in this saved range or add a plaza Rates file covering the entire range.'
    : ''
  const canStart =
    Boolean(plazaIdentifier) &&
    Boolean(selectedRangeUuid) &&
    Boolean(period) &&
    Boolean(runDisplayName.trim()) &&
    !periodLoading &&
    !hasUnsavedChanges &&
    !referenceBlockMessage &&
    !selectedRunActive &&
    !selectedRunInterrupted &&
    (selectedCodes.length > 0 || shouldRunAnalytics)
  const mappedPipelineKey =
    catalog?.plaza_identifier_to_pipeline_key?.[plazaIdentifier] || ''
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
    if (!selectedRangeUuid) {
      setError('Select a saved month range.')
      return
    }
    setBusy(true)
    setStarting(true)
    setError('')
    const placeholderUuid = `starting-${selectedRangeUuid}`
    setRuns([
      {
        batch_uuid: placeholderUuid,
        input_set_uuid: selectedRangeUuid,
        range_label: period?.range_label,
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
    try {
      const created = await createExceptionPipelineBatch({
        plaza_identifier: plazaIdentifier,
        input_set_uuid: selectedRangeUuid,
        display_name: runDisplayName.trim(),
        program_codes: codes,
        ...(codes.includes(E15_CODE) ? { e15_match_max_hours: e15Hours } : {}),
        continue_on_failure: true,
        run_analytics: shouldRunAnalytics,
      })
      const started = await startExceptionPipelineBatch(created.batch.batch_uuid, {
        runAnalytics: shouldRunAnalytics,
      })
      setRuns([started.batch])
      showToast(
        `Started ${period?.range_label || 'selected range'}${
          codes.length ? ` with ${codes.length} exception check${codes.length === 1 ? '' : 's'}` : ''
        }${shouldRunAnalytics ? ' and plaza analytics' : ''}.`,
      )
    } catch (err) {
      setRuns((previous) => previous.filter((run) => run.batch_uuid !== placeholderUuid))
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
      showToast(`Process for ${data.batch.range_label || 'the selected range'} queued again.`)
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

  const canSaveNewRange = Boolean(
    plazaIdentifier &&
      createRangeOpen &&
      pendingCount > 0 &&
      rangeStart &&
      rangeEnd &&
      rangeEnd >= rangeStart,
  )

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
        description="Upload and save input files as a month range. Select a saved range later to rerun its exception checks with the same stored files. Overlapping ranges are kept separately."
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
                disabled={!plazaIdentifier || busy || loadingInputRanges}
                onClick={handleOpenIdr}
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
              year={period?.range_start_year}
              month={period?.range_start_month}
              inputSetUuid={selectedRangeUuid}
              rangeLabel={period?.range_label}
              uploadSlots={uploadSlots}
              onImported={(result) => {
                if (result?.period) {
                  setPeriod(result.period)
                  listExceptionPipelineInputRanges(plazaIdentifier)
                    .then((data) => setInputRanges(data.ranges || []))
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
              onChange={handlePlazaChange}
              placeholder="Select plaza…"
              searchPlaceholder="Search plaza…"
            />
          </label>
          <label className="min-w-[20rem] flex-1 space-y-1">
            <span className="block text-small text-muted-foreground">Saved month range</span>
            <SearchableSelect
              options={inputRanges.map((range) => ({
                value: range.input_set_uuid,
                label: `${range.range_label} · ${range.file_count || 0} files · ${String(range.input_set_uuid).slice(0, 8)}${range.display_name ? ` · ${range.display_name}` : ''}`,
              }))}
              value={selectedRangeUuid}
              onChange={(value) => {
                setSelectedRangeUuid(value)
                setCreateRangeOpen(false)
                setDraftRangeUuid('')
                setPendingBySlot({})
                setPendingRemoveIds(new Set())
              }}
              placeholder={inputRanges.length ? 'Select uploaded month range…' : 'No saved ranges yet'}
              searchPlaceholder="Search month range…"
              disabled={!plazaIdentifier || !inputRanges.length || busy || hasUnsavedChanges}
            />
          </label>
          <Button
            type="button"
            variant={createRangeOpen ? 'secondary' : 'outline'}
            disabled={!plazaIdentifier || busy || hasUnsavedChanges}
            onClick={() => {
              setCreateRangeOpen(true)
              setDraftRangeUuid('')
              setSelectedRangeUuid('')
              setPeriod(null)
              setPendingBySlot({})
              setPendingRemoveIds(new Set())
              setRuns([])
              setRunDisplayName('')
            }}
          >
            Upload another month range
          </Button>
          {createRangeOpen ? (
            <div className="flex w-full flex-wrap items-end gap-3 rounded-sm border border-border p-3">
              <label className="space-y-1">
                <span className="block text-small text-muted-foreground">Range start</span>
                <input
                  type="month"
                  value={rangeStart}
                  onChange={(event) => setRangeStart(event.target.value)}
                  className="h-10 rounded-sm border border-input bg-background px-3 text-body"
                  disabled={busy}
                />
              </label>
              <label className="space-y-1">
                <span className="block text-small text-muted-foreground">Range end</span>
                <input
                  type="month"
                  value={rangeEnd}
                  onChange={(event) => setRangeEnd(event.target.value)}
                  min={rangeStart}
                  className="h-10 rounded-sm border border-input bg-background px-3 text-body"
                  disabled={busy}
                />
              </label>
              <p className="max-w-xl text-small text-muted-foreground">
                Upload all input files that cover this range. The files and range are saved together; you can create another overlapping range later.
              </p>
            </div>
          ) : null}
          {plazaIdentifier && periodLoading ? (
            <p className="flex items-center gap-2 text-small text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" />
              Loading files for the selected range…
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
            Add or remove files in the selected saved range, or upload files while creating a new range. Changes are saved to that range and used by later runs. Scraped vehicle/permit is optional; To-plaza VRN is separate from this plaza&apos;s VRN.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {!plazaIdentifier ? (
            <p className="text-small text-muted-foreground">
              Select a plaza, then choose a saved range or upload a new one.
            </p>
          ) : null}
          {plazaIdentifier && !selectedRangeUuid && !createRangeOpen && !periodLoading ? (
            <p className="text-small text-muted-foreground">
              Select an uploaded month range or click “Upload another month range”.
            </p>
          ) : null}
          {plazaIdentifier && periodLoading ? (
            <div className="flex flex-col items-center justify-center gap-3 py-10 text-muted-foreground">
              <Loader2 className="h-8 w-8 animate-spin text-primary" />
              <p className="text-body">Fetching files for this saved range…</p>
            </div>
          ) : null}
          {plazaIdentifier && !periodLoading && (selectedRangeUuid || createRangeOpen)
            ? uploadSlots.map((slot) => {
            const uploaded = createRangeOpen
              ? []
              : (period?.files || []).filter((f) => f.slot === slot.key)
            const pending = pendingBySlot[slot.key] || []
            return (
              <div key={slot.key} className="rounded-sm border border-border p-3">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <p className="text-body font-medium">{slot.label}</p>
                    <p className="text-small text-muted-foreground">{slot.description}</p>
                    <p className="text-small text-muted-foreground">{slot.required_hint}</p>
                    {slot.key === 'rates' &&
                    period?.rates?.exists &&
                    !uploaded.length ? (
                      <p className="text-small text-emerald-700 dark:text-emerald-300">
                        Matching plaza Rates file will be used automatically: {period.rates.file_name}
                      </p>
                    ) : null}
                    {slot.key === 'rates' &&
                    selectedRangeUuid &&
                    !uploaded.length &&
                    (period?.rate_references || []).length ? (
                      <div className="mt-2 flex flex-wrap items-center gap-2">
                        <select
                          className="h-9 min-w-64 rounded-sm border border-input bg-background px-3 text-small"
                          value={rateReferenceId}
                          disabled={busy}
                          onChange={(event) => setRateReferenceId(event.target.value)}
                        >
                          <option value="">Select existing plaza Rates file…</option>
                          {(period.rate_references || []).map((reference) => (
                            <option key={reference.id} value={String(reference.id)}>
                              {reference.original_file_name} · {reference.valid_from} to {reference.valid_to || 'open'}
                            </option>
                          ))}
                        </select>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={busy || !rateReferenceId}
                          onClick={attachSelectedRatesReference}
                        >
                          {busy ? 'Attaching…' : 'Use for this range'}
                        </Button>
                      </div>
                    ) : null}
                  </div>
                  {selectedRangeUuid || createRangeOpen ? (
                    <label className="cursor-pointer">
                      <span className="inline-flex h-9 items-center rounded-sm border border-input px-3 text-small">
                        {pending.length
                          ? slot.multiple
                            ? 'Add more files'
                            : 'Replace file'
                          : selectedRangeUuid && uploaded.length && !slot.multiple
                            ? 'Replace file'
                            : selectedRangeUuid && slot.multiple
                              ? 'Add files'
                              : slot.multiple
                                ? 'Select files'
                                : 'Select file'}
                      </span>
                      <input
                        type="file"
                        className="hidden"
                        multiple={Boolean(slot.multiple)}
                        accept={slot.accept}
                        disabled={busy || !plazaIdentifier || periodLoading}
                        onChange={(e) => {
                          stageFiles(slot.key, e.target.files)
                          e.target.value = ''
                        }}
                      />
                    </label>
                  ) : null}
                </div>
                {(selectedRangeUuid || createRangeOpen) && pending.length ? (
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
                              : f.source === 'reference'
                                ? ' (selected plaza reference)'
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
          {plazaIdentifier && !periodLoading && (selectedRangeUuid || createRangeOpen) ? (
            <>
              {(period?.files || []).some((f) => f.slot === 'full_exempt_final') ? (
                <p className="text-small text-muted-foreground">
                  A Full Exempt final is registered for this saved range.
                </p>
              ) : null}
              <Button
                type="button"
                disabled={
                  busy ||
                  !plazaIdentifier ||
                  !hasUnsavedChanges ||
                  (createRangeOpen && !canSaveNewRange)
                }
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
              Each check unlocks when its required files are present in this saved range. Plaza analytics runs once with the range&apos;s VRN/ETC files.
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
                  statusText = `Missing: ${e15MissingOther.map(slotLabel).join(', ')}. No Full Exempt final is registered for this range.`
                } else if (
                  e15NeedsExempt &&
                  selectedCodes.includes(E15_CODE) &&
                  selectedCodes.includes(FULL_EXEMPT_CODE)
                ) {
                  statusText = 'E15 will run after Full Exempt finishes for this range.'
                } else if (e15NeedsExempt && !fullExemptProgram?.enabled) {
                  const need = (fullExemptProgram?.missing_slots || [])
                    .map(slotLabel)
                    .join(', ')
                  statusText = need
                    ? `No Full Exempt final is registered for this range. Full Exempt also needs: ${need}`
                    : 'No Full Exempt final is registered for this range. Run Exempt Query — Full Process as well.'
                } else if (e15NeedsExempt) {
                  statusText =
                    'No Full Exempt final is registered for this range. Select E15 to run Full Exempt as well.'
                } else if (!p.enabled) {
                  statusText = `Missing: ${(p.missing_slots || []).map(slotLabel).join(', ') || 'inputs'}`
                } else if (
                  (p.code === FULL_EXEMPT_CODE || p.code === 'e05') &&
                  !ratesAvailable
                ) {
                  statusText =
                    'Rates needed: upload one in this range, or add a plaza Rates file covering the whole range.'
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
                    !(
                      (p.code === FULL_EXEMPT_CODE || p.code === 'e05') &&
                      !ratesAvailable &&
                      !selectedCodes.includes(p.code)
                    )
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
                      ((p.code === FULL_EXEMPT_CODE || p.code === 'e05') &&
                        !ratesAvailable &&
                        !selectedCodes.includes(p.code))
                    }
                    onChange={() => {
                      if (
                        (p.code === FULL_EXEMPT_CODE || p.code === 'e05') &&
                        !ratesAvailable &&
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
              {selectedCodes.includes(E15_CODE) ? (
                <E15MatchHoursInput
                  value={e15Hours}
                  onChange={setE15Hours}
                  disabled={busy || selectedRunActive || selectedRunInterrupted}
                />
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
                    Run status — {run.range_label || 'Selected range'}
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
        description={`In-progress work for ${actionRun?.range_label || 'this run'} will be discarded. Uploaded input files will remain available.`}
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
            Stop this run
          </Button>
        </div>
      </Dialog>

      <Dialog
        open={exemptPromptOpen}
        onClose={() => {
          if (!busy) closeExemptPrompt()
        }}
        title="Run Full Exempt for this range?"
        description={
          fullExemptProgram?.enabled
            ? 'No Full Exempt final is registered for this range. E15 needs one. Run Exempt Query — Full Process in this process. E15 will start after it finishes.'
            : `No Full Exempt final is registered for this range. E15 needs one. Upload the Full Exempt files first${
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
