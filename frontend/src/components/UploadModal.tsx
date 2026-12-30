import { useEffect, useRef, useState, type DragEvent, type FormEvent } from 'react'
import {
  FileArchive,
  FileUp,
  FolderUp,
  KeyRound,
  Layers,
  Loader2,
  Lock,
  RefreshCw,
  X,
} from 'lucide-react'
import {
  ApiError,
  createDicomStudy,
  deleteDocument,
  finalizeDicomStudy,
  listConditions,
  listScenarios,
  unlockDocument,
  uploadDicomInstances,
  uploadDocument,
} from '../lib/api'
import type { Condition, Scenario } from '../types'

export type DocKind = 'lab_pdf' | 'prescription' | 'scan' | 'vaccination_card'
export type UploadInitialKind = DocKind | 'dicom'
type UploadMode = 'documents' | 'dicom'

const KIND_OPTIONS: { value: DocKind; label: string }[] = [
  { value: 'lab_pdf', label: 'Lab PDF / Report' },
  { value: 'prescription', label: 'Prescription' },
  { value: 'scan', label: 'Medical Scan / Photo' },
  { value: 'vaccination_card', label: 'Vaccination card' },
]

interface Props {
  memberId: string
  initialKind: UploadInitialKind | null
  onClose: (uploadedAny?: boolean) => void
  /** Fired with the new document id once uploaded (or unlocked) successfully. */
  onUploaded: (docId: string, closeModal?: boolean) => void
}

const ACCEPT = '.pdf,.png,.jpg,.jpeg,.webp,.heic,.tif,.tiff'
const ACCEPT_EXT = ['pdf', 'png', 'jpg', 'jpeg', 'webp', 'heic', 'tif', 'tiff']
const DICOM_ACCEPT = '.zip,.dcm,.dic,.dicom,.ima,application/dicom,application/zip'
const DICOM_SKIP_EXT = new Set([
  'exe', 'dll', 'bat', 'cmd', 'inf', 'ini', 'txt', 'html', 'htm', 'css', 'js',
  'json', 'xml', 'pdf', 'jpg', 'jpeg', 'png', 'gif', 'bmp', 'tif', 'tiff',
  'ico', 'mp4', 'avi', 'mov', 'doc', 'docx', 'rar', '7z', 'gz', 'tar', 'db',
  'sh', 'app', 'ds_store',
])

const DICOM_BATCH_MAX_FILES = 24
const DICOM_BATCH_MAX_BYTES = 28 * 1024 * 1024

type ItemStatus = 'queued' | 'uploading' | 'done' | 'duplicate' | 'password_required' | 'error'

interface QueueItem {
  id: string
  file: File
  kind: DocKind
  /** Optional per-file report date (YYYY-MM-DD); blank → auto-detect. */
  reportDate: string
  status: ItemStatus
  progress: number | null
  error: string | null
  docId: string | null
  existingDocumentId: string | null
  existingTitle: string | null
}

// Minimal WebKit FileSystemEntry types for recursive folder drag-and-drop.
interface FsEntry {
  isFile: boolean
  isDirectory: boolean
  name: string
  fullPath?: string
}
interface FsFileEntry extends FsEntry {
  file(success: (file: File) => void, error?: (err: DOMException) => void): void
}
interface FsDirReader {
  readEntries(success: (entries: FsEntry[]) => void, error?: (err: DOMException) => void): void
}
interface FsDirEntry extends FsEntry {
  createReader(): FsDirReader
}

function readAllDirEntries(dir: FsDirEntry): Promise<FsEntry[]> {
  return new Promise((resolve) => {
    const reader = dir.createReader()
    const out: FsEntry[] = []
    const step = () => {
      reader.readEntries(
        (batch) => {
          if (batch.length === 0) {
            resolve(out)
          } else {
            out.push(...batch)
            step()
          }
        },
        () => resolve(out),
      )
    }
    step()
  })
}

async function traverseEntry(entry: FsEntry, out: File[]): Promise<void> {
  if (entry.isFile) {
    const file = await new Promise<File | null>((resolve) => {
      ;(entry as FsFileEntry).file(
        (f) => resolve(f),
        () => resolve(null),
      )
    })
    if (file) out.push(file)
  } else if (entry.isDirectory) {
    if (entry.name === '__MACOSX' || entry.name.startsWith('.')) return
    const children = await readAllDirEntries(entry as FsDirEntry)
    for (const child of children) {
      await traverseEntry(child, out)
    }
  }
}

async function extractDroppedFiles(dt: DataTransfer): Promise<{
  files: File[]
  hasDirectory: boolean
  rootName: string | null
}> {
  const items = Array.from(dt.items ?? [])
  const entries: FsEntry[] = []
  let hasDirectory = false
  let rootName: string | null = null

  for (const item of items) {
    const getter = (item as DataTransferItem & { webkitGetAsEntry?: () => FsEntry | null })
      .webkitGetAsEntry
    if (typeof getter === 'function') {
      const entry = getter.call(item)
      if (entry) {
        if (entry.isDirectory) {
          hasDirectory = true
          if (!rootName) rootName = entry.name
        }
        entries.push(entry)
      }
    }
  }

  if (entries.length > 0 && hasDirectory) {
    const files: File[] = []
    for (const entry of entries) {
      await traverseEntry(entry, files)
    }
    return { files, hasDirectory, rootName }
  }

  const plainFiles = Array.from(dt.files ?? [])
  return {
    files: plainFiles,
    hasDirectory: false,
    rootName: plainFiles.length === 1 ? plainFiles[0].name : null,
  }
}

