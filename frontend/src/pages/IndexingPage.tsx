// src/pages/IndexingPage.tsx
// ───────────────────────────
// Resume upload + incremental indexing pipeline management.

import { useState, useRef, useCallback, useEffect } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  Database, Play, Trash2, CheckCircle2, AlertCircle,
  UploadCloud, FileText, X, RefreshCw, RefreshCcw,
  ChevronDown, ChevronUp, AlertOctagon, StopCircle,
} from 'lucide-react'
import toast from 'react-hot-toast'
import {
  uploadResumes, fetchResumeFiles,
  deleteResumeFile, runIndexing, reindexAll, resetIndexing,
  fetchFailedParses, retryFailedParses, clearFailedParses, cancelIndexing,
  fetchAutoIndexStatus, fetchIndexingProgress, clearIndexingProgress,
} from '../services/api'
import type { ResumeFileOut, IndexingResult, Stream, IndexingProgress } from '../types'
import { ALL_STREAMS } from '../types'
import BackButton from '../components/BackButton'

// ─────────────────────────────────────────────────────────────
// Helpers
// ─────────────────────────────────────────────────────────────
const ALLOWED_EXTS = ['.pdf', '.docx', '.txt']

function validateFiles(files: File[]): { valid: File[]; invalid: string[] } {
  const valid: File[] = []
  const invalid: string[] = []
  for (const f of files) {
    const ext = '.' + f.name.split('.').pop()?.toLowerCase()
    if (!ALLOWED_EXTS.includes(ext)) {
      invalid.push(`${f.name} — unsupported type (allowed: PDF, DOCX, TXT)`)
    } else if (f.size > 10 * 1024 * 1024) {
      invalid.push(`${f.name} — too large (max 10 MB)`)
    } else {
      valid.push(f)
    }
  }
  return { valid, invalid }
}

function formatSize(kb: number): string {
  return kb >= 1024 ? `${(kb / 1024).toFixed(1)} MB` : `${kb.toFixed(0)} KB`
}

// Label of an icon-only action button: hidden until the button is hovered
// or keyboard-focused, then slides open (one button at a time).
const EXPAND_LABEL =
  'max-w-0 overflow-hidden whitespace-nowrap transition-all duration-200 ' +
  'group-hover:max-w-[12rem] group-hover:ml-2 group-focus-visible:max-w-[12rem] group-focus-visible:ml-2'

// ─────────────────────────────────────────────────────────────
// File row
// ─────────────────────────────────────────────────────────────
function FileRow({
  file,
  onDelete,
  deleting,
}: {
  file: ResumeFileOut
  onDelete: (filename: string) => void
  deleting: boolean
}) {
  return (
    <div className="flex items-center gap-3 px-4 py-3 border-b border-slate-100 last:border-0 hover:bg-slate-50 transition-colors">
      <FileText size={16} className="text-slate-400 shrink-0" />

      <div className="flex-1 min-w-0">
        <p className="text-sm font-medium text-slate-800 truncate">{file.filename}</p>
        <p className="text-[11px] text-slate-400 mt-0.5">
          {formatSize(file.file_size_kb)} &middot; {new Date(file.uploaded_at).toLocaleString()}
          {file.candidate_name && (
            <span className="ml-2 text-sky-600 font-medium">{file.candidate_name}</span>
          )}
        </p>
      </div>

      {file.is_indexed ? (
        <span className="flex items-center gap-1 text-[11px] font-semibold text-emerald-700 bg-emerald-50 border border-emerald-200 px-2 py-0.5 rounded-full shrink-0">
          <CheckCircle2 size={11} /> Indexed
        </span>
      ) : (
        <span className="flex items-center gap-1 text-[11px] font-semibold text-amber-700 bg-amber-50 border border-amber-200 px-2 py-0.5 rounded-full shrink-0">
          <AlertCircle size={11} /> Pending
        </span>
      )}

      <button
        onClick={() => onDelete(file.filename)}
        disabled={deleting}
        title="Delete file"
        className="text-slate-300 hover:text-red-500 disabled:opacity-40 transition-colors shrink-0 ml-1"
      >
        <Trash2 size={14} />
      </button>
    </div>
  )
}

