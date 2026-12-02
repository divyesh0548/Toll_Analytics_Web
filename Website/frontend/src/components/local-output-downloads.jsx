import { useEffect, useState } from 'react'
import { Archive, Download, Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  downloadExceptionJobOutput,
  downloadExceptionJobOutputsZip,
  listExceptionJobOutputs,
} from '@/lib/api'

export function LocalOutputDownloads({ jobUuid, enabled, title = 'Output files' }) {
  const [files, setFiles] = useState(null)
  const [error, setError] = useState('')
  const [busyPath, setBusyPath] = useState('')
  const [selectedKeys, setSelectedKeys] = useState(() => new Set())

  useEffect(() => {
    if (!enabled || !jobUuid) {
      setFiles(null)
      return undefined
    }
    let cancelled = false
    setError('')
    listExceptionJobOutputs(jobUuid)
      .then((data) => {
        if (!cancelled) {
          const s3Files = (data.output_files || []).map((file) => ({
            ...file,
            relative_path: '',
            name: file.original_file_name,
          }))
          const s3FileNames = new Set(
            s3Files
              .map((file) => String(file.name || '').trim().toLowerCase())
              .filter(Boolean),
          )
          const localFiles = (data.files || []).filter((file) => {
            const name = String(file.name || '').trim().toLowerCase()
            return !name || !s3FileNames.has(name)
          })
          setFiles([
            ...s3Files,
            ...localFiles,
          ])
          setSelectedKeys(new Set())
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setFiles([])
          setError(err.message || 'Could not list output files')
        }
      })
    return () => {
      cancelled = true
    }
  }, [enabled, jobUuid])

  if (!enabled || !jobUuid) return null

  async function handleDownload(file) {
    const key = file.relative_path || file.s3_key || file.id
    setBusyPath(key)
    setError('')
    try {
      if (file.file_url) {
        window.open(file.file_url, '_blank', 'noopener,noreferrer')
      } else {
        await downloadExceptionJobOutput(jobUuid, file.relative_path, file.name)
      }
    } catch (err) {
      setError(err.message || 'Download failed')
    } finally {
      setBusyPath('')
    }
  }

  function fileKey(file) {
    return file.relative_path || file.s3_key || `${file.id}:${file.name}`
  }

  const selectedFiles = (files || []).filter((file) => selectedKeys.has(fileKey(file)))
  const allSelected = Boolean(files?.length) && selectedFiles.length === files.length

  function toggleFile(file) {
    const key = fileKey(file)
    setSelectedKeys((current) => {
      const next = new Set(current)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  async function handleDownloadSelected() {
    if (selectedFiles.length === 1) {
      await handleDownload(selectedFiles[0])
      return
    }
    setBusyPath('__selected__')
    setError('')
    try {
      await downloadExceptionJobOutputsZip(jobUuid, selectedFiles)
    } catch (err) {
      setError(err.message || 'Could not download selected files')
    } finally {
      setBusyPath('')
    }
  }

  return (
    <div className="space-y-2 rounded-sm border border-border bg-secondary/30 px-3 py-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <p className="text-body font-medium">{title}</p>
          <p className="text-small text-muted-foreground">
            Select multiple files to download them together as a ZIP.
          </p>
        </div>
        {selectedFiles.length > 0 ? (
          <Button
            type="button"
            size="sm"
            disabled={Boolean(busyPath)}
            onClick={handleDownloadSelected}
          >
            {busyPath === '__selected__' ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : selectedFiles.length > 1 ? (
              <Archive className="h-3.5 w-3.5" />
            ) : (
              <Download className="h-3.5 w-3.5" />
            )}
            Download selected ({selectedFiles.length})
          </Button>
        ) : null}
      </div>
      {files === null ? (
        <p className="flex items-center gap-2 text-small text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          Looking for output files…
        </p>
      ) : null}
      {files && files.length === 0 ? (
        <p className="text-small text-muted-foreground">
          No output files are available for this run.
        </p>
      ) : null}
      {files && files.length > 0 ? (
        <div className="space-y-1">
          <label className="flex items-center gap-2 border-b border-border pb-2 text-small text-muted-foreground">
            <input
              type="checkbox"
              checked={allSelected}
              onChange={(event) => {
                if (event.target.checked) {
                  setSelectedKeys(new Set(files.map(fileKey)))
                } else {
                  setSelectedKeys(new Set())
                }
              }}
              aria-label="Select all output files"
            />
            Select all files
          </label>
          <ul className="space-y-1">
            {files.map((file) => (
              <li
                key={fileKey(file)}
                className="flex flex-wrap items-center justify-between gap-2 py-1"
              >
                <label className="flex min-w-0 flex-1 items-center gap-2">
                  <input
                    type="checkbox"
                    checked={selectedKeys.has(fileKey(file))}
                    onChange={() => toggleFile(file)}
                    aria-label={`Select ${file.name}`}
                  />
                  <span className="truncate text-body">{file.name}</span>
                </label>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={Boolean(busyPath)}
                  onClick={() => handleDownload(file)}
                >
                  {busyPath === fileKey(file) ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Download className="h-3.5 w-3.5" />
                  )}
                  Download
                </Button>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {error ? <p className="text-small text-red-600 dark:text-red-300">{error}</p> : null}
    </div>
  )
}