function isDicomCandidateFile(file: File): boolean {
  if (file.size < 64) return false
  const name = file.name.trim()
  const lower = name.toLowerCase()
  if (!name || lower === 'dicomdir' || lower.startsWith('.') || lower.startsWith('._')) {
    return false
  }
  const rel = ((file as File & { webkitRelativePath?: string }).webkitRelativePath ?? '').toLowerCase()
  if (rel.includes('/__macosx/') || rel.startsWith('__macosx/')) return false
  const dot = lower.lastIndexOf('.')
  if (dot === -1) return true // Extensionless DICOM slices (e.g. IM00001)
  const ext = lower.slice(dot + 1)
  if (ext === 'zip' || ext === 'dcm' || ext === 'dic' || ext === 'dicom' || ext === 'ima') {
    return true
  }
  if (DICOM_SKIP_EXT.has(ext)) return false
  // Allow numeric / scanner-generated suffixes (e.g. MR.1.2.840... or scan.0001)
  return /^\d+$/.test(ext)
}

function looksLikeDicomDrop(files: File[], hasDirectory: boolean): boolean {
  if (hasDirectory) return true
  if (files.length === 0) return false
  let dicomHints = 0
  for (const f of files) {
    const lower = f.name.toLowerCase()
    if (
      lower.endsWith('.zip') ||
      lower.endsWith('.dcm') ||
      lower.endsWith('.dic') ||
      lower.endsWith('.dicom') ||
      lower.endsWith('.ima') ||
      lower === 'dicomdir' ||
      !lower.includes('.')
    ) {
      dicomHints += 1
    }
  }
  return dicomHints > 0 && dicomHints >= files.length / 2
}

function defaultKindForFile(file: File, fallback: DocKind, userPicked: boolean): DocKind {
  // A vaccination card is usually a photo of a paper card — never reclassify it.
  if (userPicked || fallback === 'prescription' || fallback === 'vaccination_card') return fallback
  const ext = file.name.split('.').pop()?.toLowerCase() ?? ''
  if (ext === 'pdf') return fallback === 'scan' ? 'lab_pdf' : fallback
  if (ext === 'tif' || ext === 'tiff') return fallback
  return 'scan'
}

function isKindEditable(status: ItemStatus): boolean {
  return status === 'queued' || status === 'duplicate' || status === 'error'
}

const STATUS_LABEL: Record<ItemStatus, string> = {
  queued: 'Queued',
  uploading: 'Uploading',
  done: 'Done',
  duplicate: 'Duplicate',
  password_required: 'Password required',
  error: 'Failed',
}

function statusBadge(status: ItemStatus): string {
  switch (status) {
    case 'done':
      return 'kd-badge kd-badge-ok'
    case 'uploading':
    case 'duplicate':
    case 'password_required':
      return 'kd-badge kd-badge-warn'
    case 'error':
      return 'kd-badge kd-badge-bad'
    default:
      return 'kd-badge kd-badge-neutral'
  }
}

let itemSeq = 0
const nextItemId = () => `um-item-${++itemSeq}`