// ─────────────────────────────────────────────────────────────
// Last run result banner
// ─────────────────────────────────────────────────────────────
function RunResultBanner({ result }: { result: IndexingResult }) {
  const [expanded, setExpanded] = useState(false)
  const hasErrors = result.errors.length > 0

  return (
    <div className={`rounded-2xl border ${result.cancelled ? 'bg-amber-50 border-amber-200' : hasErrors ? 'bg-amber-50 border-amber-200' : 'bg-green-50 border-green-200'}`}>
      <div className="px-4 py-3 flex items-center justify-between">
        <p className={`text-sm font-semibold flex items-center gap-1.5 ${hasErrors || result.cancelled ? 'text-amber-700' : 'text-green-700'}`}>
          {result.cancelled
            ? <><StopCircle size={14} /> Indexing stopped early</>
            : hasErrors
            ? <><AlertCircle size={14} /> Completed with warnings</>
            : <><CheckCircle2 size={14} /> Indexing complete</>
          }
        </p>
        <div className="flex gap-4 text-sm">
          <span className="text-slate-600">Total: <strong>{result.total}</strong></span>
          <span className="text-emerald-700">New: <strong>{result.indexed}</strong></span>
          <span className="text-sky-600">Skipped: <strong>{result.skipped}</strong></span>
          {hasErrors && (
            <button
              onClick={() => setExpanded((v) => !v)}
              className="text-amber-700 flex items-center gap-0.5 text-xs"
            >
              {result.errors.length} error{result.errors.length > 1 ? 's' : ''}
              {expanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
            </button>
          )}
        </div>
      </div>
      {expanded && (
        <ul className="px-4 pb-3 space-y-0.5">
          {result.errors.map((e, i) => (
            <li key={i} className="text-xs text-amber-800">• {e}</li>
          ))}
        </ul>
      )}
    </div>
  )
}

// ─────────────────────────────────────────────────────────────
// Failed parses queue — resumes that exhausted all parse retries
// ─────────────────────────────────────────────────────────────
function FailedParsesPanel() {
  const queryClient = useQueryClient()
  const [expanded, setExpanded] = useState(false)

  const { data, isLoading } = useQuery({
    queryKey: ['failed-parses'],
    queryFn: fetchFailedParses,
  })

  const retryMutation = useMutation({
    mutationFn: retryFailedParses,
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ['failed-parses'] })
      queryClient.invalidateQueries({ queryKey: ['resume-files'] })
      const msg = `${result.indexed} recovered, ${result.total - result.indexed} still failing`
      if (result.total - result.indexed > 0) toast.error(msg)
      else toast.success(msg)
    },
    onError: (e: any) => toast.error(e?.response?.data?.detail || 'Retry failed.'),
  })

  const clearMutation = useMutation({
    mutationFn: clearFailedParses,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['failed-parses'] })
      toast.success('Failed list cleared. Run the pipeline again to re-index these resumes.')
    },
    onError: (e: any) => toast.error(e?.response?.data?.detail || 'Could not clear failed list.'),
  })

  const total = data?.total ?? 0
  if (!isLoading && total === 0) return null

  return (
    <div className="bg-white border border-red-200 rounded-2xl shadow-sm overflow-hidden">
      <div className="flex items-center hover:bg-red-50/50 transition-colors">
        <button
          onClick={() => setExpanded((v) => !v)}
          className="flex-1 pl-4 pr-2 py-3 flex items-center justify-between"
        >
          <span className="flex items-center gap-2 text-sm font-semibold text-red-700">
            <AlertOctagon size={15} />
            {isLoading ? 'Checking failed parses…' : `${total} resume${total === 1 ? '' : 's'} failed to parse`}
          </span>
          {expanded ? <ChevronUp size={14} className="text-red-400" /> : <ChevronDown size={14} className="text-red-400" />}
        </button>
        <button
          onClick={() => clearMutation.mutate()}
          disabled={clearMutation.isPending || isLoading}
          title="Clear failed list"
          aria-label="Clear failed list"
          className="mr-3 p-1 rounded text-red-300 hover:text-red-600 hover:bg-red-100 disabled:opacity-40 transition-colors"
        >
          <X size={15} />
        </button>
      </div>

      {expanded && (
        <div className="border-t border-red-100">
          <div className="max-h-64 overflow-y-auto">
            {(data?.failed ?? []).map((f) => (
              <div key={f.source_file_id} className="px-4 py-3 border-b border-red-50 last:border-0">
                <div className="flex items-center justify-between gap-3">
                  <p className="text-sm font-medium text-slate-800 truncate">{f.file_name}</p>
                  <span className="text-[11px] text-slate-400 shrink-0">{f.attempts} attempt{f.attempts !== 1 ? 's' : ''}</span>
                </div>
                <p className="text-xs text-red-600 mt-0.5">{f.error}</p>
              </div>
            ))}
          </div>
          <div className="px-4 py-3 bg-red-50/50">
            <button
              onClick={() => retryMutation.mutate()}
              disabled={retryMutation.isPending}
              className="w-full flex items-center justify-center gap-2 py-2 bg-red-600 text-white
                         rounded-lg text-sm font-semibold hover:bg-red-700 disabled:opacity-50 transition-colors"
            >
              {retryMutation.isPending ? (
                <><div className="w-3.5 h-3.5 border-2 border-white border-t-transparent rounded-full animate-spin" /> Retrying…</>
              ) : (
                <><RefreshCw size={14} /> Retry All Failed</>
              )}
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

// ─────────────────────────────────────────────────────────────
// Live indexing progress — resumes appear one by one as they finish
// ─────────────────────────────────────────────────────────────
const STATUS_STYLE: Record<string, { icon: JSX.Element; text: string; label: string }> = {
  indexed: { icon: <CheckCircle2 size={14} className="text-emerald-500 shrink-0" />, text: 'text-emerald-700', label: 'Indexed' },
  updated: { icon: <RefreshCw size={14} className="text-sky-500 shrink-0" />,       text: 'text-sky-700',     label: 'Updated' },
  failed:  { icon: <AlertCircle size={14} className="text-red-500 shrink-0" />,     text: 'text-red-600',     label: 'Failed'  },
}

function LiveProgressPanel({ progress, stopping, onDismiss }: {
  progress: IndexingProgress; stopping: boolean; onDismiss: () => void
}) {
  const pct = progress.total > 0 ? Math.round((progress.done / progress.total) * 100) : 0
  const title = progress.running
    ? stopping ? 'Stopping — finishing the current resume…'
      : progress.kind === 'auto' ? 'Auto-indexing in progress…'
      : progress.kind === 'reindex' ? 'Re-indexing resumes…' : 'Indexing resumes…'
    : 'Last indexing run'

  return (
    <div className="bg-white border border-sky-200 rounded-2xl shadow-sm overflow-hidden">
      <div className="px-5 py-4 space-y-2">
        <div className="flex items-center gap-3">
          {progress.running
            ? <div className="w-5 h-5 border-[3px] border-cyan-400 border-t-transparent rounded-full animate-spin shrink-0" />
            : <CheckCircle2 size={18} className="text-emerald-500 shrink-0" />}
          <p className="font-semibold text-slate-700 text-sm flex-1">{title}</p>
          <span className="text-xs font-semibold text-slate-500">
            {progress.done}{progress.total > 0 ? ` / ${progress.total}` : ''} done
          </span>
          {!progress.running && (
            <button
              type="button"
              onClick={onDismiss}
              title="Clear"
              aria-label="Clear last indexing run"
              className="-mr-1 p-1 rounded text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition-colors"
            >
              <X size={15} />
            </button>
          )}
        </div>
        {progress.total > 0 && (
          <div className="h-1.5 bg-slate-100 rounded-full overflow-hidden" role="progressbar"
            aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
            <div className="h-full bg-cyan-400 transition-all duration-500" style={{ width: `${pct}%` }} />
          </div>
        )}
        {progress.running && (
          <p className="text-xs text-slate-400 truncate">
            {progress.current ? <>Parsing <span className="text-slate-600 font-medium">{progress.current}</span>…</>
              : progress.total === 0 ? 'Checking Drive for new or modified resumes…' : 'Finishing up…'}
          </p>
        )}
      </div>

      {progress.items.length > 0 && (
        <ul className="border-t border-slate-100 max-h-64 overflow-y-auto" aria-live="polite">
          {progress.items.map((it) => {
            const st = STATUS_STYLE[it.status] ?? STATUS_STYLE.indexed
            return (
              <li key={`${it.file_name}-${it.at}`}
                className="flex items-center gap-3 px-5 py-2.5 border-b border-slate-50 last:border-0">
                {st.icon}
                <div className="min-w-0 flex-1">
                  <p className="text-sm font-medium text-slate-800 truncate">
                    {it.candidate_name || it.file_name}
                    {it.role && <span className="text-slate-400 font-normal"> · {it.role}</span>}
                  </p>
                  <p className="text-[11px] text-slate-400 truncate" title={it.error || it.file_name}>
                    {it.status === 'failed' && it.error ? it.error : it.file_name}
                  </p>
                </div>
                {it.stream && (
                  <span className="text-[10px] px-1.5 py-0.5 rounded-full bg-slate-100 text-slate-500 shrink-0">{it.stream}</span>
                )}
                <span className={`text-[11px] font-semibold shrink-0 ${st.text}`}>{st.label}</span>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}

// ─────────────────────────────────────────────────────────────
// Background auto-indexing status
// ─────────────────────────────────────────────────────────────
function formatWhen(iso: string | null): string {
  if (!iso) return '—'
  const diffMin = Math.round((new Date(iso).getTime() - Date.now()) / 60000)
  const abs = Math.abs(diffMin)
  const span = abs < 1 ? 'now' : abs < 60 ? `${abs} min` : `${Math.round(abs / 60)} h`
  if (span === 'now') return 'now'
  return diffMin < 0 ? `${span} ago` : `in ${span}`
}

function AutoIndexPanel() {
  const { data } = useQuery({
    queryKey: ['auto-index-status'],
    queryFn: fetchAutoIndexStatus,
    refetchInterval: (q) => (q.state.data?.running ? 15_000 : 5 * 60_000),
  })
  if (!data) return null

  const last = data.last_result
  let body: JSX.Element
  if (!data.enabled) {
    body = <p className="text-xs text-slate-500">Turned off on the server (AUTO_INDEX_ENABLED=false).</p>
  } else if (!data.has_drive_access) {
    body = <p className="text-xs text-amber-700">Sign out and sign in again to give auto-indexing Drive access.</p>
  } else if (data.streams.length === 0) {
    body = (
      <p className="text-xs text-slate-500">
        Run the Index Pipeline once with a Drive stream selected — that stream will then be kept in sync automatically.
      </p>
    )
  } else {
    body = (
      <div className="space-y-1 text-xs text-slate-600">
        <p>Streams: <strong className="text-slate-800">{data.streams.join(', ')}</strong></p>
        <p>
          Last sync: <strong className="text-slate-800">{formatWhen(data.last_run_at)}</strong>
          {' · '}Next: <strong className="text-slate-800">{data.running ? 'running now…' : formatWhen(data.next_run_at)}</strong>
        </p>
        {last && (
          <p className="text-slate-500">
            Last run: {last.indexed} new, {last.updated} updated, {last.skipped} unchanged
            {last.errors.length > 0 && <span className="text-amber-700"> · {last.errors.length} error{last.errors.length > 1 ? 's' : ''}</span>}
          </p>
        )}
      </div>
    )
  }

  return (
    <div className="bg-white border border-slate-200 rounded-2xl p-5 shadow-sm space-y-2">
      <h3 className="font-semibold text-slate-700 text-sm flex items-center gap-2">
        <RefreshCw size={14} className={`text-sky-500 ${data.running ? 'animate-spin' : ''}`} />
        Auto-Indexing
        <span className="ml-auto text-[10px] px-1.5 py-0.5 rounded-full font-semibold bg-sky-50 text-sky-700 border border-sky-200">
          every {data.interval_hours}h
        </span>
      </h3>
      {body}
      <p className="text-[11px] text-slate-400">New and modified resumes in the Drive folders are picked up automatically.</p>
    </div>
  )
}

// ─────────────────────────────────────────────────────────────
// Main page
// ─────────────────────────────────────────────────────────────
export default function IndexingPage() {
  const queryClient = useQueryClient()
  const [dragOver, setDragOver] = useState(false)
  const [showConfirmReset, setShowConfirmReset] = useState(false)
  const [deletingFile, setDeletingFile] = useState<string | null>(null)
  const [selectedStreams, setSelectedStreams] = useState<Stream[]>([])
  const fileInputRef = useRef<HTMLInputElement>(null)

  const toggleStream = (stream: Stream) => {
    setSelectedStreams((prev) =>
      prev.includes(stream) ? prev.filter((s) => s !== stream) : [...prev, stream]
    )
  }

  // ── Queries ──────────────────────────────────────────────
  const { data: resumeList, isLoading: listLoading } = useQuery({
    queryKey: ['resume-files'],
    queryFn: fetchResumeFiles,
  })

  // ── Mutations ────────────────────────────────────────────
  const uploadMutation = useMutation({
    mutationFn: uploadResumes,
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['resume-files'] })
      if (data.errors.length > 0) {
        toast.error(`${data.saved.length} uploaded, ${data.errors.length} failed`)
      } else {
        toast.success(data.message)
      }
    },
    onError: () => toast.error('Upload failed. Please try again.'),
  })

  const indexMutation = useMutation({
    mutationFn: (streams: Stream[]) => runIndexing({ streams }),
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['resume-files'] })
      queryClient.invalidateQueries({ queryKey: ['auto-index-status'] })
      const msg = data.cancelled
        ? `Stopped — ${data.indexed} indexed before cancelling`
        : `${data.indexed} new, ${data.updated} updated, ${data.skipped} unchanged`
      if (data.cancelled) {
        toast(msg, { icon: '🛑' })
      } else if (data.errors.length > 0) {
        toast.error(`${msg} (${data.errors.length} error${data.errors.length > 1 ? 's' : ''})`)
      } else {
        toast.success(msg)
      }
    },
    onError: (e: any) => toast.error(e?.response?.data?.detail || 'Indexing failed.'),
  })

  const reindexMutation = useMutation({
    mutationFn: (streams: Stream[]) => reindexAll({ streams }),
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['resume-files'] })
      queryClient.invalidateQueries({ queryKey: ['auto-index-status'] })
      if (data.cancelled) {
        toast(`Stopped — ${data.indexed} re-indexed before cancelling`, { icon: '🛑' })
      } else {
        toast.success(`Re-indexed ${data.indexed} file(s)`)
      }
    },
    onError: (e: any) => toast.error(e?.response?.data?.detail || 'Re-index failed.'),
  })

  const cancelMutation = useMutation({
    mutationFn: cancelIndexing,
    onSuccess: () => toast('Stopping — finishing the current resume…', { icon: '⏳' }),
    onError: () => toast.error('Failed to send stop request.'),
  })

  const resetMutation = useMutation({
    mutationFn: resetIndexing,
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['resume-files'] })
      setShowConfirmReset(false)
      toast.success(data.message)
    },
    onError: () => toast.error('Reset failed.'),
  })

  // ── File handling ────────────────────────────────────────
  const handleFiles = useCallback((files: FileList | null) => {
    if (!files || files.length === 0) return
    const { valid, invalid } = validateFiles(Array.from(files))
    if (invalid.length > 0) {
      invalid.forEach((msg) => toast.error(msg, { duration: 4000 }))
    }
    if (valid.length > 0) {
      uploadMutation.mutate(valid)
    }
  }, [uploadMutation])

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault()
    setDragOver(false)
    handleFiles(e.dataTransfer.files)
  }, [handleFiles])

  const handleDelete = async (filename: string) => {
    setDeletingFile(filename)
    try {
      await deleteResumeFile(filename)
      queryClient.invalidateQueries({ queryKey: ['resume-files'] })
      toast.success(`'${filename}' deleted.`)
    } catch {
      toast.error('Delete failed.')
    } finally {
      setDeletingFile(null)
    }
  }

  const pendingCount = resumeList?.pending_count ?? 0
  const totalFiles  = resumeList?.total_files ?? 0
  const indexedCount = resumeList?.indexed_count ?? 0
  // Live progress: poll while a run is going (manual run, or an auto run the
  // poll discovers); each time a resume finishes, refresh the file list so the
  // INDEXED counter and file badges update immediately.
  const runPending = indexMutation.isPending || reindexMutation.isPending
  const { data: progress } = useQuery({
    queryKey: ['indexing-progress'],
    queryFn: fetchIndexingProgress,
    refetchInterval: (q) => (runPending || q.state.data?.running ? 1500 : 60_000),
  })
  const doneCount = progress?.done ?? 0
  useEffect(() => {
    if (doneCount > 0) queryClient.invalidateQueries({ queryKey: ['resume-files'] })
  }, [doneCount, queryClient])
  const showProgress = runPending || !!progress?.running || (progress?.items.length ?? 0) > 0

  // × on the finished "Last indexing run" card — hide now, clear on the server
  const dismissProgress = () => {
    const empty: IndexingProgress = { running: false, kind: null, total: 0, done: 0, current: null, items: [] }
    queryClient.setQueryData(['indexing-progress'], empty)
    clearIndexingProgress().catch(() => queryClient.invalidateQueries({ queryKey: ['indexing-progress'] }))
  }

  // Pipeline controls need at least one Drive stream ticked
  const requireStream = (): boolean => {
    if (selectedStreams.length > 0) return true
    toast.error('Please select at least one Drive stream (Digital, QA or Salesforce) to index.', { id: 'no-stream' })
    return false
  }

  const isBusy = indexMutation.isPending || reindexMutation.isPending || uploadMutation.isPending

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-3">
        <BackButton to="/app/home" label="Back to Home" />
        <div className="min-w-0">
          <h2 className="text-2xl font-bold text-slate-800 flex items-center gap-2">
            <Database size={24} /> Resume Indexing
          </h2>
          <p className="text-slate-500 text-sm mt-1">
            Upload resumes, then run the indexing pipeline to build BM25-ready profiles for fast candidate matching.
          </p>
        </div>
      </div>

      {/* Row 1 — upload + uploaded files. The file list card is pinned to the
          Upload card's height on desktop and scrolls inside. */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-1">
          {/* Upload zone — fills the row so both cards share top and bottom edges */}
          <div className="h-full bg-white border border-slate-200 rounded-2xl p-5 shadow-sm space-y-4">
            <h3 className="font-semibold text-slate-700 text-sm">Upload Resumes</h3>

            <div
              onDragOver={(e) => { e.preventDefault(); setDragOver(true) }}
              onDragLeave={() => setDragOver(false)}
              onDrop={handleDrop}
              onClick={() => fileInputRef.current?.click()}
              className={`
                border-2 border-dashed rounded-xl p-6 text-center cursor-pointer
                transition-colors select-none
                ${dragOver
                  ? 'border-cyan-400 bg-cyan-50'
                  : 'border-slate-200 hover:border-cyan-300 hover:bg-slate-50'
                }
                ${uploadMutation.isPending ? 'opacity-60 pointer-events-none' : ''}
              `}
            >
              {uploadMutation.isPending ? (
                <div className="flex flex-col items-center gap-2">
                  <div className="w-6 h-6 border-2 border-cyan-400 border-t-transparent rounded-full animate-spin" />
                  <p className="text-xs text-slate-500">Uploading…</p>
                </div>
              ) : (
                <>
                  <UploadCloud size={28} className={`mx-auto mb-2 ${dragOver ? 'text-cyan-500' : 'text-slate-300'}`} />
                  <p className="text-sm font-medium text-slate-600">
                    {dragOver ? 'Drop files here' : 'Click or drag & drop'}
                  </p>
                  <p className="text-[11px] text-slate-400 mt-1">PDF, DOCX, TXT · max 10 MB each</p>
                </>
              )}
            </div>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              accept=".pdf,.docx,.txt"
              className="hidden"
              onChange={(e) => handleFiles(e.target.files)}
            />

            {/* Stats bar */}
            <div className="grid grid-cols-3 gap-2 text-center">
              {[
                { label: 'Uploaded', value: totalFiles, color: 'text-slate-700' },
                { label: 'Indexed', value: indexedCount, color: 'text-emerald-600' },
                { label: 'Pending', value: pendingCount, color: 'text-amber-600' },
              ].map(({ label, value, color }) => (
                <div key={label} className="bg-slate-50 rounded-lg py-2">
                  <p className={`text-xl font-black ${color}`}>{listLoading ? '…' : value}</p>
                  <p className="text-[10px] text-slate-400 font-medium uppercase tracking-wide">{label}</p>
                </div>
              ))}
            </div>
          </div>
        </div>
        <div className="lg:col-span-2 relative min-h-[18rem] lg:min-h-0">
          {/* File list */}
          <div className="bg-white border border-slate-200 rounded-2xl shadow-sm overflow-hidden
                          flex flex-col lg:absolute lg:inset-0">
            <div className="px-4 py-3 border-b border-slate-100 flex items-center justify-between shrink-0">
              <h3 className="font-semibold text-slate-700 text-sm">
                Uploaded Resumes {totalFiles > 0 && `(${totalFiles})`}
              </h3>
              {totalFiles > 0 && (
                <span className="text-[11px] text-slate-400">
                  {indexedCount} indexed · {pendingCount} pending
                </span>
              )}
            </div>

            {listLoading ? (
              <div className="flex-1 flex flex-col items-center justify-center py-16 text-center">
                <RefreshCw size={24} className="mx-auto text-slate-300 animate-spin mb-2" />
                <p className="text-sm text-slate-400">Loading files…</p>
              </div>
            ) : totalFiles === 0 ? (
              <div className="flex-1 flex flex-col items-center justify-center py-12 text-center">
                <UploadCloud size={44} className="mx-auto text-slate-200 mb-3" />
                <p className="font-semibold text-slate-500 text-sm">No resumes uploaded yet</p>
                <p className="text-xs text-slate-400 mt-1">
                  Drag &amp; drop or click the upload zone to get started.
                </p>
              </div>
            ) : (
              <div className="flex-1 min-h-0 overflow-y-auto">
                {resumeList!.files.map((f) => (
                  <FileRow
                    key={f.filename}
                    file={f}
                    onDelete={handleDelete}
                    deleting={deletingFile === f.filename}
                  />
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Pipeline controls — floating action bar, centred in the content area.
          Sticky just below the page header, so it stays in view while
          scrolling (and never slides under the sidebar). */}
      <div className="sticky top-20 z-20 mx-auto w-fit max-w-full bg-white/95 backdrop-blur
                      border border-slate-200 rounded-2xl p-3 shadow-2xl ring-1 ring-slate-900/5 space-y-3">
        {/* Streams | actions — one horizontal row (wraps on narrow screens) */}
        <div className="flex flex-wrap items-center gap-3">
          <div className="flex gap-2" role="group" aria-label="Drive streams to index">
            {ALL_STREAMS.map((stream) => {
              const checked = selectedStreams.includes(stream)
              const tint =
                stream === 'Digital' ? (checked ? 'border-blue-400 bg-blue-50'       : 'hover:border-blue-300')
                : stream === 'QA'    ? (checked ? 'border-emerald-400 bg-emerald-50' : 'hover:border-emerald-300')
                :                      (checked ? 'border-violet-400 bg-violet-50'   : 'hover:border-violet-300')
              return (
                <label
                  key={stream}
                  title={`${stream} Drive folder`}
                  className={`h-11 flex items-center gap-2 px-3 rounded-xl border border-slate-200
                              cursor-pointer transition-colors select-none ${tint}`}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => toggleStream(stream)}
                    className="w-4 h-4 accent-blue-900 cursor-pointer shrink-0"
                  />
                  <span className="text-sm font-medium text-slate-700 whitespace-nowrap">{stream}</span>
                </label>
              )
            })}
          </div>

          <div className="hidden md:block w-px h-8 bg-slate-200" aria-hidden="true" />

          {/* Actions. Run is always shown in full; Re-index and Clear are
              icon-only and slide open on hover/focus. */}
          <div className="flex items-stretch gap-2">
          <button
            onClick={() => {
              if (!requireStream()) return
              cancelMutation.reset(); indexMutation.mutate(selectedStreams)
            }}
            disabled={isBusy}
            className="shrink-0 h-11 flex items-center justify-center gap-2 px-5 bg-blue-900 text-white
                       rounded-xl font-semibold text-sm hover:bg-blue-950
                       disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
          >
            {indexMutation.isPending ? (
              <><div className="w-4 h-4 shrink-0 border-2 border-white border-t-transparent rounded-full animate-spin" />
                <span className="whitespace-nowrap">Indexing…</span></>
            ) : (
              <><Play size={15} className="shrink-0" />
                <span className="whitespace-nowrap">Run Index Pipeline{pendingCount > 0 ? ` (${pendingCount} pending)` : ''}</span></>
            )}
          </button>

          <button
            onClick={() => {
              if (!requireStream()) return
              cancelMutation.reset(); reindexMutation.mutate(selectedStreams)
            }}
            disabled={isBusy}
            title="Re-index All Files"
            aria-label="Re-index All Files"
            className="group shrink-0 h-11 flex items-center justify-center px-3 border border-sky-200
                       text-sky-700 rounded-xl text-sm font-medium hover:bg-sky-50
                       focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500
                       disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
          >
            {reindexMutation.isPending ? (
              <><div className="w-3.5 h-3.5 shrink-0 border-2 border-sky-500 border-t-transparent rounded-full animate-spin" />
                <span className="ml-2 whitespace-nowrap">Re-indexing…</span></>
            ) : (
              <><RefreshCw size={15} className="shrink-0" />
                <span className={EXPAND_LABEL}>Re-index All Files</span></>
            )}
          </button>

          <button
            onClick={() => setShowConfirmReset(true)}
            disabled={isBusy || indexedCount === 0 || showConfirmReset}
            title="Clear Indexed Profiles"
            aria-label="Clear Indexed Profiles"
            className="group shrink-0 h-11 flex items-center justify-center px-3 border border-red-200
                       text-red-600 rounded-xl text-sm font-medium hover:bg-red-50
                       focus:outline-none focus-visible:ring-2 focus-visible:ring-red-400
                       disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
          >
            <RefreshCcw size={15} className="shrink-0" />
            <span className={EXPAND_LABEL}>Clear Indexed Profiles</span>
          </button>
          </div>
        </div>

        {/* Stop a running index/reindex */}
        {(indexMutation.isPending || reindexMutation.isPending) && (
          <button
            onClick={() => cancelMutation.mutate()}
            disabled={cancelMutation.isPending || cancelMutation.isSuccess}
            className="w-full flex items-center justify-center gap-2 py-2.5 border border-red-200
                       text-red-600 rounded-xl text-sm font-semibold hover:bg-red-50
                       disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
          >
            <StopCircle size={14} />
            {cancelMutation.isSuccess ? 'Stopping…' : cancelMutation.isPending ? 'Sending stop…' : 'Stop Indexing'}
          </button>
        )}

        {/* Clear Indexed Profiles — confirmation */}
        {showConfirmReset && (
          <div className="border border-red-200 rounded-xl p-3 space-y-2 bg-red-50">
            <p className="text-xs text-red-700 font-semibold">
              Clear all {indexedCount} indexed profiles? Files on disk are kept.
            </p>
            <div className="flex gap-2">
              <button
                onClick={() => resetMutation.mutate()}
                disabled={resetMutation.isPending}
                className="flex-1 py-1.5 bg-red-600 text-white rounded-lg text-xs font-semibold
                           hover:bg-red-700 disabled:opacity-60"
              >
                {resetMutation.isPending ? 'Clearing…' : 'Yes, clear'}
              </button>
              <button
                onClick={() => setShowConfirmReset(false)}
                className="flex-1 py-1.5 border border-slate-300 text-slate-600 rounded-lg text-xs
                           font-medium hover:bg-slate-100"
              >
                Cancel
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Auto-indexing — directly below the action bar */}
      <div className="mx-auto w-full max-w-2xl">
        <AutoIndexPanel />
      </div>

      {/* Run status — progress, last result, failed parses */}
      <div className="space-y-5">
          {/* Failed-parse retry queue */}
          <FailedParsesPanel />

          {/* Last run banner */}
          {(indexMutation.data || reindexMutation.data) && (
            <RunResultBanner result={(indexMutation.data ?? reindexMutation.data)!} />
          )}

          {/* Live progress — resumes appear here one by one as they're indexed */}
          {showProgress && (
            <LiveProgressPanel
              progress={progress && (progress.running || !runPending) ? progress
                : { running: true, kind: reindexMutation.isPending ? 'reindex' : 'manual', total: 0, done: 0, current: null, items: [] }}
              stopping={cancelMutation.isSuccess}
              onDismiss={dismissProgress}
            />
          )}
      </div>
    </div>
  )
}