function formatBytesMb(bytes: number): string {
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

export function UploadModal({ memberId, initialKind, onClose, onUploaded }: Props) {
  const [mode, setMode] = useState<UploadMode>(initialKind === 'dicom' ? 'dicom' : 'documents')
  const [items, setItems] = useState<QueueItem[]>([])
  const [dragOver, setDragOver] = useState(false)
  const [defaultKind, setDefaultKind] = useState<DocKind>(
    initialKind && initialKind !== 'dicom' ? initialKind : 'lab_pdf',
  )
  const [userPickedKind, setUserPickedKind] = useState(false)
  const [title, setTitle] = useState('')
  const [notes, setNotes] = useState('')
  const [password, setPassword] = useState('')
  /** Episodes the batch is grouped into; only this member's scenarios are offered. */
  const [scenarios, setScenarios] = useState<Scenario[]>([])
  const [scenarioIds, setScenarioIds] = useState<number[]>([])
  /** Long-term conditions the batch is linked to; only this member's are offered. */
  const [conditions, setConditions] = useState<Condition[]>([])
  const [conditionIds, setConditionIds] = useState<number[]>([])
  const [running, setRunning] = useState(false)
  const [error, setError] = useState<string | null>(null)
  /** Per-item unlock passwords — cleared the moment they are submitted (RAM only). */
  const [unlockPw, setUnlockPw] = useState<Record<string, string>>({})
  const [unlockingId, setUnlockingId] = useState<string | null>(null)

  // DICOM study upload state
  const [dicomFiles, setDicomFiles] = useState<File[]>([])
  const [dicomSourceLabel, setDicomSourceLabel] = useState<string | null>(null)
  const [dicomIgnoredCount, setDicomIgnoredCount] = useState(0)
  const [dicomPhase, setDicomPhase] = useState<string | null>(null)
  const [dicomProgress, setDicomProgress] = useState<number>(0)
  const [dicomStats, setDicomStats] = useState<{
    uploadedFiles: number
    totalFiles: number
    seriesCount: number
    instancesAdded: number
  } | null>(null)
  /** Optional exam/report date for the DICOM study; blank → DICOM StudyDate. */
  const [dicomReportDate, setDicomReportDate] = useState('')

  const folderInputRef = useRef<HTMLInputElement | null>(null)
  const dicomFilesInputRef = useRef<HTMLInputElement | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  /** Documents that already exist server-side, including password_required ones. */
  const createdRef = useRef<string[]>([])
  const notifiedRef = useRef<Set<string>>(new Set())

  // Set non-standard webkitdirectory attribute via ref so React + TS stay happy.
  useEffect(() => {
    const el = folderInputRef.current
    if (!el) return
    el.setAttribute('webkitdirectory', '')
    el.setAttribute('directory', '')
  }, [mode])

  function notify(docId: string, closeModal = false) {
    if (notifiedRef.current.has(docId)) return
    notifiedRef.current.add(docId)
    onUploaded(docId, closeModal)
  }

  /**
   * Every exit path (close button, backdrop, Escape, Cancel) notifies the parent
   * about documents created server-side but never surfaced (locked PDFs), so
   * they show up in the refreshed list where the inline unlock form takes over.
   */
  function handleClose() {
    if (running) return
    for (const docId of createdRef.current) notify(docId, false)
    onClose(createdRef.current.length > 0)
  }

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !running) handleClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [onClose, running])

  // Episodes for the active member only — chips stay hidden when there are none.
  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const rows = await listScenarios(memberId)
        if (!cancelled) setScenarios(rows)
      } catch {
        /* no chips without episodes — the upload itself is unaffected */
      }
    })()
    return () => {
      cancelled = true
    }
  }, [memberId])

  // Long-term conditions for the active member only — same tolerant behaviour.
  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const rows = await listConditions(memberId)
        if (!cancelled) setConditions(rows)
      } catch {
        /* no chips without conditions — the upload itself is unaffected */
      }
    })()
    return () => {
      cancelled = true
    }
  }, [memberId])

  function toggleScenario(id: number) {
    setScenarioIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]))
  }

  function toggleCondition(id: number) {
    setConditionIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]))
  }

  function stageDicomSelection(incoming: File[], labelHint?: string | null) {
    if (incoming.length === 0) return
    const kept: File[] = []
    let ignored = 0
    for (const f of incoming) {
      if (isDicomCandidateFile(f)) kept.push(f)
      else ignored += 1
    }
    if (kept.length === 0) {
      setError(
        'No DICOM (.dcm / extensionless slices) or .zip files were found in that selection.',
      )
      return
    }
    let derivedLabel = labelHint ?? null
    if (!derivedLabel) {
      const firstRel = (kept[0] as File & { webkitRelativePath?: string }).webkitRelativePath
      if (firstRel && firstRel.includes('/')) {
        derivedLabel = firstRel.split('/')[0]
      } else if (kept.length === 1) {
        derivedLabel = kept[0].name
      } else {
        derivedLabel = `${kept.length} DICOM files`
      }
    }
    setError(null)
    setDicomFiles(kept)
    setDicomSourceLabel(derivedLabel)
    setDicomIgnoredCount(ignored)
    setMode('dicom')
  }

  function addFiles(incoming: FileList | File[] | null | undefined) {
    const files = Array.from(incoming ?? [])
    if (files.length === 0) return
    if (items.length === 0 && files.every(isDicomCandidateFile)) {
      stageDicomSelection(files, null)
      return
    }
    const accepted: File[] = []
    const rejected: string[] = []
    for (const f of files) {
      const ext = f.name.split('.').pop()?.toLowerCase() ?? ''
      if (ACCEPT_EXT.includes(ext)) accepted.push(f)
      else rejected.push(f.name)
    }
    setError(
      rejected.length > 0
        ? `Unsupported file type: ${rejected.join(', ')}. Supported: PDF, PNG, JPG, WEBP, HEIC, TIF, TIFF (or switch to DICOM Study for .dcm / .zip / folders).`
        : null,
    )
    if (accepted.length === 0) return
    const nextItems: QueueItem[] = accepted.map((file) => ({
      id: nextItemId(),
      file,
      kind: defaultKindForFile(file, defaultKind, userPickedKind),
      reportDate: '',
      status: 'queued' as ItemStatus,
      progress: null,
      error: null,
      docId: null,
      existingDocumentId: null,
      existingTitle: null,
    }))
    setItems((prev) => [...prev, ...nextItems])
    if (accepted.length === 1 && items.length === 0 && !userPickedKind) {
      setDefaultKind(nextItems[0].kind)
    }
  }

  function applyKindToAll(nextKind: DocKind) {
    setDefaultKind(nextKind)
    setUserPickedKind(true)
    setItems((prev) =>
      prev.map((it) => (isKindEditable(it.status) ? { ...it, kind: nextKind } : it)),
    )
  }

  async function onDrop(e: DragEvent<HTMLDivElement>) {
    e.preventDefault()
    setDragOver(false)
    if (running) return
    const { files, hasDirectory, rootName } = await extractDroppedFiles(e.dataTransfer)
    if (files.length === 0) return
    if (mode === 'dicom' || looksLikeDicomDrop(files, hasDirectory)) {
      stageDicomSelection(files, rootName)
    } else {
      addFiles(files)
    }
  }

  function updateItem(id: string, patch: Partial<QueueItem>) {
    setItems((prev) => prev.map((it) => (it.id === id ? { ...it, ...patch } : it)))
  }

  async function uploadOne(
    item: QueueItem,
    opts: { force?: boolean; title?: string | null; closeOnSuccess?: boolean },
    signal: AbortSignal,
  ) {
    updateItem(item.id, { status: 'uploading', progress: 0, error: null })
    try {
      const result = await uploadDocument(
        memberId,
        item.file,
        {
          kind: item.kind,
          title: opts.title ?? null,
          password: password.trim() || null,
          notes: notes.trim() || null,
          force: opts.force ?? false,
          scenarioIds,
          conditionIds,
          reportDate: item.reportDate || undefined,
        },
        (fraction) => updateItem(item.id, { progress: fraction }),
        signal,
      )
      createdRef.current.push(result.document.id)
      if (result.status === 'password_required') {
        updateItem(item.id, {
          status: 'password_required',
          progress: null,
          docId: result.document.id,
        })
      } else {
        updateItem(item.id, {
          status: 'done',
          progress: 1,
          docId: result.document.id,
        })
        notify(result.document.id, opts.closeOnSuccess === true)
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        updateItem(item.id, { status: 'queued', progress: null })
        return
      }
      if (err instanceof ApiError && err.status === 409 && err.data?.duplicate === true) {
        updateItem(item.id, {
          status: 'duplicate',
          progress: null,
          error: err.message,
          existingDocumentId:
            typeof err.data.existing_document_id === 'string'
              ? err.data.existing_document_id
              : null,
          existingTitle:
            typeof err.data.existing_title === 'string' ? err.data.existing_title : null,
        })
        return
      }
      updateItem(item.id, {
        status: 'error',
        progress: null,
        error: err instanceof ApiError ? err.message : 'Upload failed. Please try again.',
      })
    }
  }

  async function startDicomUpload(e: FormEvent) {
    e.preventDefault()
    if (running || dicomFiles.length === 0) return
    const controller = new AbortController()
    abortRef.current = controller
    setRunning(true)
    setError(null)
    setDicomProgress(0)
    setDicomPhase('Creating study in local vault…')

    let docId: string | null = null
    try {
      const created = await createDicomStudy(memberId, {
        title: title.trim() || null,
        notes: notes.trim() || null,
        original_filename: dicomSourceLabel ?? 'dicom_study',
        scenario_ids: scenarioIds,
        reportDate: dicomReportDate || undefined,
      })
      docId = created.document_id

      // Group loose files into bounded batches; upload .zip archives one at a time.
      const batches: File[][] = []
      let currentBatch: File[] = []
      let currentBytes = 0
      for (const file of dicomFiles) {
        const isZip = file.name.toLowerCase().endsWith('.zip')
        if (isZip) {
          if (currentBatch.length > 0) {
            batches.push(currentBatch)
            currentBatch = []
            currentBytes = 0
          }
          batches.push([file])
          continue
        }
        if (
          currentBatch.length >= DICOM_BATCH_MAX_FILES ||
          (currentBatch.length > 0 && currentBytes + file.size > DICOM_BATCH_MAX_BYTES)
        ) {
          batches.push(currentBatch)
          currentBatch = []
          currentBytes = 0
        }
        currentBatch.push(file)
        currentBytes += file.size
      }
      if (currentBatch.length > 0) batches.push(currentBatch)

      const totalFiles = dicomFiles.length
      let uploadedFiles = 0
      let seriesCount = 0
      let instancesAdded = 0
      setDicomStats({ uploadedFiles: 0, totalFiles, seriesCount: 0, instancesAdded: 0 })

      for (let i = 0; i < batches.length; i++) {
        if (controller.signal.aborted) {
          throw new DOMException('Upload cancelled', 'AbortError')
        }
        const batch = batches[i]
        const isZipBatch = batch.length === 1 && batch[0].name.toLowerCase().endsWith('.zip')
        setDicomPhase(
          isZipBatch
            ? `Uploading & unpacking ${batch[0].name}…`
            : `Uploading DICOM slices (${uploadedFiles + 1}–${uploadedFiles + batch.length} of ${totalFiles})…`,
        )
        const res = await uploadDicomInstances(
          memberId,
          docId,
          batch,
          (fraction) => {
            const batchPortion = (fraction ?? 0.5) * batch.length
            setDicomProgress(Math.min(0.95, (uploadedFiles + batchPortion) / totalFiles))
          },
          controller.signal,
        )
        uploadedFiles += batch.length
        seriesCount = res.series_count
        instancesAdded = res.total_instances
        setDicomProgress(Math.min(0.95, uploadedFiles / totalFiles))
        setDicomStats({ uploadedFiles, totalFiles, seriesCount, instancesAdded })
      }

      if (controller.signal.aborted) {
        throw new DOMException('Upload cancelled', 'AbortError')
      }

      setDicomPhase('Indexing series & finalizing study…')
      await finalizeDicomStudy(memberId, docId, {
        title: title.trim() || null,
        notes: notes.trim() || null,
        scenario_ids: scenarioIds,
        reportDate: dicomReportDate || undefined,
      })
      setDicomProgress(1)
      createdRef.current.push(docId)
      notify(docId, true)
    } catch (err) {
      if (docId) {
        // Best-effort cleanup of incomplete draft study so no orphan row remains
        await deleteDocument(memberId, docId).catch(() => undefined)
      }
      if (err instanceof DOMException && err.name === 'AbortError') {
        setError('DICOM upload cancelled.')
      } else {
        setError(
          err instanceof ApiError
            ? err.message
            : 'DICOM study upload failed. Check that the folder or zip contains valid DICOM images.',
        )
      }
    } finally {
      abortRef.current = null
      setRunning(false)
      setDicomPhase(null)
    }
  }

  async function startUpload(e: FormEvent) {
    if (mode === 'dicom') {
      await startDicomUpload(e)
      return
    }
    e.preventDefault()
    if (running) return
    const pending = items.filter((it) => it.status === 'queued')
    if (pending.length === 0) return
    const singleTitle = items.length === 1 ? title.trim() || null : null
    const controller = new AbortController()
    abortRef.current = controller
    setRunning(true)
    setError(null)
    try {
      // Sequential: one file at a time keeps RAM (rendering) bounded on the host.
      const closeOnSuccess = items.length === 1
      for (const item of pending) {
        if (controller.signal.aborted) break
        await uploadOne(item, { title: singleTitle, closeOnSuccess }, controller.signal)
      }
    } finally {
      abortRef.current = null
      setRunning(false)
      setPassword('') // RAM-only: never retain the PDF password past the batch
    }
  }

  async function retryItem(item: QueueItem, force: boolean) {
    if (running) return
    const controller = new AbortController()
    abortRef.current = controller
    setRunning(true)
    try {
      await uploadOne(
        item,
        {
          force,
          title: items.length === 1 ? title.trim() || null : null,
          closeOnSuccess: items.length === 1,
        },
        controller.signal,
      )
    } finally {
      abortRef.current = null
      setRunning(false)
    }
  }

  async function submitUnlock(item: QueueItem) {
    const pw = (unlockPw[item.id] ?? '').trim()
    if (!item.docId || !pw || unlockingId) return
    setUnlockingId(item.id)
    updateItem(item.id, { error: null })
    setUnlockPw((prev) => ({ ...prev, [item.id]: '' })) // RAM-only: clear on submit
    try {
      await unlockDocument(memberId, item.docId, pw)
      updateItem(item.id, { status: 'done', progress: 1, error: null })
      notify(item.docId, items.length === 1)
    } catch (err) {
      updateItem(item.id, {
        error:
          err instanceof ApiError && err.passwordRequired
            ? 'Invalid PDF password — please try again.'
            : err instanceof Error
              ? err.message
              : 'Unlock failed.',
      })
    } finally {
      setUnlockingId(null)
    }
  }

  const queuedCount = items.filter((it) => it.status === 'queued').length
  const doneCount = items.filter((it) => it.status === 'done').length
  const singleFile = items.length === 1
  const multiFile = items.length > 1
  const editableKinds = new Set(
    items.filter((it) => isKindEditable(it.status)).map((it) => it.kind),
  )
  const batchKindValue: DocKind | '__mixed__' =
    items.length === 0
      ? defaultKind
      : singleFile
        ? items[0].kind
        : editableKinds.size === 1
          ? Array.from(editableKinds)[0]
          : editableKinds.size === 0
            ? defaultKind
            : '__mixed__'

  const dicomTotalBytes = dicomFiles.reduce((sum, f) => sum + f.size, 0)
  const dicomHasZip = dicomFiles.some((f) => f.name.toLowerCase().endsWith('.zip'))

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/55 p-4 backdrop-blur-sm sm:p-8"
      role="dialog"
      aria-modal="true"
      aria-label="Upload document"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !running) handleClose()
      }}
    >
      <div className="kd-card w-full max-w-lg p-6 shadow-2xl">
        <div className="flex items-center justify-between">
          <h1 className="font-serif text-2xl tracking-tight">Add to local vault</h1>
          <button
            className="kd-btn kd-btn-ghost px-2.5"
            onClick={handleClose}
            disabled={running}
            aria-label="Close upload"
          >
            <X size={17} />
          </button>
        </div>

        {/* Mode toggle: Reports & Scans vs DICOM Imaging Study */}
        <div
          className="mt-4 grid grid-cols-2 gap-1.5 rounded-xl border border-line bg-raised/60 p-1"
          role="tablist"
          aria-label="Upload mode"
        >
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'documents'}
            disabled={running}
            onClick={() => {
              setMode('documents')
              setError(null)
            }}
            className={`flex items-center justify-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
              mode === 'documents'
                ? 'bg-card text-ink shadow-sm'
                : 'text-ink3 hover:text-ink'
            }`}
          >
            <FileUp size={13} /> Reports &amp; Scans
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'dicom'}
            disabled={running}
            onClick={() => {
              setMode('dicom')
              setError(null)
            }}
            className={`flex items-center justify-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
              mode === 'dicom'
                ? 'bg-card text-ink shadow-sm'
                : 'text-ink3 hover:text-ink'
            }`}
          >
            <Layers size={13} /> DICOM Study (MRI / CT)
          </button>
        </div>

        <form onSubmit={startUpload} className="mt-4 space-y-4">
          {mode === 'documents' ? (
            <>
              <div
                className={`flex cursor-pointer flex-col items-center justify-center rounded-2xl border-2 border-dashed p-8 text-center transition ${
                  dragOver ? 'border-sage bg-raised' : 'border-line hover:border-sage/50'
                }`}
                onDragOver={(e) => {
                  e.preventDefault()
                  setDragOver(true)
                }}
                onDragLeave={() => setDragOver(false)}
                onDrop={(e) => void onDrop(e)}
                onClick={() => document.getElementById('um-file')?.click()}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') document.getElementById('um-file')?.click()
                }}
              >
                <FileUp size={26} className="text-sage" />
                <p className="mt-2 text-sm font-medium">Drop lab PDFs or medical scans here</p>
                <p className="mt-0.5 text-xs text-ink3">
                  or click to browse · multiple files supported · PDF, PNG, JPG, WEBP, HEIC,
                  TIF/TIFF · max 50 MB · up to 60 pages
                </p>
                <input
                  id="um-file"
                  type="file"
                  accept={`${ACCEPT},.zip,.dcm`}
                  multiple
                  className="hidden"
                  onChange={(e) => {
                    addFiles(e.target.files)
                    e.target.value = '' // allow re-picking the same file (duplicates)
                  }}
                />
              </div>

              {items.length > 0 && (
                <ul className="space-y-2" aria-label="Upload queue">
                  {items.map((item) => (
                    <li key={item.id} className="rounded-xl border border-line bg-raised/50 p-3">
                      <div className="flex items-start gap-2">
                        <div className="min-w-0 flex-1">
                          <p className="truncate text-sm font-medium">{item.file.name}</p>
                          <p className="mt-0.5 text-[11px] text-ink3">
                            {(item.file.size / 1024 / 1024).toFixed(2)} MB
                          </p>
                        </div>
                        <span className={statusBadge(item.status)}>{STATUS_LABEL[item.status]}</span>
                        {!running && item.status !== 'uploading' && (
                          <button
                            type="button"
                            className="rounded p-1 text-ink3 hover:text-[var(--kd-bad)]"
                            aria-label={`Remove ${item.file.name} from the queue`}
                            onClick={() => setItems((prev) => prev.filter((it) => it.id !== item.id))}
                          >
                            <X size={13} />
                          </button>
                        )}
                      </div>

                      {multiFile && (
                        <div className="mt-2 flex items-center gap-2">
                          <label
                            htmlFor={`um-item-kind-${item.id}`}
                            className="shrink-0 text-[11px] font-medium text-ink3"
                          >
                            Type
                          </label>
                          <select
                            id={`um-item-kind-${item.id}`}
                            aria-label={`Document type for ${item.file.name}`}
                            className="kd-input py-1 text-xs"
                            value={item.kind}
                            disabled={running || !isKindEditable(item.status)}
                            onChange={(e) =>
                              updateItem(item.id, { kind: e.target.value as DocKind })
                            }
                          >
                            {KIND_OPTIONS.map((opt) => (
                              <option key={opt.value} value={opt.value}>
                                {opt.label}
                              </option>
                            ))}
                          </select>
                        </div>
                      )}

                      {isKindEditable(item.status) && (
                        <div className="mt-2 flex items-center gap-2">
                          <label
                            htmlFor={`um-item-date-${item.id}`}
                            className="shrink-0 text-[11px] font-medium text-ink3"
                          >
                            Report date
                          </label>
                          <input
                            id={`um-item-date-${item.id}`}
                            type="date"
                            aria-label="Report date (optional)"
                            className="kd-input py-1 text-xs"
                            value={item.reportDate}
                            disabled={running}
                            onChange={(e) => updateItem(item.id, { reportDate: e.target.value })}
                          />
                          <span className="shrink-0 text-[10px] text-ink3">
                            blank → auto-detect
                          </span>
                        </div>
                      )}

                      {item.status === 'uploading' && (
                        <div className="mt-2" aria-live="polite">
                          <div className="h-1.5 w-full overflow-hidden rounded-full bg-canvas">
                            <div
                              className="h-full rounded-full bg-[var(--kd-sage)] transition-all duration-200"
                              style={{ width: `${Math.round((item.progress ?? 0) * 100)}%` }}
                            />
                          </div>
                          <p className="mt-1 flex items-center gap-1.5 text-[11px] text-ink3">
                            <Loader2 size={11} className="animate-spin" />
                            {item.progress === null
                              ? 'Sending to the local vault…'
                              : `Uploading to your local vault… ${Math.round(item.progress * 100)}%`}
                          </p>
                        </div>
                      )}

                      {item.status === 'duplicate' && (
                        <div className="mt-2 flex flex-wrap items-center gap-2">
                          <p className="text-[11px] text-ink2">
                            Already in this member’s vault
                            {item.existingTitle ? ` as “${item.existingTitle}”` : ''}.
                          </p>
                          <button
                            type="button"
                            className="kd-btn kd-btn-outline px-2.5 py-1 text-[11px]"
                            disabled={running}
                            onClick={() => void retryItem(item, true)}
                          >
                            <RefreshCw size={11} /> Upload anyway
                          </button>
                        </div>
                      )}

                      {item.status === 'password_required' && item.docId && (
                        <div className="mt-2 space-y-2">
                          <p
                            className="flex items-center gap-1.5 text-[11px] font-medium"
                            style={{ color: 'var(--kd-warn)' }}
                          >
                            <KeyRound size={12} /> This PDF is password-protected
                          </p>
                          <p className="text-[11px] leading-relaxed text-ink2">
                            The password is used <strong>strictly in RAM</strong> to decrypt the
                            document once — never stored in the database, logs, disk, or browser
                            storage.
                          </p>
                          <div className="flex gap-2">
                            <div className="relative flex-1">
                              <Lock
                                size={13}
                                className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-ink3"
                              />
                              <input
                                type="password"
                                className="kd-input pl-8 text-xs"
                                placeholder="PDF password"
                                value={unlockPw[item.id] ?? ''}
                                onChange={(e) =>
                                  setUnlockPw((prev) => ({ ...prev, [item.id]: e.target.value }))
                                }
                                onKeyDown={(e) => {
                                  if (e.key === 'Enter') {
                                    e.preventDefault()
                                    void submitUnlock(item)
                                  }
                                }}
                                autoComplete="off"
                                aria-label={`PDF password for ${item.file.name}`}
                                disabled={unlockingId === item.id}
                              />
                            </div>
                            <button
                              type="button"
                              className="kd-btn kd-btn-primary px-3 py-1 text-xs"
                              disabled={!(unlockPw[item.id] ?? '').trim() || unlockingId === item.id}
                              onClick={() => void submitUnlock(item)}
                            >
                              {unlockingId === item.id ? (
                                <Loader2 size={12} className="animate-spin" />
                              ) : (
                                <KeyRound size={12} />
                              )}{' '}
                              Unlock in RAM
                            </button>
                          </div>
                        </div>
                      )}

                      {item.error && item.status !== 'duplicate' && (
                        <p role="alert" className="mt-2 text-[11px]" style={{ color: 'var(--kd-bad)' }}>
                          {item.error}
                        </p>
                      )}
                    </li>
                  ))}
                </ul>
              )}

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label htmlFor="um-kind" className="mb-1 block text-xs font-medium text-ink2">
                    {multiFile ? 'Apply type to all' : 'Document type'}
                  </label>
                  <select
                    id="um-kind"
                    className="kd-input"
                    value={batchKindValue}
                    disabled={running}
                    onChange={(e) => {
                      const val = e.target.value
                      if (val === '__mixed__') return
                      applyKindToAll(val as DocKind)
                    }}
                  >
                    {batchKindValue === '__mixed__' && (
                      <option value="__mixed__" disabled>
                        Mixed (set per file)
                      </option>
                    )}
                    {KIND_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label htmlFor="um-title" className="mb-1 block text-xs font-medium text-ink2">
                    Title <span className="font-normal text-ink3">(optional)</span>
                  </label>
                  <input
                    id="um-title"
                    className="kd-input"
                    value={title}
                    onChange={(e) => setTitle(e.target.value)}
                    disabled={!singleFile}
                    placeholder={singleFile ? 'e.g. Thyrocare CBC — Apr 2025' : 'Single file only'}
                  />
                </div>
              </div>
            </>
          ) : (
            <>
              {/* DICOM folder / zip / .dcm dropzone */}
              <div
                className={`flex flex-col items-center justify-center rounded-2xl border-2 border-dashed p-6 text-center transition ${
                  dragOver ? 'border-sage bg-raised' : 'border-line hover:border-sage/50'
                }`}
                onDragOver={(e) => {
                  e.preventDefault()
                  setDragOver(true)
                }}
                onDragLeave={() => setDragOver(false)}
                onDrop={(e) => void onDrop(e)}
              >
                <FolderUp size={26} className="text-sage" />
                <p className="mt-2 text-sm font-medium">
                  Drop an MRI / CT folder, .zip archive, or .dcm slices here
                </p>
                <p className="mt-0.5 text-xs text-ink3">
                  Nested scanner folders, extensionless files (IM00001), and CD exports supported ·
                  non-DICOM files are skipped automatically
                </p>
                <div className="mt-4 flex flex-wrap items-center justify-center gap-2">
                  <button
                    type="button"
                    disabled={running}
                    className="kd-btn kd-btn-outline px-3 py-1.5 text-xs"
                    onClick={() => folderInputRef.current?.click()}
                  >
                    <FolderUp size={13} /> Choose folder
                  </button>
                  <button
                    type="button"
                    disabled={running}
                    className="kd-btn kd-btn-outline px-3 py-1.5 text-xs"
                    onClick={() => dicomFilesInputRef.current?.click()}
                  >
                    <FileArchive size={13} /> Choose .zip or .dcm files
                  </button>
                </div>
                <input
                  ref={folderInputRef}
                  id="um-dicom-folder"
                  type="file"
                  multiple
                  className="hidden"
                  onChange={(e) => {
                    const list = Array.from(e.target.files ?? [])
                    stageDicomSelection(list)
                    e.target.value = ''
                  }}
                />
                <input
                  ref={dicomFilesInputRef}
                  id="um-dicom-files"
                  type="file"
                  accept={DICOM_ACCEPT}
                  multiple
                  className="hidden"
                  onChange={(e) => {
                    const list = Array.from(e.target.files ?? [])
                    stageDicomSelection(list)
                    e.target.value = ''
                  }}
                />
              </div>

              {dicomFiles.length > 0 && (
                <div className="rounded-xl border border-line bg-raised/50 p-3.5">
                  <div className="flex items-start gap-2">
                    <Layers size={16} className="mt-0.5 shrink-0 text-sage" />
                    <div className="min-w-0 flex-1">
                      <p className="truncate text-sm font-medium">
                        {dicomSourceLabel ?? 'DICOM Study'}
                      </p>
                      <p className="mt-0.5 text-[11px] text-ink3">
                        {dicomHasZip
                          ? `${dicomFiles.length} archive / file${dicomFiles.length === 1 ? '' : 's'}`
                          : `${dicomFiles.length} candidate DICOM file${dicomFiles.length === 1 ? '' : 's'}`}
                        {' · '}
                        {formatBytesMb(dicomTotalBytes)}
                        {dicomIgnoredCount > 0
                          ? ` · ${dicomIgnoredCount} non-DICOM file${dicomIgnoredCount === 1 ? '' : 's'} ignored`
                          : ''}
                      </p>
                    </div>
                    {!running && (
                      <button
                        type="button"
                        className="rounded p-1 text-ink3 hover:text-[var(--kd-bad)]"
                        aria-label="Clear selected DICOM study"
                        onClick={() => {
                          setDicomFiles([])
                          setDicomSourceLabel(null)
                          setDicomIgnoredCount(0)
                          setDicomStats(null)
                        }}
                      >
                        <X size={14} />
                      </button>
                    )}
                  </div>

                  {running && dicomPhase && (
                    <div className="mt-3" aria-live="polite">
                      <div className="h-1.5 w-full overflow-hidden rounded-full bg-canvas">
                        <div
                          className="h-full rounded-full bg-[var(--kd-sage)] transition-all duration-200"
                          style={{ width: `${Math.round(dicomProgress * 100)}%` }}
                        />
                      </div>
                      <p className="mt-1.5 flex items-center gap-1.5 text-[11px] text-ink2">
                        <Loader2 size={11} className="animate-spin text-sage" />
                        <span>{dicomPhase}</span>
                      </p>
                      {dicomStats && dicomStats.instancesAdded > 0 && (
                        <p className="mt-0.5 text-[11px] text-ink3">
                          {dicomStats.instancesAdded} slices indexed across {dicomStats.seriesCount}{' '}
                          series
                        </p>
                      )}
                    </div>
                  )}
                </div>
              )}

              <div>
                <label htmlFor="um-dicom-title" className="mb-1 block text-xs font-medium text-ink2">
                  Study title <span className="font-normal text-ink3">(optional — auto-read from DICOM headers)</span>
                </label>
                <input
                  id="um-dicom-title"
                  className="kd-input"
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  disabled={running}
                  placeholder="e.g. MRI Lumbar Spine — May 2025"
                />
              </div>

              <div>
                <label htmlFor="um-dicom-date" className="mb-1 block text-xs font-medium text-ink2">
                  Exam / report date{' '}
                  <span className="font-normal text-ink3">
                    (optional — auto-detected from DICOM StudyDate if blank)
                  </span>
                </label>
                <input
                  id="um-dicom-date"
                  type="date"
                  className="kd-input"
                  value={dicomReportDate}
                  onChange={(e) => setDicomReportDate(e.target.value)}
                  disabled={running}
                />
              </div>
            </>
          )}

          <div>
            <label htmlFor="um-notes" className="mb-1 block text-xs font-medium text-ink2">
              Notes <span className="font-normal text-ink3">(optional)</span>
            </label>
            <textarea
              id="um-notes"
              className="kd-input min-h-16"
              rows={2}
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              disabled={running}
              placeholder={
                mode === 'dicom'
                  ? 'e.g. Ordered by Dr. Mehta for lower back pain · contrast study'
                  : 'e.g. Fasting sample · Dr. Rao asked for a repeat in 3 months'
              }
            />
          </div>

          {scenarios.length > 0 && (
            <div>
              <span className="mb-1 block text-xs font-medium text-ink2">
                Attach to episode / scenario{' '}
                <span className="font-normal text-ink3">(optional)</span>
              </span>
              <div
                className="flex flex-wrap gap-1.5"
                role="group"
                aria-label="Attach to episode"
              >
                {scenarios.map((s) => {
                  const on = scenarioIds.includes(s.id)
                  return (
                    <button
                      key={s.id}
                      type="button"
                      aria-pressed={on}
                      disabled={running}
                      onClick={() => toggleScenario(s.id)}
                      title={s.title}
                      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition disabled:opacity-60 ${
                        on
                          ? 'border-sage/60 bg-raised text-ink'
                          : 'border-line text-ink3 hover:text-ink'
                      }`}
                    >
                      <span
                        className="h-2 w-2 shrink-0 rounded-full"
                        style={{ backgroundColor: s.color ?? 'var(--kd-sage)' }}
                      />
                      <span className="max-w-40 truncate">{s.title}</span>
                    </button>
                  )
                })}
              </div>
            </div>
          )}

          {conditions.length > 0 && (
            <div>
              <span className="mb-1 block text-xs font-medium text-ink2">
                Link to long-term condition{' '}
                <span className="font-normal text-ink3">(optional)</span>
              </span>
              <div
                className="flex flex-wrap gap-1.5"
                role="group"
                aria-label="Link to condition"
              >
                {conditions.map((c) => {
                  const on = conditionIds.includes(c.id)
                  return (
                    <button
                      key={c.id}
                      type="button"
                      aria-pressed={on}
                      disabled={running}
                      onClick={() => toggleCondition(c.id)}
                      title={c.name}
                      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition disabled:opacity-60 ${
                        on
                          ? 'border-sage/60 bg-raised text-ink'
                          : 'border-line text-ink3 hover:text-ink'
                      }`}
                    >
                      <span className="max-w-40 truncate">{c.name}</span>
                    </button>
                  )
                })}
              </div>
            </div>
          )}

          {mode === 'documents' && (
            <div>
              <label htmlFor="um-pw" className="mb-1 block text-xs font-medium text-ink2">
                PDF password <span className="font-normal text-ink3">(only if protected — optional)</span>
              </label>
              <input
                id="um-pw"
                type="password"
                className="kd-input"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="off"
                placeholder="Leave blank for normal PDFs"
              />
              <p className="mt-1 text-[11px] text-ink3">
                Strictly RAM-only — used once to decrypt, never saved to disk or the database.
              </p>
            </div>
          )}

          {error && (
            <p role="alert" className="kd-badge kd-badge-bad w-full justify-center whitespace-normal py-2">
              {error}
            </p>
          )}

          <div className="flex items-center justify-between gap-2 border-t border-line pt-4">
            <p className="text-[11px] text-ink3">Stored 0600 · zero cloud uploads</p>
            <div className="flex gap-2">
              {running ? (
                <button
                  type="button"
                  className="kd-btn kd-btn-danger"
                  onClick={() => abortRef.current?.abort()}
                >
                  Cancel upload
                </button>
              ) : (
                <>
                  <button type="button" className="kd-btn kd-btn-ghost" onClick={handleClose}>
                    {mode === 'documents' && queuedCount === 0 && doneCount > 0 ? 'Done' : 'Close'}
                  </button>
                  {mode === 'documents' ? (
                    <button
                      type="submit"
                      className="kd-btn kd-btn-primary"
                      disabled={queuedCount === 0}
                    >
                      <FileUp size={14} />{' '}
                      {queuedCount > 1 ? `Upload ${queuedCount} files` : 'Upload & extract locally'}
                    </button>
                  ) : (
                    <button
                      type="submit"
                      className="kd-btn kd-btn-primary"
                      disabled={dicomFiles.length === 0}
                    >
                      <Layers size={14} /> Import DICOM study
                    </button>
                  )}
                </>
              )}
            </div>
          </div>
        </form>
      </div>
    </div>
  )
}
